"""流程二 Round 3 + T9（ADR-007）：规模档位、影响域回退、签收门、验证质量告警。

全部不调模型、不起服务，只跑纯函数与状态机分支。
"""
import tempfile
import unittest
from pathlib import Path

import config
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


class ProfileTest(unittest.TestCase):
    """T12：S/M 档位——小项目压成单线程，判定只看任务数与模块数，不问模型。"""

    def _task(self, tid, module="账目"):
        return {"task_id": tid, "module": module}

    def test_small_project_becomes_serial(self):
        cfg = config.OrchestrateConfig(strategy="max_parallel", max_parallel=4)
        config.apply_profile(cfg, [self._task("T1"), self._task("T2")])
        self.assertEqual(cfg.profile, "small")
        self.assertEqual(cfg.max_parallel, 1)
        self.assertEqual(cfg.strategy, "dependency_first")

    def test_multi_module_stays_large(self):
        cfg = config.OrchestrateConfig()
        config.apply_profile(cfg, [self._task("T1", "账目"), self._task("T2", "报表")])
        self.assertEqual(cfg.profile, "large")
        self.assertEqual(cfg.max_parallel, 3)

    def test_many_tasks_stay_large(self):
        cfg = config.OrchestrateConfig()
        config.apply_profile(cfg, [self._task(f"T{i}") for i in range(13)])
        self.assertEqual(cfg.profile, "large")

    def test_explicit_profile_is_respected(self):
        cfg = config.OrchestrateConfig(profile="large", max_parallel=2)
        config.apply_profile(cfg, [self._task("T1")])
        self.assertEqual(cfg.profile, "large")
        self.assertEqual(cfg.max_parallel, 2)

    def test_profile_lands_in_fingerprint(self):
        small = config.OrchestrateConfig(profile="small").to_dict()
        self.assertEqual(small["profile"], "small")


class OrchestrateCfgParseTest(unittest.TestCase):
    """前端下拉框传上来的 profile 要能被解析，非法值回落 auto。"""

    def test_profile_is_parsed(self):
        import app
        cfg = app._orchestrate_cfg({"strategy": "max_parallel", "max_parallel": 4, "profile": "small"})
        self.assertEqual(cfg.profile, "small")
        self.assertEqual(cfg.max_parallel, 4)  # 解析阶段不改值，压平由 apply_profile 负责

    def test_unknown_profile_falls_back(self):
        import app
        self.assertEqual(app._orchestrate_cfg({"profile": "huge"}).profile, "auto")
        self.assertEqual(app._orchestrate_cfg({}).profile, "auto")


class ImpactScopeTest(unittest.TestCase):
    """T10：返工默认只带一层下游，连续无进展才退回全量闭包。"""

    def test_direct_downstream_only_one_level(self):
        tasks = [
            {"task_id": "T1", "depends_on": []},
            {"task_id": "T2", "depends_on": ["T1"]},
            {"task_id": "T3", "depends_on": ["T2"]},
        ]
        self.assertEqual(dw._direct_downstream({"T1"}, tasks), {"T2"})

    def test_direct_downstream_ignores_unrelated(self):
        tasks = [{"task_id": "T1", "depends_on": []}, {"task_id": "T9", "depends_on": []}]
        self.assertEqual(dw._direct_downstream({"T1"}, tasks), set())


