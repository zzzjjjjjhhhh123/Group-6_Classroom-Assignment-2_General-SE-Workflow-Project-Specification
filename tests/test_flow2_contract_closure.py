"""F-1 / F-2：契约拒写熔断、人工裁定即授权、窄契约识别、带已知问题交付。

全部不调模型、不起服务：用假 client 喂固定 action，只跑状态机与纯函数。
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
        "task_id": "T1", "title": "编写账目存储测试", "description": "写 unittest 用例", "module": "账目",
        "kind": "test", "deliverable": "tests/test_a.py", "acceptance_criteria": ["保存账目到 JSON 文件"],
        "depends_on": [], "suggested_role": "qa", "estimate_days": 1.0, "priority": "P1",
        "source_refs": [{"req_id": "R1", "section": "功能", "line": 1, "quote": "保存账目到 JSON 文件"}],
        "files_allowed": ["tests/test_a.py"], "status": "ready", "pending_reason": "", "origin": "llm",
    }]
    plan = {
        "plan_id": "PLAN-01", "spec_version": "v1", "strategy": "dependency_first",
        "batches": [{"batch_index": 1, "parallel_limit": 1, "task_ids": ["T1"], "rationale": "单任务"}],
        "parallel_groups": [["T1"]], "critical_path": ["T1"], "blocked": [], "rationale": [],
        "stats": {}, "generated_at": "2026-12-12T00:00:00+00:00", "valid": True, "errors": [],
        "version": 1, "supersedes": {}, "config_fingerprint": "abc1234567",
    }
    return {"spec": spec, "tasks": tasks, "plan": plan}


class StubbornWriteClient:
    """永远想写契约外文件——复现"越界写入 18 次"那种死循环。"""

    def __init__(self, path="tests/test_evidence.py"):
        self.path = path
        self.calls = 0

    def chat_json(self, system, user):
        self.calls += 1
        return {"action": "write", "path": self.path, "content": "def test_x():\n    assert True\n"}


class ScopeDeadEndTest(unittest.TestCase):
    """改动一：连续被契约拒绝就熔断，不再把工具预算烧在同一个拒绝上。"""

    def setUp(self):
        self.state = dw.start("# 规格原文", minimal_result(), require_product_checks=False)
        self.task = self.state["tasks"][0]
        self.root = Path(tempfile.mkdtemp())

    def test_second_scope_block_raises(self):
        client = StubbornWriteClient()
        with self.assertRaises(dw.ScopeDeadEnd):
            dw._run_worker(self.state, self.task, self.root, client, 1, [], {}, [], 8)
        # 熔断发生在第 SCOPE_BLOCK_LIMIT 次，而不是把 8 次预算用光
        self.assertEqual(client.calls, dw.SCOPE_BLOCK_LIMIT)

    def test_scope_dead_end_skips_continuation(self):
        calls = []

        def fake_run(*args, **kwargs):
            calls.append(1)
            raise dw.ScopeDeadEnd("契约死局")

        original = dw._run_worker
        dw._run_worker = fake_run
        try:
            with self.assertRaises(dw.WorkerFailure) as ctx:
                dw._worker(self.state, self.task, self.root, object(), 1)
        finally:
            dw._run_worker = original
        self.assertEqual(len(calls), 1)          # 没有第二次续跑
        self.assertEqual(ctx.exception.reason, "scope_dead_end")

    def test_violation_is_still_recorded(self):
        with self.assertRaises(dw.ScopeDeadEnd):
            dw._run_worker(self.state, self.task, self.root, StubbornWriteClient(), 1, [], {}, [], 4)
        self.assertTrue(self.state["scope_violations"])
        self.assertEqual(self.state["scope_violations"][0]["task_id"], "T1")


class ContractGrantTest(unittest.TestCase):
    """改动二：人工裁定"允许新增某文件"必须真的放行，而不是只记一句话。"""

    def setUp(self):
        self.state = dw.start("# 规格原文", minimal_result(), require_product_checks=False)
        self.task = self.state["tasks"][0]

    def test_grant_paths_are_extracted(self):
        self.assertEqual(dw._contract_grants("允许新增 tests/test_evidence.py，其余不变"),
                         ["tests/test_evidence.py"])
        self.assertEqual(dw._contract_grants("允许写 ledger\\storage.py"),
                         ["ledger/storage.py"])

    def test_negative_instruction_is_not_a_grant(self):
        self.assertEqual(dw._contract_grants("不要改 tests/test_a.py"), [])

    def test_grant_widens_task_scope(self):
        self.state["contract_grants"] = {"T1": ["tests/test_evidence.py"]}
        allowed, _ = dw._task_scope(self.task, self.state)
        self.assertIn("tests/test_evidence.py", allowed)
        self.assertIn("tests/test_a.py", allowed)
        # 不传 state 时不放行，避免调用方忘了传就静默放宽
        self.assertNotIn("tests/test_evidence.py", dw._task_scope(self.task)[0])

    def test_waiting_answer_records_grant(self):
        self.state["status"] = "waiting"
        self.state["issues"] = [dw._issue("契约互斥", ["T1"])]
        self.state["allow_tests"] = True
        dw.advance(self.state, Path(tempfile.mkdtemp()), None, None,
                   answer="裁定：允许新增 tests/test_evidence.py", action="")
        self.assertEqual(self.state["status"], "repair")
        self.assertEqual(self.state["contract_grants"]["T1"], ["tests/test_evidence.py"])
        self.assertEqual(self.state["interactions"][-1]["action"], "contract_grant")


class ScopeNarrowTest(unittest.TestCase):
    """改动三：把"只能改一个确切文件"的窄契约暴露成指标。"""

    def test_exact_test_file_is_narrow(self):
        self.assertTrue(dw._scope_narrow({"task_id": "T1", "title": "编写测试",
                                          "files_allowed": ["tests/test_a.py"]}))

    def test_glob_scope_is_not_narrow(self):
        self.assertFalse(dw._scope_narrow({"task_id": "T1", "title": "编写测试",
                                           "files_allowed": ["tests/**"]}))

    def test_exact_impl_file_is_not_narrow(self):
        self.assertFalse(dw._scope_narrow({"task_id": "T1", "title": "实现存储",
                                           "files_allowed": ["ledger/storage.py"]}))

    def test_missing_scope_is_not_narrow(self):
        self.assertFalse(dw._scope_narrow({"task_id": "T1", "title": "编写测试", "files_allowed": []}))


class DeliverWithIssuesTest(unittest.TestCase):
    """改动四：审查反复不收敛时，人可以在留痕后放行，否则永远到不了 delivered。"""

    def setUp(self):
        self.state = dw.start("# 规格原文", minimal_result(), require_product_checks=False)

    def test_waiting_with_issues_can_be_delivered(self):
        self.state["status"] = "waiting"
        self.state["issues"] = [dw._issue("测试文件被修改", ["T1"], path="tests/test_a.py")]
        result = dw.advance(self.state, Path(tempfile.mkdtemp()), None, None,
                            answer="确认带已知问题交付", action="deliver_with_issues")
        self.assertEqual(result["delivered_with_issues"], 1)
        self.assertEqual(self.state["status"], "delivered")
        self.assertEqual(self.state["issues"], [])
        self.assertEqual(self.state["known_issues"][0]["tasks"], ["T1"])
        self.assertEqual(self.state["interactions"][-1]["action"], "deliver_with_issues")
        # 放行不等于免签收：course 档仍要人工签收
        self.assertTrue(dw.requires_signoff(self.state))

    def test_rejected_when_not_waiting(self):
        self.state["issues"] = [dw._issue("x", ["T1"])]
        with self.assertRaises(ValueError):
            dw.deliver_with_issues(self.state)

    def test_rejected_without_issues(self):
        self.state["status"] = "waiting"
        self.state["issues"] = []
        with self.assertRaises(ValueError):
            dw.deliver_with_issues(self.state)


class CommandClient:
    """永远只要求跑项目命令——复现"没勾授权 → 反复被拒 → 烧光预算"（F-3）。"""

    def __init__(self):
        self.calls = 0

    def chat_json(self, system, user):
        self.calls += 1
        return {"action": "command", "argv": ["python", "-c", "print(1)"]}


class AuthorizationDeadEndTest(unittest.TestCase):
    """P0-1：未授权跑命令不再空转，连续被拒两次就熔断并转成"请授权"。"""

    def setUp(self):
        self.state = dw.start("# 规格原文", minimal_result(), require_product_checks=False)
        self.task = self.state["tasks"][0]
        self.root = Path(tempfile.mkdtemp())

    def test_unauthorized_command_raises_after_limit(self):
        client = CommandClient()
        with self.assertRaises(dw.AuthorizationDeadEnd):
            dw._run_worker(self.state, self.task, self.root, client, 1, [], {}, [], 8)
        self.assertEqual(client.calls, dw.AUTHORIZATION_BLOCK_LIMIT)

    def test_authorized_command_is_not_blocked(self):
        self.state["allow_tests"] = True
        client = CommandClient()
        # 授权后照样会因为"没写文件"超限，但绝不是授权熔断
        with self.assertRaises(dw.ToolCallLimit) as ctx:
            dw._run_worker(self.state, self.task, self.root, client, 1, [], {}, [], 4)
        self.assertNotIsInstance(ctx.exception, dw.AuthorizationDeadEnd)

    def test_failure_reason_and_waiting_question(self):
        failure = dw.WorkerFailure(dw.AuthorizationDeadEnd("缺授权"), [])
        self.assertEqual(failure.reason, "authorization_dead_end")
        self.state["issues"] = [{**dw._issue("缺授权", ["T1"]), "reason": "authorization_dead_end"}]
        dw._failed(self.state, self.state["issues"])
        self.assertEqual(self.state["status"], "waiting")
        self.assertTrue(self.state["waiting_for_tests"])
        self.assertIn("没有授权", self.state["question"])


class RepairCapTest(unittest.TestCase):
    """P0-2：人工答复不能无限续期，返工总轮次有硬上限。"""

    def setUp(self):
        self.state = dw.start("# 规格原文", minimal_result(), require_product_checks=False)
        self.state["issues"] = [dw._issue("审查不通过", ["T1"])]

    def test_cap_stops_repair(self):
        self.state["cycle"] = dw.MAX_REPAIR_CYCLE
        dw._repair(self.state, None, None, None, None)
        self.assertEqual(self.state["status"], "waiting")
        self.assertTrue(self.state["repair_cap_reached"])
        self.assertIn("返工总轮次上限", self.state["question"])

    def test_below_cap_still_asks_for_model(self):
        self.state["cycle"] = dw.MAX_REPAIR_CYCLE - 1
        dw._repair(self.state, None, None, None, None)
        self.assertNotIn("repair_cap_reached", self.state)


class SeverityTest(unittest.TestCase):
    """P1-1：阻断级问题不给交付出口，只有提示级能带出去。"""

    def setUp(self):
        self.state = dw.start("# 规格原文", minimal_result(), require_product_checks=False)
        self.state["status"] = "waiting"

    def test_tampered_test_is_blocking(self):
        self.assertEqual(dw.issue_severity({**dw._issue("x", ["T1"]), "reason": "test_tampered"}), "blocking")
        self.state["issues"] = [{**dw._issue("测试被篡改", ["T1"]), "reason": "test_tampered"}]
        self.assertTrue(dw.blocking_issues(self.state))
        with self.assertRaises(ValueError):
            dw.deliver_with_issues(self.state)

    def test_plain_review_issue_is_warning(self):
        issue = dw._issue("缺少边界用例，建议补一条非法输入测试", ["T1"])
        self.assertEqual(dw.issue_severity(issue), "warning")
        self.state["issues"] = [issue]
        self.assertEqual(dw.deliver_with_issues(self.state)["delivered_with_issues"], 1)

    def test_blocking_by_message(self):
        self.assertEqual(dw.issue_severity(dw._issue("测试文件被修改或删除：tests/test_a.py", ["T1"])), "blocking")


class ExplicitGrantTest(unittest.TestCase):
    """P1-2：前端显式给路径就能授权，不依赖答复里写没写"允许"。"""

    def setUp(self):
        self.state = dw.start("# 规格原文", minimal_result(), require_product_checks=False)

    def test_normalization(self):
        self.assertEqual(dw._norm_rel("./tests\\test_a.py"), "tests/test_a.py")

    def test_explicit_grant_without_keywords(self):
        self.state["status"] = "waiting"
        self.state["issues"] = [dw._issue("契约互斥", ["T1"])]
        self.state["allow_tests"] = True
        dw.advance(self.state, Path(tempfile.mkdtemp()), None, None, answer="就按这个改",
                   grants=["./tests/test_evidence.py"])
        self.assertEqual(self.state["status"], "repair")
        self.assertEqual(self.state["contract_grants"]["T1"], ["tests/test_evidence.py"])

    def test_grant_applies_to_issue_tasks_only(self):
        self.state["status"] = "waiting"
        self.state["issues"] = [dw._issue("契约互斥", ["T1"])]
        self.state["tasks"].append({**self.state["tasks"][0], "task_id": "T2"})
        granted = dw.grant_paths(self.state, ["tests/extra.py"])
        self.assertEqual(granted, ["tests/extra.py"])
        self.assertIn("T1", self.state["contract_grants"])
        self.assertNotIn("T2", self.state["contract_grants"])


if __name__ == "__main__":
    unittest.main()