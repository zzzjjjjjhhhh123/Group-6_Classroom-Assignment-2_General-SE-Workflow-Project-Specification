"""「换需求验证泛化」回归测试（对应对方小组的验收方法）：
1. 互不混入：同一生成器（规则分解引擎）喂三份不同领域规格，
   各自产出的任务只长在自己的领域词汇上，不出现其他规格的独有词；
2. 敏感变更定位：改动一份规格中的一条需求，重新生成后，
   引用未改动需求的任务应逐字不变，变化只落在引用改动需求的任务上。
"""
from __future__ import annotations

import os
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

os.environ["SE_WORKFLOW_OFFLINE"] = "1"

from config import DecomposeConfig, OrchestrateConfig  # noqa: E402
from pipeline import Pipeline  # noqa: E402


def read(name: str) -> str:
    with open(os.path.join(ROOT, "examples", name), "r", encoding="utf-8") as f:
        return f.read()


# 各规格的独有领域词（已验证跨规格不共现，用来判“串味”）
DISTINCT = {
    "spec_case_a.md": ["兴趣小组", "帖子", "运营"],
    "spec_case_b.md": ["门店", "团购", "核销", "优惠券", "实名", "商家", "订单"],
    "spec_case_c.md": ["短视频", "瀑布流", "笔记", "话题", "私信", "裁剪", "推荐流", "发现"],
}


def all_task_text(result) -> str:
    parts = []
    for t in result["tasks"]:
        parts.append(t.get("title", ""))
        parts.append(t.get("deliverable", ""))
        for ac in t.get("acceptance_criteria") or []:
            parts.append(ac)
    return " ".join(parts)


class TestCrossDomainIsolation(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.p = Pipeline()
        cls.results = {name: cls.p.run(read(name), DecomposeConfig(), OrchestrateConfig())
                       for name in DISTINCT}

    def test_all_three_specs_produce_plans(self):
        for name, r in self.results.items():
            self.assertTrue(r["ok"], f"{name} 应能完整跑通")
            self.assertTrue(r["tasks"], f"{name} 应产出任务")
            self.assertTrue(r["plan"]["batches"], f"{name} 应产出批次")

    def test_no_cross_domain_contamination(self):
        """A 的任务文本里不能出现 B/C 的独有词，反之亦然。"""
        texts = {name: all_task_text(r) for name, r in self.results.items()}
        for name, text in texts.items():
            for other, words in DISTINCT.items():
                if other == name:
                    continue
                for w in words:
                    self.assertNotIn(w, text, f"{name} 的任务混入了 {other} 的领域词「{w}」")

    def test_tasks_grounded_in_own_domain(self):
        """每份规格的任务文本必须出现本规格的独有词（防止退化成万能模板）。"""
        for name, text in {n: all_task_text(r) for n, r in self.results.items()}.items():
            hit = sum(1 for w in DISTINCT[name] if w in text)
            self.assertGreaterEqual(hit, 2, f"{name} 的任务应扎根在自己的领域词汇上")


class TestTargetedChange(unittest.TestCase):
    """改动一条需求：只有引用它的任务变化，其余逐字不变。"""

    @classmethod
    def setUpClass(cls):
        cls.p = Pipeline()
        base = read("spec_case_a.md")
        old_line = "[P0] 支持发布图文帖，最多 9 张图，单图不超过 5MB"
        new_line = "[P0] 支持发布图文帖，最多 3 张图，单图不超过 2MB"
        assert old_line in base
        cls.r1 = cls.p.run(base, DecomposeConfig(), OrchestrateConfig())
        cls.r2 = cls.p.run(base.replace(old_line, new_line), DecomposeConfig(), OrchestrateConfig())
        # 找到被改动需求对应的 req_id
        req_id = None
        for req in cls.r1["spec"]["requirements"]:
            if "最多 9 张图" in (req.get("text") or ""):
                req_id = req["req_id"]
                break
        assert req_id, "应能在规格中定位被改动的需求条目"
        cls.changed_req = req_id

    @staticmethod
    def _req_ids(t):
        return tuple(sorted(sr.get("req_id", "") for sr in (t.get("source_refs") or [])))

    @staticmethod
    def _task_sig(t):
        return (t.get("title", ""), t.get("deliverable", ""), tuple(t.get("acceptance_criteria") or []),
                t.get("estimate_days"), tuple(t.get("depends_on") or []))

    def test_unaffected_tasks_are_bitwise_stable(self):
        """引用未改动需求的任务必须逐字不变（标题/交付物/验收/估时全等）。"""
        def tasks_by_req(result):
            m = {}
            for t in result["tasks"]:
                m.setdefault(self._req_ids(t), []).append(self._task_sig(t))
            return m

        m1, m2 = tasks_by_req(self.r1), tasks_by_req(self.r2)
        common = set(m1) & set(m2)
        self.assertTrue(common, "两版任务应存在共同的 source_refs 分组")
        for key in common:
            if self.changed_req in key:
                continue
            self.assertEqual(sorted(m1[key]), sorted(m2[key]),
                             f"未受影响的需求分组 {key} 的任务不应变化")

    def test_changed_requirement_tasks_differ(self):
        """改动需求对应的任务分组应发生变化（体现在标题/验收文本）。"""
        t1 = [t for t in self.r1["tasks"] if self.changed_req in self._req_ids(t)]
        t2 = [t for t in self.r2["tasks"] if self.changed_req in self._req_ids(t)]
        self.assertTrue(t1 and t2, "两版都应存在引用该需求的任务")
        s1 = sorted(self._task_sig(t) for t in t1)
        s2 = sorted(self._task_sig(t) for t in t2)
        self.assertNotEqual(s1, s2, "被改动需求的任务内容应发生变化")
        text2 = " ".join(t.get("title", "") + " ".join(t.get("acceptance_criteria") or []) for t in t2)
        self.assertIn("3张图", text2, "新任务的验收应体现改动后的参数（3张图）")

    def test_other_requirements_mapping_unchanged(self):
        """两版规格的需求集合中，除被改的一条外其余内容一致（定位到唯一变更）。"""
        r1 = {r["req_id"]: r.get("text", "") for r in self.r1["spec"]["requirements"]}
        r2 = {r["req_id"]: r.get("text", "") for r in self.r2["spec"]["requirements"]}
        self.assertEqual(set(r1), set(r2), "改动一条需求不应增删需求条目")
        changed = [k for k in r1 if r1[k] != r2[k]]
        self.assertEqual(changed, [self.changed_req], f"应有且仅有一条需求变化，实际：{changed}")


if __name__ == "__main__":
    unittest.main()
