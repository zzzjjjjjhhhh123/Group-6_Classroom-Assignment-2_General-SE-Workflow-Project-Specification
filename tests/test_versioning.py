"""计划不可变版本快照回归测试：
1. 首次生成 → v1，带配置指纹；
2. 动态重排 → v+1，supersedes 指向旧版本，旧计划数据不被原地修改（冻结）；
3. 连续重排版本号递增；事件流包含版本冻结说明。
"""
from __future__ import annotations

import copy
import os
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

os.environ["SE_WORKFLOW_OFFLINE"] = "1"

from config import DecomposeConfig, OrchestrateConfig  # noqa: E402
from pipeline import Pipeline, simulate  # noqa: E402


def read(name: str) -> str:
    with open(os.path.join(ROOT, "examples", name), "r", encoding="utf-8") as f:
        return f.read()


class TestPlanVersioning(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.p = Pipeline()
        cls.r = cls.p.run(read("spec_case_a.md"), DecomposeConfig(), OrchestrateConfig())

    def test_first_plan_is_v1_with_fingerprint(self):
        plan = self.r["plan"]
        self.assertEqual(plan.get("version"), 1, "首次生成的计划应为 v1")
        self.assertTrue(plan.get("config_fingerprint"), "计划应携带配置指纹")
        self.assertEqual(plan.get("supersedes"), {}, "首版无被取代版本")

    def test_fingerprint_is_deterministic_and_config_sensitive(self):
        from pipeline import _config_fingerprint

        fp1 = _config_fingerprint(DecomposeConfig(), OrchestrateConfig())
        fp2 = _config_fingerprint(DecomposeConfig(), OrchestrateConfig())
        self.assertEqual(fp1, fp2, "同配置指纹应稳定")
        fp3 = _config_fingerprint(DecomposeConfig(), OrchestrateConfig(strategy="max_parallel"))
        self.assertNotEqual(fp1, fp3, "换策略应改变指纹（配置漂移可检出）")

    def test_replan_bumps_version_and_supersedes(self):
        victim = self.r["plan"]["batches"][0]["task_ids"][0]
        sim = simulate(self.r["tasks"], self.r["plan"], [victim])
        done_ids = [e["task_id"] for e in sim["events"] if e["event_type"] == "done"]
        old = copy.deepcopy(self.r["plan"])  # 冻结前留底
        res = self.p.dynamic_replan(
            {"spec": self.r["spec"], "tasks": self.r["tasks"], "plan": self.r["plan"],
             "failed_task_ids": [victim], "done_task_ids": done_ids},
            OrchestrateConfig(),
        )
        self.assertTrue(res["ok"], res.get("error"))
        new = res["plan"]
        self.assertEqual(new["version"], 2, "动态重排应生成 v2")
        self.assertEqual(new["supersedes"].get("plan_id"), old["plan_id"], "supersedes 应指向旧计划")
        self.assertEqual(new["supersedes"].get("version"), 1)
        self.assertEqual(self.r["plan"], old, "旧计划对象必须保持不可变（未被原地修改）")
        self.assertTrue(new.get("config_fingerprint"), "新版本也应携带配置指纹")

    def test_consecutive_replans_increment_version(self):
        r1 = self.r
        victim = r1["plan"]["batches"][0]["task_ids"][0]
        res = self.p.dynamic_replan(
            {"spec": r1["spec"], "tasks": r1["tasks"], "plan": r1["plan"], "failed_task_ids": [victim]},
            OrchestrateConfig(),
        )
        self.assertEqual(res["plan"]["version"], 2)
        victim2 = res["plan"]["batches"][0]["task_ids"][0]
        res2 = self.p.dynamic_replan(
            {"spec": res["spec"], "tasks": res["tasks"], "plan": res["plan"], "failed_task_ids": [victim2]},
            OrchestrateConfig(),
        )
        self.assertEqual(res2["plan"]["version"], 3, "连续重排版本号应递增至 v3")
        self.assertEqual(res2["plan"]["supersedes"].get("version"), 2)

    def test_events_record_version_freeze(self):
        victim = self.r["plan"]["batches"][0]["task_ids"][0]
        res = self.p.dynamic_replan(
            {"spec": self.r["spec"], "tasks": self.r["tasks"], "plan": self.r["plan"], "failed_task_ids": [victim]},
            OrchestrateConfig(),
        )
        msgs = "；".join(e.get("message", "") for e in res["events"])
        self.assertIn("版本冻结", msgs, "重排事件流应记录版本冻结说明")


if __name__ == "__main__":
    unittest.main()
