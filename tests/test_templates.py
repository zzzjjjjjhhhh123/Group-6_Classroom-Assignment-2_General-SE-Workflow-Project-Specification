"""M4 项目类型模板：加载、合并优先级、阶段序列真实变化的回归测试。

全部离线运行，不依赖模型与网络。
"""
from __future__ import annotations

import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import app
from config import LLMConfig
from pipeline import Pipeline
from templates import get_template, list_templates, template_snapshot
from config import DecomposeConfig, OrchestrateConfig


class TemplateLibraryTest(unittest.TestCase):
    def test_list_returns_four_unique_templates_with_default_first(self):
        tpls = list_templates()
        self.assertGreaterEqual(len(tpls), 4)
        keys = [t["key"] for t in tpls]
        self.assertEqual(len(keys), len(set(keys)))
        self.assertEqual(tpls[0]["key"], "web-app")
        for t in tpls:
            self.assertTrue(t["name"])
            self.assertIsInstance(t["stages"], dict)
            self.assertTrue(all(g.startswith("G") for g in t["gates"]))

    def test_get_template_and_invalid_keys(self):
        da = get_template("data-analysis")
        self.assertIsNotNone(da)
        self.assertIs(da["stages"].get("converge"), False, "数据分析模板应跳过二轮收敛")
        mp = get_template("mini-program")
        self.assertIs(mp["decompose"]["auto_review_task"], True, "小程序模板应开评审任务")
        self.assertIsNone(get_template("不存在"))
        self.assertIsNone(get_template("../secret"))
        self.assertIsNone(get_template(""))

    def test_snapshot_without_template_uses_fallback(self):
        snap = template_snapshot(None, fallback_key="web-app")
        self.assertEqual(snap["key"], "web-app")
        snap2 = template_snapshot(get_template("mini-program"))
        self.assertEqual(snap2["key"], "mini-program")
        self.assertEqual(snap2["stages"], {"converge": True})


class TemplateMergeTest(unittest.TestCase):
    def test_body_fields_override_template_defaults(self):
        tpl, dcfg, ocfg = app._template_merged_cfgs({
            "template": "mini-program",
            "decompose": {"granularity": "fine"},       # 显式字段覆盖模板
            "orchestrate": {"max_parallel": 6},
        })
        self.assertEqual(tpl["key"], "mini-program")
        self.assertEqual(dcfg.granularity, "fine")
        self.assertTrue(dcfg.auto_review_task, "模板里的评审开关应生效")
        self.assertEqual(ocfg.max_parallel, 6)
        self.assertEqual(ocfg.strategy, "role_batch", "模板编排策略应打底")

    def test_unknown_template_falls_back_to_defaults(self):
        tpl, dcfg, ocfg = app._template_merged_cfgs({"template": "不存在", "decompose": {}, "orchestrate": {}})
        self.assertIsNone(tpl)
        self.assertEqual(dcfg.granularity, "medium")
        self.assertEqual(ocfg.max_parallel, 3)


class TemplateBehaviorTest(unittest.TestCase):
    """验收标准：换模板后阶段序列真实变化。"""

    def test_converge_stage_actually_skipped(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        saved_root, saved_cfg = app.ROOT, app._LLM_CFG
        app.ROOT = tmp.name
        app._LLM_CFG = LLMConfig(enabled=False)  # 强制离线规则路径
        try:
            light = app.build_draft("做一个季度销售数据的自动分析看板", template=get_template("data-analysis"))
            full = app.build_draft("做一个季度销售数据的自动分析看板", template=get_template("web-app"))
        finally:
            app.ROOT, app._LLM_CFG = saved_root, saved_cfg
        self.assertEqual(light.get("converge_mode"), "模板跳过收敛")
        self.assertEqual(light.get("rebuttals"), [])
        self.assertTrue(full.get("rebuttals"), "全流程模板应有二轮收敛的回应")
        self.assertNotEqual(full.get("converge_mode"), "模板跳过收敛")

    def test_review_stage_actually_added_by_template(self):
        spec_text = """# 产品：模板行为测试产品
## 项目目标
验证模板开关是否改变阶段序列。
## 功能模块
### 订单中心
- 支持创建订单并按状态筛选
- 支持取消未支付订单
### 消息中心
- 订单状态变更时发送站内消息
"""
        pipe = Pipeline()
        pipe.llm_cfg.enabled = False
        pipe.llm_cfg.api_key = ""
        result_plain = pipe.run(spec_text, DecomposeConfig(granularity="coarse", auto_review_task=False), OrchestrateConfig(max_parallel=2))
        kinds_plain = {t["kind"] for t in result_plain["tasks"]}

        pipe2 = Pipeline()
        pipe2.llm_cfg.enabled = False
        pipe2.llm_cfg.api_key = ""
        result_review = pipe2.run(spec_text, DecomposeConfig(granularity="coarse", auto_review_task=True), OrchestrateConfig(max_parallel=2))
        kinds_review = {t["kind"] for t in result_review["tasks"]}

        self.assertNotIn("review", kinds_plain, "默认不开评审任务")
        self.assertIn("review", kinds_review, "打开模板评审开关后应出现评审任务")
        # 评审任务依赖测试任务，形成 编码→测试→评审 闭环
        review_tasks = [t for t in result_review["tasks"] if t["kind"] == "review"]
        self.assertTrue(all(t["depends_on"] for t in review_tasks))


if __name__ == "__main__":
    unittest.main()
