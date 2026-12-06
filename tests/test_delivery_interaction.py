"""流程二交互层：批次边界暂停、继续、人工接管任务。

这些用例只构造状态、不调用模型，因此可在无网络/无额度时验证交互逻辑。
"""
import tempfile
import unittest
from pathlib import Path

import delivery_workflow as dw


def minimal_result():
    spec = {
        "spec_id": "SPEC-LOCAL", "product": "账目工具", "goal": "记录账目", "version": "1.0",
        "modules": [], "constraints": [], "acceptance": ["能保存账目"],
        "questions": [], "source_format": "markdown", "raw_chars": 0,
        "requirements": [{"req_id": "R1", "text": "保存账目到 JSON 文件", "module": "账目",
                          "kind": "functional", "priority": "P1", "section": "功能", "line": 1}],
    }
    tasks = [{
        "task_id": "T1", "title": "实现账目存储", "description": "写入 JSON", "module": "账目",
        "kind": "backend", "deliverable": "ledger/storage.py", "acceptance_criteria": ["保存账目到 JSON 文件"],
        "depends_on": [], "suggested_role": "backend", "estimate_days": 1.0, "priority": "P1",
        "source_refs": [{"req_id": "R1", "section": "功能", "line": 1, "quote": "保存账目到 JSON 文件"}],
        "status": "ready", "pending_reason": "", "origin": "llm",
    }]
    plan = {
        "plan_id": "PLAN-01", "spec_version": "v1", "strategy": "max_parallel",
        "batches": [{"batch_index": 1, "parallel_limit": 2, "task_ids": ["T1"], "rationale": "单任务单批"}],
        "parallel_groups": [["T1"]], "critical_path": ["T1"], "blocked": [], "rationale": [],
        "stats": {}, "generated_at": "2026-12-06T00:00:00+00:00", "valid": True, "errors": [],
        "version": 1, "supersedes": {}, "config_fingerprint": "abc1234567",
    }
    return {"spec": spec, "tasks": tasks, "plan": plan}


class PauseResumeTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.state = dw.start("# 规格", minimal_result())

    def test_pause_blocks_advance_without_touching_pipeline(self):
        dw.advance(self.state, self.root, None, None, action="pause")
        self.assertTrue(self.state["paused"])
        self.assertEqual(self.state["status"], "execute")
        self.assertEqual(self.state["batch"], 0)
        self.assertEqual(self.state["pause_reason"], dw.PAUSE_REASON_DEFAULT)
        # 暂停后即使没有 pipeline/client，也不应进入 _advance（否则会 AttributeError）
        result = dw.advance(self.state, self.root, None, None)
        self.assertTrue(result["paused"])
        self.assertTrue(result["need_resume"])
        self.assertEqual(self.state["status"], "execute")
        self.assertEqual(self.state["batch"], 0)

    def test_resume_clears_flag_and_records_both_actions(self):
        dw.advance(self.state, self.root, None, None, action="pause")
        dw.advance(self.state, self.root, None, None, action="resume")
        self.assertFalse(self.state["paused"])
        self.assertEqual(self.state["pause_reason"], "")
        self.assertEqual([item["action"] for item in self.state["interactions"]], ["pause", "resume"])

    def test_delivered_session_rejects_pause_and_resume(self):
        self.state["status"] = "delivered"
        with self.assertRaises(ValueError):
            dw.pause(self.state)
        with self.assertRaises(ValueError):
            dw.resume(self.state)

    def test_pause_accepts_custom_reason(self):
        dw.advance(self.state, self.root, None, None, answer="演示需要停一下", action="pause")
        self.assertEqual(self.state["pause_reason"], "演示需要停一下")

    def test_paused_batch_is_recorded(self):
        self.state["batch"] = 2
        dw.pause(self.state)
        self.assertEqual(self.state["paused_batch"], 2)


class TakeoverTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.state = dw.start("# 规格", minimal_result())
        target = self.root / "ledger" / "storage.py"
        target.parent.mkdir(parents=True)
        target.write_text("def save(entry):\n    return entry\n", encoding="utf-8")

    def test_takeover_marks_done_files_and_human_checks(self):
        summary = dw.takeover(self.state, self.root, "T1", ["ledger/storage.py"], note="人工写完")
        self.assertEqual(summary["takeover"], "T1")
        self.assertIn("T1", self.state["done"])
        self.assertIn("T1", self.state["files"]["ledger/storage.py"])
        self.assertEqual(self.state["changes"]["T1"]["tools"], [dw.HUMAN_CHECK_METHOD])
        check = self.state["checks"]["T1-AC1"][0]
        self.assertEqual(check["method"], dw.HUMAN_CHECK_METHOD)
        self.assertEqual(check["path"], "ledger/storage.py")
        self.assertEqual(self.state["takeovers"]["T1"]["note"], "人工写完")
        self.assertEqual(self.state["interactions"][-1]["action"], "takeover")

    def test_takeover_requires_existing_file(self):
        with self.assertRaises(ValueError):
            dw.takeover(self.state, self.root, "T1", ["ledger/missing.py"])
        self.assertNotIn("T1", self.state["done"])

    def test_takeover_requires_declared_files(self):
        with self.assertRaises(ValueError):
            dw.takeover(self.state, self.root, "T1", [])

    def test_takeover_rejects_unknown_and_finished_task(self):
        with self.assertRaises(ValueError):
            dw.takeover(self.state, self.root, "T404", ["ledger/storage.py"])
        dw.takeover(self.state, self.root, "T1", ["ledger/storage.py"])
        with self.assertRaises(ValueError):
            dw.takeover(self.state, self.root, "T1", ["ledger/storage.py"])

    def test_takeover_accepts_executable_check(self):
        dw.takeover(self.state, self.root, "T1", ["ledger/storage.py"],
                    checks=[{"id": "T1-AC1", "check": "contains", "path": "ledger/storage.py",
                             "expected": "def save"}])
        check = self.state["checks"]["T1-AC1"][0]
        self.assertEqual(check["method"], "contains")
        self.assertEqual(dw._verify_check(self.root, check, {}, ()), None)

    def test_human_check_fails_when_artifact_disappears(self):
        dw.takeover(self.state, self.root, "T1", ["ledger/storage.py"])
        check = self.state["checks"]["T1-AC1"][0]
        self.assertEqual(dw._verify_check(self.root, check, {}, ()), "")
        (self.root / "ledger" / "storage.py").unlink()
        with self.assertRaises(AssertionError):
            dw._verify_check(self.root, check, {}, ())

    def test_takeover_rejects_path_traversal(self):
        with self.assertRaises(ValueError):
            dw.takeover(self.state, self.root, "T1", ["../escape.py"])


class BatchEventTest(unittest.TestCase):
    """批次事件走 _emit 安全出口，没有 recorder 时不报错。"""

    def test_batch_emit_is_noop_without_recorder(self):
        state = dw.start("# 规格", minimal_result())
        dw._emit(None, "batch.start", data={"batch": 1})
        dw._emit(None, "batch.end", data={"batch": 1})
        self.assertEqual(state["status"], "execute")


if __name__ == "__main__":
    unittest.main()
