"""流程二防幻觉护栏（ADR-007 Round 1, T1–T5）。

覆盖四类新增约束，全部不调模型：
- 规格冻结：发起交付后规格被改必须拒绝推进（T3）
- 任务契约：files_allowed / files_forbidden 的 glob 判定与越界拒绝（T2）
- 产出预算：单任务文件数与累计行数上限（T4）
- 测试不可变：tests/ 基线冻结，只允许新增（T1）
- 审查结构化：无复现依据的意见不进返工（T5）
"""
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import config
import delivery_workflow as dw
import pm_agent
from contracts import Task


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


class SpecFreezeTest(unittest.TestCase):
    """T3：规格一经发起交付即冻结，半路改靶子直接拒绝。"""

    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.state = dw.start("# 规格原文", minimal_result())
        self.state["status"] = "delivered"

    def test_untouched_spec_advances(self):
        self.assertIsNone(dw.advance(self.state, self.root, None, None))

    def test_modified_spec_is_rejected(self):
        self.state["spec_text"] = "# 规格原文（被改过）"
        with self.assertRaises(ValueError) as ctx:
            dw.advance(self.state, self.root, None, None)
        self.assertIn("规格", str(ctx.exception))

    def test_frozen_check_is_noop_without_recorded_version(self):
        # 现在有两种记录形式（裸哈希 / 冻结清单），"没有记录"要把两者都清掉才算
        self.state["spec_version"] = ""
        self.state.pop("spec_freeze", None)
        self.state["spec_text"] = "随便改"
        self.assertIsNone(dw.assert_spec_frozen(self.state))


class TaskScopeTest(unittest.TestCase):
    """T2：写入范围按 glob 判定，forbidden 优先，未声明不强制。"""

    def test_allowed_glob_admits_matching_path(self):
        self.assertTrue(dw._in_scope("ledger/storage.py", ["ledger/*.py"], []))

    def test_path_outside_allowed_is_rejected(self):
        self.assertFalse(dw._in_scope("docs/readme.md", ["ledger/*.py"], []))

    def test_forbidden_wins_over_allowed(self):
        self.assertFalse(dw._in_scope("tests/test_a.py", ["*", "tests/*"], ["tests/*"]))

    def test_empty_allowed_means_unconstrained(self):
        self.assertTrue(dw._in_scope("anything.py", [], []))

    def test_task_scope_reads_contract_fields(self):
        task = {"files_allowed": [" a.py ", ""], "files_forbidden": ["b.py"]}
        self.assertEqual(dw._task_scope(task), (["a.py"], ["b.py"]))
        self.assertEqual(dw._task_scope({}), ([], []))


class WriteBudgetTest(unittest.TestCase):
    """T4：单任务产出有上限，超限的写入被拒绝。"""

    def test_new_file_over_file_limit_is_rejected(self):
        files = {f"f{i}.py": "x = 1\n" for i in range(dw.MAX_TASK_FILES)}
        self.assertIn("文件", dw._write_budget_error(files, "new.py", "x = 1\n"))

    def test_rewriting_existing_file_stays_within_limit(self):
        files = {f"f{i}.py": "x = 1\n" for i in range(dw.MAX_TASK_FILES)}
        self.assertEqual(dw._write_budget_error(files, "f0.py", "y = 2\n"), "")

    def test_line_limit_is_enforced(self):
        content = "x = 1\n" * (dw.MAX_TASK_LOC + 1)
        self.assertIn("行", dw._write_budget_error({}, "big.py", content))

    def test_small_write_passes(self):
        self.assertEqual(dw._write_budget_error({}, "a.py", "x = 1\n"), "")