class SignoffGateTest(unittest.TestCase):
    """T11：交付完成不等于可交付，course / serious 档必须人工签收。"""

    def setUp(self):
        self.state = dw.start("# 规格原文", minimal_result(), require_product_checks=False)

    def test_course_profile_requires_signoff(self):
        self.assertEqual(self.state["gate_profile"], "course")
        self.assertIsNone(self.state["signoff"])
        self.state["status"] = "delivered"
        self.assertTrue(dw.requires_signoff(self.state))

    def test_product_checks_no_longer_changes_profile(self):
        # serious 档已移除：绑了工作区（要产品验收）也仍是 course，避免"看着更严其实一样"
        state = dw.start("# 规格原文", minimal_result(), require_product_checks=True)
        self.assertEqual(state["gate_profile"], "course")
        self.assertTrue(state["require_product_checks"])

    def test_unknown_profile_falls_back_to_course(self):
        state = dw.start("# 规格原文", minimal_result(), gate_profile="serious")
        self.assertEqual(state["gate_profile"], "course")

    def test_demo_profile_skips_gate(self):
        state = dw.start("# 规格原文", minimal_result(), gate_profile="demo")
        state["status"] = "delivered"
        self.assertFalse(dw.requires_signoff(state))

    def test_signoff_rejected_before_delivery(self):
        with self.assertRaises(ValueError):
            dw.signoff(self.state, operator="江艳菲")

    def test_signoff_records_operator_and_is_idempotent(self):
        self.state["status"] = "delivered"
        first = dw.signoff(self.state, operator="江艳菲", cycle=82)
        self.assertEqual(first["signoff"]["by"], "江艳菲")
        self.assertEqual(first["signoff"]["cycle"], 82)
        self.assertFalse(dw.requires_signoff(self.state))
        again = dw.signoff(self.state, operator="别人")
        self.assertTrue(again["already"])
        self.assertEqual(self.state["signoff"]["by"], "江艳菲")

    def test_advance_signoff_branch(self):
        self.state["status"] = "delivered"
        result = dw.advance(self.state, Path(tempfile.mkdtemp()), None, None, answer="江艳菲", action="signoff")
        self.assertEqual(result["signoff"]["by"], "江艳菲")

    def test_session_view_exposes_signoff_button(self):
        import app
        self.state["status"] = "delivered"
        session = {"id": "x", "kind": "delivery", "state": self.state, "revision": 1,
                   "run_id": "", "updated_at": "", "created_at": ""}
        self.assertTrue(app._session_view(session)["state"]["can_signoff"])
        dw.signoff(self.state, operator="江艳菲")
        self.assertFalse(app._session_view(session)["state"].get("can_signoff"))


class ValidationQualityTest(unittest.TestCase):
    """T9：验证质量告警作为 diff_view 首行，把"没有可执行证据"摆在人眼前。"""

    def setUp(self):
        self.state = dw.start("# 规格原文", minimal_result())
        self.state["status"] = "review"

    def test_warning_row_comes_first(self):
        view = dw.diff_view(self.state, warnings=["可执行验收占比 40%，低于 80%"])
        self.assertEqual(view["rows"][0]["kind"], "warning")
        self.assertIn("40%", view["rows"][0]["text"])
        self.assertEqual(view["total"], len(view["rows"]) + view["hidden"])

    def test_no_warning_keeps_original_rows(self):
        view = dw.diff_view(self.state)
        self.assertNotIn("warning", [row["kind"] for row in view["rows"]])


class RepairScopeMetricTest(unittest.TestCase):
    """T10 的可观测性：返工范围要能被前端读出来。"""

    def test_metrics_expose_repair_scope(self):
        import metrics
        state = dw.start("# 规格原文", minimal_result())
        self.assertIsNone(metrics.flow_summary(state)["repair_scope"])
        state["impact_scope"] = [{"cycle": 2, "mode": "direct", "tasks": ["T1", "T2"]}]
        summary = metrics.flow_summary(state)
        self.assertEqual(summary["repair_scope"], "direct")
        self.assertEqual(summary["repair_scope_tasks"], 2)


class MutationSampleTest(unittest.TestCase):
    """T9 的变异抽样脚本：算子能改出等价类变异（不跑真实变异流程）。"""

    def test_add_one_operator(self):
        import importlib.util
        path = Path(__file__).resolve().parent.parent / "scripts" / "mutation_sample.py"
        spec = importlib.util.spec_from_file_location("mutation_sample", path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        name, pattern, _ = next(item for item in module.OPERATORS if item[0] == "add_one")
        text = "limit = 12\n"
        position = module._candidates(text, name, pattern)[0]
        self.assertEqual(module._mutate(text, name, pattern, None, position), "limit = 13\n")

    def test_eq_operator(self):
        import importlib.util
        path = Path(__file__).resolve().parent.parent / "scripts" / "mutation_sample.py"
        spec = importlib.util.spec_from_file_location("mutation_sample", path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        name, pattern, replacement = next(item for item in module.OPERATORS if item[0] == "eq_flip")
        text = "if a == b:"
        position = module._candidates(text, name, pattern)[0]
        self.assertEqual(module._mutate(text, name, pattern, replacement, position), "if a != b:")


if __name__ == "__main__":
    unittest.main()