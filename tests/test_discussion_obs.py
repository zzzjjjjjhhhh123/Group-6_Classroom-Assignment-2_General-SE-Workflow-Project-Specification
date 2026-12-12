"""作业1（ADR-006）讨论观测事件契约的回归测试：离线可跑，不依赖模型。"""
from __future__ import annotations

import json
import tempfile
import unittest

from discussion_obs import (
    discussion_summary,
    emit_defense,
    emit_discussion_events,
    evidence_packet,
    freeze_manifest,
    validate_discussion_events,
    verify_spec_freeze,
)
from observability import RunRecorder, read_events


def _fake_draft() -> dict:
    """结构与 idea_to_spec 返回值一致（离线模板路径），字段不编造。"""
    return {
        "mode": "模型生成（多体讨论）",
        "source": "llm",
        "stats": {"modules": 5, "requirements": 14},
        "debate_meta": {
            "flow": "R1a 独立发言×4 → R1b 互评×4 → R2 主持人收敛",
            "independent_calls": 9,
            "calls": [
                {"stage": "propose", "role": "商业分析", "ms": 6231},
                {"stage": "critique", "role": "技术挑刺", "ms": 5410},
                {"stage": "moderate", "role": "Moderator", "ms": 9877},
            ],
        },
        "discussion": [
            {"role": "商业分析", "direction": "聚焦最小闭环",
             "points": [{"content": "想法面向养宠用户。", "basis": "原文",
                         "risk": {"content": "付费意愿未验证", "severity": "中", "trigger": "4周无复访", "need_human": True}},
                        {"content": "先做提醒主流程。", "basis": "画像",
                         "risk": {"content": "", "severity": "", "trigger": "", "need_human": False}}]},
            {"role": "用户体验", "direction": "三步内跑通", "points": [
                {"content": "主流程三步以内。", "basis": "任务路径",
                 "risk": {"content": "实名则重做", "severity": "中", "trigger": "涉及支付", "need_human": True}}]},
            {"role": "技术挑刺", "direction": "先定数据边界", "points": [
                {"content": "并发与状态是最大风险。", "basis": "画像",
                 "risk": {"content": "", "severity": "", "trigger": "", "need_human": False}}]},
            {"role": "架构与方案", "direction": "按业务对象拆模块", "points": [
                {"content": "档案、提醒、寄养各自成模块。", "basis": "业务对象",
                 "risk": {"content": "", "severity": "", "trigger": "", "need_human": False}}]},
        ],
        "critiques": [
            {"role": "技术挑刺", "target_role": "商业分析", "stance": "反驳", "content": "验证要带埋点。",
             "risk": {"content": "", "severity": "", "trigger": "", "need_human": False}},
            {"role": "商业分析", "target_role": "用户体验", "stance": "支持", "content": "同意三步主流程。",
             "risk": {"content": "", "severity": "", "trigger": "", "need_human": False}},
            {"role": "商业分析", "target_role": "技术挑刺", "stance": "补充", "content": "补充合规风险。",
             "risk": {"content": "隐私边界", "severity": "高", "trigger": "采集手机号", "need_human": True}},
        ],
        "proposals": [
            {"name": "方案 A · 最小闭环", "goal": "先跑通主流程", "capabilities": ["提醒"],
             "boundary": ["不含支付"], "risks": ["功能少"], "conditions": "快速验证"},
            {"name": "方案 B · 首版完整", "goal": "覆盖主要能力", "capabilities": ["提醒", "档案"],
             "boundary": ["不含运营后台"], "risks": ["周期长"], "conditions": "需求把握大"},
        ],
        "evaluations": [
            {"role": "商业分析", "proposal": "方案 A · 最小闭环", "verdict": "支持", "comment": "风险最小。",
             "risk": {"content": "", "severity": "", "trigger": "", "need_human": False}},
            {"role": "技术挑刺", "proposal": "方案 B · 首版完整", "verdict": "质疑", "comment": "返工概率高。",
             "risk": {"content": "周期与质量", "severity": "高", "trigger": "首版交付5项以上", "need_human": True}},
        ],
        "rebuttals": [
            {"role": "技术挑刺", "target_role": "商业分析", "stance": "补充", "content": "同意但需埋点。",
             "risk": {"content": "", "severity": "", "trigger": "", "need_human": False}},
            {"role": "商业分析", "target_role": "技术挑刺", "stance": "反驳", "content": "首版埋点成本低。",
             "risk": {"content": "", "severity": "", "trigger": "", "need_human": False}},
        ],
        "consensus": {
            "agreed": ["先跑通主流程", "风险写明触发条件"],
            "diverged": [{"topic": "方案B时序", "sides": [{"role": "技术挑刺", "view": "返工概率高"}], "resolution": "需用户拍板"}],
            "suggestion": {"proposal": "方案 A · 最小闭环", "reason": "3票支持"},
        },
        "converge_mode": "模型收敛",
    }