class TestsBaselineTest(unittest.TestCase):
    """T1：tests/ 首次审查即冻结，之后只允许新增文件。"""

    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        (self.root / "tests").mkdir()
        (self.root / "tests" / "test_a.py").write_text("def test_a():\n    pass\n", encoding="utf-8")
        self.state = dw.start("# 规格", minimal_result())
        self.state["files"] = {"tests/test_a.py": ["T1"]}

    def test_first_call_freezes_without_flagging(self):
        baseline, tampered = dw._tests_baseline(self.state, self.root)
        self.assertEqual(list(baseline), ["tests/test_a.py"])
        self.assertEqual(tampered, [])
        self.assertIn("tests_baseline", self.state)

    def test_modified_test_is_detected(self):
        dw._tests_baseline(self.state, self.root)
        (self.root / "tests" / "test_a.py").write_text("def test_a():\n    assert False\n", encoding="utf-8")
        _, tampered = dw._tests_baseline(self.state, self.root)
        self.assertEqual(tampered, ["tests/test_a.py"])

    def test_new_test_file_is_allowed(self):
        dw._tests_baseline(self.state, self.root)
        (self.root / "tests" / "test_b.py").write_text("def test_b():\n    pass\n", encoding="utf-8")
        self.state["files"]["tests/test_b.py"] = ["T1"]
        _, tampered = dw._tests_baseline(self.state, self.root)
        self.assertEqual(tampered, [])

    def test_deleted_test_is_detected(self):
        dw._tests_baseline(self.state, self.root)
        self.state["files"].pop("tests/test_a.py")
        _, tampered = dw._tests_baseline(self.state, self.root)
        self.assertEqual(tampered, ["tests/test_a.py"])


class ReviewFindingTest(unittest.TestCase):
    """T5：审查意见必须有复现依据，否则丢弃并留痕。"""

    def test_string_finding_without_repro_is_dropped(self):
        admitted, dropped = dw._admissible_findings(["建议补充注释"], "a.py")
        self.assertEqual(admitted, [])
        self.assertEqual(dropped, ["建议补充注释"])

    def test_structured_finding_with_repro_is_admitted(self):
        finding = {"message": "金额被截断", "path": "a.py", "line": 12, "repro": "python -m unittest tests.test_a"}
        admitted, dropped = dw._admissible_findings([finding], "")
        self.assertEqual(dropped, [])
        self.assertEqual(admitted[0][1:], ("a.py", 12, "python -m unittest tests.test_a"))

    def test_structured_finding_without_repro_is_dropped(self):
        admitted, dropped = dw._admissible_findings([{"message": "结构不佳"}], "a.py")
        self.assertEqual(admitted, [])
        self.assertEqual(dropped, ["结构不佳"])

    def test_finding_inherits_default_path_and_line(self):
        message, path, line, repro = dw._review_finding({"message": "x", "line": "7"}, "b.py")
        self.assertEqual((message, path, line), ("x", "b.py", 7))
        self.assertEqual(repro, "")


class ReviewModelConfigTest(unittest.TestCase):
    """T5：审查角色可用独立模型（异构），未配置时退回规划模型。"""

    def _root(self, lines):
        root = Path(tempfile.mkdtemp())
        (root / ".env").write_text("\n".join(lines) + "\n", encoding="utf-8")
        return str(root)

    def _loaded(self, root):
        blank = {key: "" for key in ("DEEPSEEK_API_KEY", "DEEPSEEK_MODEL",
                                     "DEEPSEEK_PLAN_MODEL", "DEEPSEEK_REVIEW_MODEL")}
        with mock.patch.dict(os.environ, blank):
            return config.load_review_llm_config(root)

    def test_review_model_overrides_plan_model(self):
        root = self._root(["DEEPSEEK_API_KEY=k", "DEEPSEEK_MODEL=m-main",
                           "DEEPSEEK_PLAN_MODEL=m-plan", "DEEPSEEK_REVIEW_MODEL=qwen3-coder-flash"])
        cfg = self._loaded(root)
        self.assertEqual(cfg.model, "qwen3-coder-flash")
        self.assertEqual(cfg.api_key, "k")

    def test_missing_review_model_falls_back_to_plan(self):
        root = self._root(["DEEPSEEK_API_KEY=k", "DEEPSEEK_MODEL=m-main", "DEEPSEEK_PLAN_MODEL=m-plan"])
        self.assertEqual(self._loaded(root).model, "m-plan")


class ContractFieldTest(unittest.TestCase):
    """T2：契约字段在数据层与提示词层都带上。"""

    def test_task_to_dict_carries_scope(self):
        task = Task(task_id="T1", title="t", files_allowed=["a.py"], files_forbidden=["b.py"])
        payload = task.to_dict()
        self.assertEqual(payload["files_allowed"], ["a.py"])
        self.assertEqual(payload["files_forbidden"], ["b.py"])

    def test_pm_prompt_requires_scope(self):
        self.assertIn("files_allowed", pm_agent.SYSTEM_PROMPT)


if __name__ == "__main__":
    unittest.main()