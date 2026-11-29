"""真实执行引擎回归测试：
1. 形态检测：小程序/python/默认 web；
2. 离线模板模式：全任务完成、文件落盘、index.html/main.py 组装、manifest 写入；
3. 重试逻辑：假 LLM 第一次失败重试后成功；连续失败标记 fail 并把下游置 block；
4. 路径安全：模型返回 ../ 越界路径被拒，不写出构建目录；
5. 续跑：done_ids 命中的任务跳过不重复生成；
6. 演练语义对齐：事件流包含 start/done/fail/block。
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from executor import (
    detect_project_kind,
    execute,
    plan_task_file,
    _safe_relpath,
)
from llm import LLMError


def _task(tid, title="任务", kind="frontend", deps=None, role="frontend"):
    return {
        "task_id": tid,
        "title": title,
        "description": f"{title}的描述",
        "kind": kind,
        "suggested_role": role,
        "deliverable": f"{title}交付物",
        "acceptance_criteria": ["验收点1", "验收点2"],
        "depends_on": deps or [],
    }


PLAN2 = {
    "batches": [
        {"batch_index": 1, "task_ids": ["T1"]},
        {"batch_index": 2, "task_ids": ["T2"]},
    ]
}


class FakeClient:
    """可编程假 LLM：fail_times 次抛错，之后返回合法 JSON。"""

    def __init__(self, fail_times=0, bad_path=False):
        self.fail_times = fail_times
        self.bad_path = bad_path
        self.calls = 0

    def chat_json(self, system, user):
        self.calls += 1
        if self.calls <= self.fail_times:
            raise LLMError("模拟网络失败")
        rel = "../../evil.js" if self.bad_path else "sections/01-x.html"
        return {"files": [{"path": rel, "content": "<section>ok</section>"}]}


class TestKindDetection(unittest.TestCase):
    def test_miniprogram(self):
        self.assertEqual(detect_project_kind("# 点餐小程序 微信下单"), "miniprogram")

    def test_python(self):
        self.assertEqual(detect_project_kind("# 数据分析脚本 用 python 爬虫"), "python")

    def test_default_web(self):
        self.assertEqual(detect_project_kind("# 在线社区平台 页面 前端"), "web")
        self.assertEqual(detect_project_kind(""), "web")


class TestSafeRelpath(unittest.TestCase):
    def test_reject_traversal(self):
        self.assertIsNone(_safe_relpath("../../evil.js"))
        self.assertIsNone(_safe_relpath("a/../../b.js"))

    def test_reject_absolute(self):
        self.assertIsNone(_safe_relpath("C:/windows/system32/x.js"))
        self.assertIsNone(_safe_relpath("/etc/passwd"))

    def test_accept_normal(self):
        self.assertEqual(_safe_relpath("sections/01-首页.html"), "sections/01-首页.html")


class TestPlanTaskFile(unittest.TestCase):
    def test_web_kinds(self):
        self.assertTrue(plan_task_file(_task("T1", kind="frontend"), 1, "web").startswith("sections/"))
        self.assertTrue(plan_task_file(_task("T2", kind="backend", role="backend"), 2, "web").startswith("scripts/"))
        self.assertTrue(plan_task_file(_task("T3", kind="test"), 3, "web").startswith("tests/"))

    def test_python_kind(self):
        self.assertTrue(plan_task_file(_task("T1", kind="backend"), 1, "python").startswith("src/"))
        self.assertTrue(plan_task_file(_task("T2", kind="test"), 2, "python").startswith("tests/test_"))


class TestExecuteOffline(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.out = os.path.join(self.tmp.name, "build")
        self.tasks = [
            _task("T1", "首页模块", kind="frontend"),
            _task("T2", "数据服务", kind="backend", deps=["T1"], role="backend"),
        ]
        self.res = execute(self.tasks, PLAN2, "# 在线社区平台\n页面与数据", self.out, client=None)

    def tearDown(self):
        self.tmp.cleanup()

    def test_all_done(self):
        self.assertTrue(self.res["ok"])
        self.assertEqual(self.res["failed_task_ids"], [])
        self.assertEqual(self.res["mode"], "offline-template")

    def test_files_written(self):
        for rel in self.res["files"]:
            self.assertTrue(os.path.isfile(os.path.join(self.out, *rel.split("/"))), rel)

    def test_index_assembled(self):
        self.assertIn("index.html", self.res["files"])
        html = open(os.path.join(self.out, "index.html"), encoding="utf-8").read()
        self.assertIn("<h2>首页模块</h2>", html)
        self.assertNotIn("data-src=", html)

    def test_case_a_has_interactive_preview_without_frontend_artifacts(self):
        with tempfile.TemporaryDirectory() as out:
            execute([], {}, "# 产品：轻社区 App（案例A）", out)
            with open(os.path.join(out, "index.html"), encoding="utf-8") as entry:
                html = entry.read()
            self.assertIn('id="post"', html)
            self.assertIn('id="review"', html)
            self.assertNotIn("data-src=", html)

    def test_manifest(self):
        m = json.load(open(os.path.join(self.out, "manifest.json"), encoding="utf-8"))
        self.assertEqual(m["kind"], "web")
        self.assertEqual(len(m["task_results"]), 2)

    def test_events_semantics(self):
        types = [e["event_type"] for e in self.res["events"]]
        self.assertIn("start", types)
        self.assertIn("done", types)
        self.assertNotIn("fail", types)
        self.assertNotIn("block", types)


class TestExecutePythonKind(unittest.TestCase):
    def test_main_assembled(self):
        with tempfile.TemporaryDirectory() as tmp:
            tasks = [_task("T1", "清洗模块", kind="backend", role="backend")]
            plan = {"batches": [{"batch_index": 1, "task_ids": ["T1"]}]}
            res = execute(tasks, plan, "# 数据分析脚本 python", tmp, client=None)
            self.assertIn("main.py", res["files"])
            main = open(os.path.join(tmp, "main.py"), encoding="utf-8").read()
            self.assertIn("importlib", main)
            self.assertIn("src.01-", main)


class TestExecuteRetryAndFailure(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.out = os.path.join(self.tmp.name, "build")
        self.tasks = [
            _task("T1", "首页模块", kind="frontend"),
            _task("T2", "依赖模块", kind="frontend", deps=["T1"]),
        ]

    def tearDown(self):
        self.tmp.cleanup()

    def test_retry_then_success(self):
        client = FakeClient(fail_times=1)
        res = execute(self.tasks, PLAN2, "# 社区平台", self.out, client=client)
        self.assertTrue(res["ok"])
        self.assertEqual(res["retried_task_ids"], ["T1"])
        self.assertIn("info", [e["event_type"] for e in res["events"]])
        self.assertEqual(client.calls, 3)  # T1 两次 + T2 一次

    def test_incomplete_json_retries_as_a_single_raw_file(self):
        from llm import IncompleteModelOutput

        class IncompleteJsonClient(FakeClient):
            def chat_json(self, system, user):
                raise IncompleteModelOutput("Unterminated string")

            def chat(self, messages):
                return "<section>已恢复生成</section>"

        res = execute(self.tasks, PLAN2, "# 社区平台", self.out, client=IncompleteJsonClient())
        self.assertTrue(res["ok"])
        self.assertEqual(res["retried_task_ids"], ["T1", "T2"])
        with open(os.path.join(self.out, "index.html"), encoding="utf-8") as entry:
            self.assertIn("<section>已恢复生成</section>", entry.read())

    def test_fail_blocks_downstream(self):
        client = FakeClient(fail_times=99)
        res = execute(self.tasks, PLAN2, "# 社区平台", self.out, client=client)
        self.assertFalse(res["ok"])
        self.assertEqual(res["failed_task_ids"], ["T1"])
        by_id = {r["task_id"]: r for r in res["task_results"]}
        self.assertEqual(by_id["T2"]["status"], "blocked")
        types = [e["event_type"] for e in res["events"]]
        self.assertIn("fail", types)
        self.assertIn("block", types)

    def test_bad_llm_path_rejected(self):
        # 模型给越界路径：文件全部无效 → 视为失败并重试 → 第二次给合法路径 → 成功
        client = FakeClient()
        calls = {"n": 0}

        def chat(system, user):
            calls["n"] += 1
            if calls["n"] % 2 == 1:
                return {"files": [{"path": "../evil.js", "content": "x"}]}
            return {"files": [{"path": "sections/01-ok.html", "content": "<section>ok</section>"}]}

        client.chat_json = chat
        res = execute(self.tasks[:1], {"batches": [{"batch_index": 1, "task_ids": ["T1"]}]}, "# 社区平台", self.out, client=client)
        self.assertTrue(res["ok"])
        self.assertEqual(res["retried_task_ids"], ["T1"])
        self.assertFalse(os.path.isfile(os.path.join(self.out, "evil.js")))
        self.assertTrue(os.path.isfile(os.path.join(self.out, "sections", "01-ok.html")))

    def test_done_ids_skip(self):
        res = execute(self.tasks, PLAN2, "# 社区平台", self.out, client=None, done_ids=["T1"])
        by_id = {r["task_id"]: r for r in res["task_results"]}
        self.assertTrue(by_id["T1"].get("skipped"))
        self.assertEqual(by_id["T2"]["status"], "done")
        skipped_evts = [e for e in res["events"] if "续跑" in e["message"]]
        self.assertEqual(len(skipped_evts), 1)

    def test_max_tasks_defers_rest(self):
        res = execute(self.tasks, PLAN2, "# 社区平台", self.out, client=None, max_tasks=1)
        by_id = {r["task_id"]: r for r in res["task_results"]}
        self.assertEqual(by_id["T1"]["status"], "done")
        self.assertEqual(by_id["T2"]["status"], "deferred")
        self.assertEqual(res["deferred_task_ids"], ["T2"])
        self.assertEqual(res["failed_task_ids"], [])   # 延后不算失败
        self.assertTrue(res["ok"])


if __name__ == "__main__":
    unittest.main()