class TestEmitDiscussionEvents(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = self._tmp.name
        self.rec = RunRecorder.start(self.root, template="idea-to-spec")

    def tearDown(self):
        self._tmp.cleanup()

    def _events(self):
        return read_events(self.root, self.rec.run_id)

    def test_round1_event_counts_and_fields(self):
        n = emit_discussion_events(self.rec, _fake_draft())
        self.assertEqual(n, 7)  # 4 speak + 2 critique(假数据只有2个角色互评，按评价方聚合) + 1 moderate
        types = [e["type"] for e in self._events()]
        self.assertEqual(types.count("discussion.speak"), 4)
        self.assertEqual(types.count("discussion.critique"), 2)
        self.assertEqual(types.count("discussion.moderate"), 1)
        speak = next(e for e in self._events() if e["type"] == "discussion.speak")
        self.assertEqual(speak["stage"], "idea")
        self.assertEqual(speak["actor"], "商业分析")
        self.assertEqual(speak["data"]["duration_ms"], 6231)
        self.assertEqual(speak["data"]["point_count"], 2)
        critique = next(e for e in self._events() if e["actor"] == "技术挑刺" and e["type"] == "discussion.critique")
        self.assertEqual(critique["data"]["duration_ms"], 5410)
        self.assertEqual(critique["data"]["stance_summary"], {"支持": 0, "反驳": 1, "补充": 0})

    def test_round2_only(self):
        draft = _fake_draft()
        emit_discussion_events(self.rec, draft)
        before = len(self._events())
        n = emit_discussion_events(self.rec, draft, round2_only=True)
        self.assertEqual(n, 2)  # 1 rebuttal + 1 consensus
        types = [e["type"] for e in self._events()[before:]]
        self.assertEqual(types, ["discussion.rebuttal", "discussion.consensus"])
        cons = self._events()[-1]["data"]
        self.assertEqual(cons["mode"], "模型收敛")
        self.assertEqual(cons["agreed_count"], 2)
        self.assertEqual(cons["diverged_count"], 1)
        self.assertEqual(cons["need_human_count"], 4)  # 2发言 + 1互评 + 1评价
        self.assertEqual(cons["suggestion"]["proposal"], "方案 A · 最小闭环")

    def test_defense_event(self):
        emit_defense(self.rec, "LLM_CALL_FAILED", "超时", "fallback_template", "R1a")
        ev = self._events()[-1]
        self.assertEqual(ev["type"], "discussion.defense")
        self.assertEqual(ev["status"], "warn")
        self.assertEqual(ev["data"]["code"], "LLM_CALL_FAILED")
        self.assertEqual(ev["data"]["action"], "fallback_template")
        self.assertEqual(ev["stage"], "idea")

    def test_none_recorder_is_silent(self):
        self.assertEqual(emit_discussion_events(None, _fake_draft()), 0)
        self.assertIsNone(emit_defense(None, "X", "y", "z", "R1a"))

    def test_events_are_strict_json_lines(self):
        emit_discussion_events(self.rec, _fake_draft())
        emit_discussion_events(self.rec, _fake_draft(), round2_only=True)
        emit_defense(self.rec, "CONVERGE_INVALID", "缺推荐方案", "fallback_rule", "converge")
        with open(self.rec.events_path, "r", encoding="utf-8") as f:
            for line in f:
                self.assertIsInstance(json.loads(line), dict)


class TestDiscussionSummary(unittest.TestCase):
    def test_summary_math(self):
        with tempfile.TemporaryDirectory() as root:
            rec = RunRecorder.start(root, template="idea-to-spec")
            draft = _fake_draft()
            emit_discussion_events(rec, draft)
            emit_discussion_events(rec, draft, round2_only=True)
            emit_defense(rec, "ROLE_EMPTY_VIEW", "无有效观点", "fallback_template", "R1a")
            events = read_events(root, rec.run_id)
        s = discussion_summary(events)
        self.assertEqual(len(s["speak"]), 4)
        self.assertEqual(s["stances"], {"支持": 1, "反驳": 2, "补充": 2})  # 互评(支持1+反驳1+补充1) + 回应(补充1+反驳1)
        self.assertEqual(s["rebuttal_count"], 2)
        self.assertEqual(s["need_human_count"], 4)
        self.assertEqual(s["defense"]["total"], 1)
        self.assertEqual(s["defense"]["by_code"], {"ROLE_EMPTY_VIEW": 1})
        self.assertEqual(s["moderate"]["requirement_count"], 14)
        self.assertEqual(s["converge"]["mode"], "模型收敛")

    def test_quality_gate_marks_template_discussion_as_formal_only(self):
        """V1.3：规则收敛不得被复盘当成真实交锋。"""
        draft = _fake_draft()
        draft["mode"] = "快速模板"
        draft["converge_mode"] = "规则收敛"
        with tempfile.TemporaryDirectory() as root:
            rec = RunRecorder.start(root, template="idea-to-spec")
            emit_discussion_events(rec, draft)
            emit_discussion_events(rec, draft, round2_only=True)
            events = read_events(root, rec.run_id)
        quality = discussion_summary(events)["quality"]
        self.assertEqual(quality["verdict"], "formal_only")
        self.assertFalse(quality["model_backed"])
        self.assertTrue(any("非模型收敛" in w for w in quality["warnings"]))
        self.assertTrue(any("拍板点堆积" in w for w in quality["warnings"]))
        self.assertGreaterEqual(quality["target_role_coverage"], 2)

    def test_quality_gate_accepts_model_backed_discussion(self):
        with tempfile.TemporaryDirectory() as root:
            rec = RunRecorder.start(root, template="idea-to-spec")
            draft = _fake_draft()
            emit_discussion_events(rec, draft)
            emit_discussion_events(rec, draft, round2_only=True)
            events = read_events(root, rec.run_id)
        quality = discussion_summary(events)["quality"]
        self.assertTrue(quality["model_backed"])
        self.assertEqual(quality["verdict"], "needs_human_triage")
        self.assertFalse(any("非模型收敛" in w for w in quality["warnings"]))

    def test_spec_freeze_detects_drift(self):
        """冻结清单靠 sha256 + 长度复核，正文一改就判漂移。"""
        text = "# 产品：演示\n\n## 验收条件\n- 可发布\n"
        manifest = freeze_manifest(text, spec_version="abc", issues=4, cycle=1)
        self.assertEqual(manifest["kind"], "design-spec")
        self.assertEqual(len(manifest["sha256"]), 64)
        self.assertTrue(verify_spec_freeze(text + "\n", manifest))
        self.assertFalse(verify_spec_freeze(text + "- 新增需求\n", manifest))
        self.assertFalse(verify_spec_freeze(text, {}))
        self.assertEqual(manifest["depends_on"], {"spec_version": "abc", "issues": 4, "cycle": 1})


class TestDiscussionQualityV14(unittest.TestCase):
    """V1.4：观测自校验、人工闸门、分级回退与证据包压缩。"""

    def _events(self, draft=None):
        tmp = tempfile.TemporaryDirectory()
        rec = RunRecorder.start(tmp.name, template="idea-to-spec")
        draft = draft or _fake_draft()
        emit_discussion_events(rec, draft)
        emit_discussion_events(rec, draft, round2_only=True)
        return tmp, read_events(tmp.name, rec.run_id)

    def test_contract_validator_catches_broken_seq_and_bad_stance(self):
        tmp, events = self._events()
        try:
            self.assertTrue(validate_discussion_events(events)["ok"])
            bad = [dict(e) for e in events]
            bad[1] = {**bad[1], "seq": bad[0]["seq"]}
            result = validate_discussion_events(bad)
            self.assertFalse(result["ok"])
            self.assertTrue(any("seq 不连续" in x for x in result["errors"]))

            bad2 = [dict(e) for e in events]
            for e in bad2:
                if e["type"] == "discussion.critique":
                    e["data"] = {"role": e["actor"],
                                 "critiques": [{"role": "技术挑刺", "target_role": "商业分析", "stance": "同意"}]}
                    break
            result2 = validate_discussion_events(bad2)
            self.assertFalse(result2["ok"])
            self.assertTrue(any("非法 stance" in x for x in result2["errors"]))
        finally:
            tmp.cleanup()

    @staticmethod
    def _append(events, etype, data):
        seq = max([e.get("seq", 0) for e in events if isinstance(e, dict)], default=0) + 1
        events.append({"seq": seq, "type": etype, "stage": "requirements",
                       "actor": "测试", "status": "ok", "data": data})

    def test_human_gate_and_rollback_funnel(self):
        tmp, events = self._events()
        try:
            s = discussion_summary(events)
            self.assertEqual(s["human_gates"]["status"], "unresolved")  # need_human=4，还没有裁决事件
            self.assertEqual(s["human_gates"]["need_human"], 4)
            self.assertEqual(s["digest"]["human_gate"], "unresolved")

            self._append(events, "discussion.decision",
                         {"question": "要不要做支付？", "answer": "首版不做", "cycle": 1})
            s2 = discussion_summary(events)
            self.assertEqual(s2["human_gates"]["status"], "resolved")
            self.assertEqual(s2["human_gates"]["decision_count"], 1)
            self.assertEqual(s2["digest"]["human_gate"], "resolved")
        finally:
            tmp.cleanup()

    def test_rollback_funnel_counts_review_rejection_and_ask_user(self):
        tmp, events = self._events()
        try:
            self._append(events, "discussion.defense",
                         {"code": "REVIEW_REJECTED", "detail": "审查打回",
                          "action": "return_to_intake", "phase": "review"})
            self._append(events, "discussion.defense",
                         {"code": "MAX_ROUNDS_EXCEEDED", "detail": "超轮次",
                          "action": "ask_user", "phase": "discussion"})
            funnel = discussion_summary(events)["rollback_funnel"]
            self.assertEqual(funnel["to_intake"], 1)
            self.assertEqual(funnel["ask_user"], 1)
            self.assertEqual(funnel["degraded"], 0)
        finally:
            tmp.cleanup()

    def test_evidence_packet_is_compact_and_cited(self):
        events = [
            {"seq": 1, "type": "discussion.issue",
             "data": {"action": "summarize", "topic": "范围", "outcome": "agreed", "summary": "首版不做支付"}},
            {"seq": 2, "type": "discussion.issue",
             "data": {"action": "summarize", "topic": "排期", "outcome": "changes", "summary": "排期需重开"}},
            {"seq": 3, "type": "discussion.issue",
             "data": {"action": "summarize", "topic": "埋点", "outcome": "agreed", "summary": "保留最小埋点"}},
            {"seq": 4, "type": "discussion.decision",
             "data": {"question": "要不要做支付？", "answer": "首版不做"}},
            {"seq": 5, "type": "discussion.defense",
             "data": {"code": "MAX_ROUNDS_EXCEEDED", "topic": "排期", "detail": "讨论超轮次"}},
            {"seq": 6, "type": "discussion.consensus",
             "data": {"mode": "模型收敛", "spec_version": "abc123", "agreed_count": 2, "diverged_count": 1}},
            {"seq": 7, "type": "discussion.speak",
             "data": {"role": "商业分析", "points": [
                 {"risk": {"content": "付费意愿未验证", "severity": "中", "need_human": True}}]}},
        ]
        packet = evidence_packet(events, max_items=1)
        self.assertTrue(packet["truncated"])
        self.assertTrue(packet["agreed"])
        self.assertTrue(packet["diverged"])
        self.assertIn("seq:", packet["agreed"][0]["ref"])
        self.assertTrue(all(item["ref"].startswith("seq:") for item in packet["decisions"]))
        self.assertLessEqual(len(packet["risks"]), 1)
        self.assertIn("spec_version", packet["spec"])
        self.assertEqual(packet["overflow"]["agreed"], 1)
        small = evidence_packet([], max_items=1)
        self.assertFalse(small["truncated"])


if __name__ == "__main__":
    unittest.main()
