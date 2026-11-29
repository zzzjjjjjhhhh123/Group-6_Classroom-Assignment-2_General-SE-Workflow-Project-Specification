"""计划导出（Markdown WBS + Mermaid）与覆盖分级校验的回归测试。

借鉴对齐小组的两项能力并落到本工程口径：
1. export.export_all：spec/tasks/plan 的 dict 结构 → 可贴进文档的 WBS 与 Mermaid 文本；
2. contracts.validate_coverage_gate：需求覆盖缺口为 Error、质量隐患为 Warning，fail-visible。
全部离线运行，不依赖模型与网络。
"""
from __future__ import annotations

import os
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

os.environ["SE_WORKFLOW_OFFLINE"] = "1"

from config import DecomposeConfig, OrchestrateConfig  # noqa: E402
from contracts import validate_coverage_gate  # noqa: E402
from export import export_all, mermaid_flow, wbs_markdown  # noqa: E402
from pipeline import Pipeline  # noqa: E402
from spec_parser import parse_spec  # noqa: E402


def read(name: str) -> str:
    with open(os.path.join(ROOT, "examples", name), "r", encoding="utf-8") as f:
        return f.read()


class ExportTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.result = Pipeline().run(read("spec_case_a.md"), DecomposeConfig(), OrchestrateConfig())
        cls.out = export_all(cls.result["spec"], cls.result["tasks"], cls.result["plan"])

    def test_wbs_contains_overview_and_batches(self):
        md = self.out["wbs_md"]
        self.assertIn("# " + self.result["spec"]["product"] + " · 任务分解 WBS", md)
        self.assertIn("| 任务 | 模块 | 类型 |", md, "应有任务总览表")
        self.assertIn("## 执行计划", md)
        self.assertIn("### 批次 1", md)
        first = self.result["tasks"][0]["task_id"]
        self.assertIn(first, md)
        # 每条任务都应带需求出处行
        self.assertIn("需求出处：", md)

    def test_wbs_lists_blocked_section_when_present(self):
        tasks = [dict(t) for t in self.result["tasks"]]
        # 把所有任务标为待确认 → 全部不进批次
        for t in tasks:
            t["status"] = "pending"
        plan = dict(self.result["plan"])
        plan["batches"] = []
        md = wbs_markdown(self.result["spec"], tasks, plan)
        self.assertIn("未进入执行批次", md)

    def test_mermaid_has_nodes_edges_and_batches(self):
        mm = self.out["mermaid"]
        self.assertTrue(mm.startswith("flowchart LR"))
        self.assertIn("subgraph", mm, "有计划时应按批次分组")
        deps = sum(len(t.get("depends_on") or []) for t in self.result["tasks"])
        self.assertEqual(mm.count(" --> "), deps, "每条依赖应有一条边")
        # 标题里的引号不能破坏 mermaid 语法
        self.assertNotIn('\\"', mm)

    def test_mermaid_without_plan_still_renders(self):
        mm = mermaid_flow(self.result["tasks"], {})
        self.assertTrue(mm.startswith("flowchart LR"))
        self.assertNotIn("subgraph", mm)
        self.assertIn(" --> ", mm)


class CoverageGateTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.result = Pipeline().run(read("spec_case_a.md"), DecomposeConfig(), OrchestrateConfig())
        cls.spec = parse_spec(read("spec_case_a.md"))

    def test_full_coverage_passes_gate(self):
        gate = validate_coverage_gate([_rebuild(dict(t)) for t in self.result["tasks"]], self.spec)
        self.assertTrue(gate["ok"], "样例规格全覆盖时不应有 Error")
        self.assertEqual(gate["error_count"], 0)

    def test_unmapped_requirement_is_error(self):
        spec_dict = self.result["spec"]
        req_id = spec_dict["requirements"][0]["req_id"]
        tasks = [dict(t) for t in self.result["tasks"] if req_id not in
                 [r["req_id"] for r in (t.get("source_refs") or [])]]
        gate = validate_coverage_gate(
            [_rebuild(t) for t in tasks], parse_spec(read("spec_case_a.md"))
        )
        self.assertFalse(gate["ok"])
        self.assertEqual(gate["error_count"], 1)
        self.assertEqual(gate["issues"][0]["level"], "error")
        self.assertEqual(gate["issues"][0]["code"], "coverage.missing")
        self.assertIn(req_id, gate["issues"][0]["message"])

    def test_unclaimed_acceptance_is_warning(self):
        spec = parse_spec(read("spec_case_a.md"))
        tasks = [_rebuild(dict(t)) for t in self.result["tasks"]]
        if spec.acceptance:
            from contracts import DesignSpec
            # 构造一条无人认领的验收条件
            spec2 = DesignSpec(
                spec_id=spec.spec_id, product=spec.product, goal=spec.goal,
                modules=spec.modules, requirements=spec.requirements,
                constraints=spec.constraints,
                acceptance=list(spec.acceptance) + ["量子加密传输延迟低于三纳秒"],
                questions=spec.questions,
            )
            gate = validate_coverage_gate(tasks, spec2)
            codes = [i["code"] for i in gate["issues"]]
            self.assertIn("coverage.acceptance", codes)
            self.assertTrue(all(i["level"] == "warning" for i in gate["issues"] if i["code"] == "coverage.acceptance"))

    def test_run_response_includes_validation(self):
        self.assertIn("validation", self.result)
        v = self.result["validation"]
        self.assertIn("issues", v)
        self.assertIn("coverage_ratio", v)


def _rebuild(t: dict):
    """dict → Task（供需要对象口径的校验函数使用）。"""
    from contracts import SourceRef, Task as TaskObj
    return TaskObj(
        task_id=t["task_id"], title=t.get("title", ""), description=t.get("description", ""),
        module=t.get("module", ""), kind=t.get("kind", "backend"),
        deliverable=t.get("deliverable", ""), acceptance_criteria=list(t.get("acceptance_criteria") or []),
        depends_on=list(t.get("depends_on") or []), suggested_role=t.get("suggested_role", "backend"),
        estimate_days=float(t.get("estimate_days") or 1.0), priority=t.get("priority", "P1"),
        source_refs=[SourceRef(r["req_id"], r.get("section", ""), r.get("line", 0), r.get("quote", ""))
                     for r in (t.get("source_refs") or [])],
        status=t.get("status", "ready"), pending_reason=t.get("pending_reason", ""),
        origin=t.get("origin", "rule"),
    )


if __name__ == "__main__":
    unittest.main()
