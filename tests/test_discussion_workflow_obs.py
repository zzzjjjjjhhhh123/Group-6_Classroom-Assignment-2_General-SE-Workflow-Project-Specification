"""作业1（ADR-006 §7 V1.2）议题制需求工作流状态差分观测的回归测试：离线可跑。"""
from __future__ import annotations

import tempfile
import unittest

from discussion_obs import emit_requirements_diff
from observability import RunRecorder, read_events


def _base_state() -> dict:
    return {"idea": "做一个宠物寄养小程序", "phase": "discussion", "max_rounds": 2,
            "answers": [], "issues": [], "history": [], "cycle": 1,
            "question": "", "draft": "", "spec_version": "", "feedback": []}


def _issue_with_messages() -> dict:
    return {"id": "discussion-1-1", "title": "用户目标与功能边界",
            "roles": ["产品分析", "用户体验"],
            "messages": [{"role": "产品分析", "text": "目标用户是养宠学生", "round": 1},
                         {"role": "用户体验", "text": "主流程三步以内", "round": 1}],
            "round": 1, "outcome": "", "summary": ""}


class TestRequirementsDiff(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.rec = RunRecorder.start(self._tmp.name, template="requirements")

    def tearDown(self):
        self._tmp.cleanup()

    def _types(self):
        return [e["type"] for e in read_events(self._tmp.name, self.rec.run_id)]

    def test_speak_with_topic_and_round(self):
        before, after = _base_state(), dict(_base_state(), issues=[_issue_with_messages()])
        n = emit_requirements_diff(self.rec, before, after)
        self.assertEqual(n, 3)  # 议题开启 + 2条发言
        types = self._types()
        self.assertEqual(types.count("discussion.issue"), 1)
        self.assertEqual(types.count("discussion.speak"), 2)
        speak = next(e for e in read_events(self._tmp.name, self.rec.run_id)
                     if e["type"] == "discussion.speak")
        self.assertEqual(speak["actor"], "产品分析")
        self.assertEqual(speak["data"]["topic"], "用户目标与功能边界")
        self.assertEqual(speak["data"]["round"], 1)
        self.assertEqual(speak["data"]["topic_id"], "discussion-1-1")

    def test_issue_summarize(self):
        done = _issue_with_messages()
        done.update(outcome="agreed", summary="目标与边界已确认")
        before = dict(_base_state(), issues=[_issue_with_messages()])
        after = dict(_base_state(), issues=[done],
                     history=[{**done, "phase": "discussion"}])
        n = emit_requirements_diff(self.rec, before, after)
        self.assertEqual(n, 1)
        ev = read_events(self._tmp.name, self.rec.run_id)[-1]
        self.assertEqual(ev["type"], "discussion.issue")
        self.assertEqual(ev["data"]["action"], "summarize")
        self.assertEqual(ev["data"]["outcome"], "agreed")

    def test_max_rounds_ask_user(self):
        stuck = _issue_with_messages()
        stuck["round"] = 2
        after = dict(_base_state(), issues=[stuck], phase="decision",
                     question="首版是否包含寄养预约？")
        n = emit_requirements_diff(self.rec, _base_state(), after)
        types = self._types()
        self.assertEqual(types.count("discussion.defense"), 1)
        self.assertEqual(types.count("discussion.clarify"), 1)
        ev = next(e for e in read_events(self._tmp.name, self.rec.run_id)
                  if e["type"] == "discussion.defense")
        self.assertEqual(ev["data"]["code"], "MAX_ROUNDS_EXCEEDED")
        self.assertEqual(ev["data"]["action"], "ask_user")
        self.assertEqual(ev["status"], "warn")

    def test_user_decision(self):
        before = dict(_base_state(), phase="decision", question="首版是否包含寄养预约？")
        after = dict(_base_state(), answers=[{"question": "首版是否包含寄养预约？", "answer": "包含"}])
        emit_requirements_diff(self.rec, before, after)
        ev = read_events(self._tmp.name, self.rec.run_id)[-1]
        self.assertEqual(ev["type"], "discussion.decision")
        self.assertEqual(ev["actor"], "用户")
        self.assertEqual(ev["data"]["answer"], "包含")

    def test_review_rejected_returns(self):
        before, after = _base_state(), dict(_base_state(), cycle=2,
                                            feedback=["缺少验收条件"])
        emit_requirements_diff(self.rec, before, after)
        ev = next(e for e in read_events(self._tmp.name, self.rec.run_id)
                  if e["type"] == "discussion.defense")
        self.assertEqual(ev["data"]["code"], "REVIEW_REJECTED")
        self.assertEqual(ev["data"]["action"], "return_to_intake")

    def test_draft_and_approved(self):
        before = dict(_base_state(), draft="")
        after = dict(_base_state(), draft="# 产品：宠物寄养\n\n## 验收条件\n- 可预约",
                     phase="approved", spec_version="abc123",
                     history=[{**_issue_with_messages(), "outcome": "agreed", "phase": "discussion"}])
        emit_requirements_diff(self.rec, before, after)
        types = self._types()
        self.assertEqual(types.count("discussion.draft"), 1)
        self.assertEqual(types.count("discussion.consensus"), 1)
        cons = next(e for e in read_events(self._tmp.name, self.rec.run_id)
                    if e["type"] == "discussion.consensus")
        self.assertEqual(cons["data"]["mode"], "审查通过")
        self.assertEqual(cons["data"]["spec_version"], "abc123")

    def test_no_change_no_events(self):
        state = dict(_base_state(), issues=[_issue_with_messages()])
        self.assertEqual(emit_requirements_diff(self.rec, state, state), 0)

    def test_none_recorder_silent(self):
        self.assertEqual(emit_requirements_diff(None, _base_state(), _base_state()), 0)

    def test_summary_covers_topic_workflow(self):
        """复盘统计必须覆盖 V1.2 议题制事件（议题/澄清/拍板/草稿/按议题发言）。"""
        from discussion_obs import discussion_summary
        before = dict(_base_state(), draft="")
        after = dict(_base_state(),
                     issues=[_issue_with_messages()],
                     history=[{**_issue_with_messages(), "outcome": "agreed", "phase": "discussion"}],
                     draft="# 产品：宠物寄养", phase="approved", spec_version="v1")
        emit_requirements_diff(self.rec, before, after)
        s = discussion_summary(read_events(self._tmp.name, self.rec.run_id))
        self.assertEqual(s["issues"]["opened"], 1)
        self.assertEqual(s["issues"]["summarized"], 1)
        self.assertEqual(s["issues"]["outcomes"], {"agreed": 1})
        self.assertEqual(s["speak_by_topic"], [{"topic": "用户目标与功能边界", "count": 2}])
        self.assertEqual(s["converge"]["mode"], "审查通过")
        # 旧三阶段统计字段不缺失
        self.assertIn("stances", s)
        self.assertIn("critique_events", s)


if __name__ == "__main__":
    unittest.main()
