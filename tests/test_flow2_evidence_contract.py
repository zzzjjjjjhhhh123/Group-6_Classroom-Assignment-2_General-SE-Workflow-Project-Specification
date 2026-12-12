"""P0/P1：规格冻结清单统一、流程二证据包、事件契约门禁。

不调模型、不起服务：只跑纯函数与状态机。
"""
import hashlib
import tempfile
import unittest
from pathlib import Path

import delivery_workflow as dw
import discussion_obs
import metrics

from tests.test_flow2_contract_closure import minimal_result


class FreezeManifestTest(unittest.TestCase):
    """P0：流程二与流程一共用同一套冻结口径（strip 后哈希 + 字数）。"""

    def setUp(self):
        self.text = "# 规格原文\n\n1. 保存账目\n"
        self.state = dw.start(self.text, minimal_result(), require_product_checks=False)

    def test_start_records_shared_manifest(self):
        self.assertEqual(self.state["spec_version"], discussion_obs.spec_fingerprint(self.text))
        self.assertTrue(discussion_obs.verify_spec_freeze(self.text, self.state["spec_freeze"]))
        self.assertEqual(self.state["spec_freeze"]["kind"], "design-spec")

    def test_trailing_whitespace_is_not_drift(self):
        self.state["spec_text"] = self.text + "\n\n"
        dw.assert_spec_frozen(self.state)          # 不应抛错

    def test_real_edit_is_drift(self):
        self.state["spec_text"] = self.text + "\n2. 新增一条需求\n"
        with self.assertRaises(ValueError):
            dw.assert_spec_frozen(self.state)

    def test_legacy_session_without_manifest_still_works(self):
        legacy = dw.start(self.text, minimal_result(), require_product_checks=False)
        legacy.pop("spec_freeze")
        legacy["spec_version"] = hashlib.sha256(self.text.encode("utf-8")).hexdigest()
        dw.assert_spec_frozen(legacy)              # 旧口径（未 strip）仍被接受
        legacy["spec_text"] = self.text + "\n2. 偷改\n"
        with self.assertRaises(ValueError):
            dw.assert_spec_frozen(legacy)


class EvidencePacketTest(unittest.TestCase):
    """P1：把会话压成自包含证据包，替代整份 history 进 prompt。"""

    def setUp(self):
        self.state = dw.start("# 规格原文", minimal_result(), require_product_checks=False)
        self.state["done"] = ["T1"]
        self.state["changes"] = {"T1": {"files": ["tests/test_a.py"], "tools": ["write"]}}
        self.state["user_decisions"] = [{"cycle": 1, "question": "是否授权", "answer": "允许"}]

    def test_packet_shape_and_refs(self):
        self.state["issues"] = [
            {**dw._issue("越界写入 ledger/x.py", ["T1"]), "reason": "scope_dead_end"},
            dw._issue("建议补一条边界用例", ["T1"]),
        ]
        packet = metrics.flow_evidence_packet(self.state, max_items=6)
        self.assertEqual(packet["passed"][0]["task_id"], "T1")
        self.assertEqual(packet["passed"][0]["files"], 1)
        self.assertEqual(len(packet["failed"]), 2)
        # 只有阻断级进 risks
        self.assertEqual(len(packet["risks"]), 1)
        self.assertIn("越界", packet["risks"][0]["message"])
        self.assertTrue(packet["risks"][0]["ref"].startswith("cycle:"))
        self.assertEqual(packet["decisions"][0]["answer"], "允许")
        self.assertEqual(packet["spec"]["tasks"], 1)
        self.assertFalse(packet["truncated"])

    def test_truncation_is_counted(self):
        self.state["issues"] = [dw._issue(f"问题{i}", ["T1"]) for i in range(9)]
        packet = metrics.flow_evidence_packet(self.state, max_items=3)
        self.assertEqual(len(packet["failed"]), 3)
        self.assertEqual(packet["overflow"]["failed"], 6)
        self.assertTrue(packet["truncated"])


class EventContractGateTest(unittest.TestCase):
    """P1：事件流先过门禁再谈结论；降级事件不再是 ok 色。"""

    def test_well_formed_events_pass(self):
        events = [
            {"seq": 1, "type": "batch.start", "actor": "orchestrator", "status": "ok", "data": {"cycle": 1}},
            {"seq": 2, "type": "task.fail", "actor": "execution-agent", "status": "warn",
             "data": {"task_id": "T1", "cycle": 1}},
        ]
        report = metrics.validate_flow_events(events)
        self.assertTrue(report["ok"])
        self.assertEqual(report["flow_events"], 2)

    def test_missing_task_id_and_bad_status(self):
        events = [
            {"seq": 1, "type": "task.fail", "actor": "execution-agent", "status": "bad", "data": {}},
        ]
        report = metrics.validate_flow_events(events)
        self.assertFalse(report["ok"])
        self.assertTrue(any("status 非法" in item for item in report["errors"]))
        self.assertTrue(any("task_id" in item for item in report["warnings"]))

    def test_seq_gap_is_error(self):
        events = [
            {"seq": 1, "type": "batch.start", "actor": "orchestrator", "data": {"cycle": 1}},
            {"seq": 3, "type": "task.start", "actor": "execution-agent", "data": {"task_id": "T1"}},
        ]
        report = metrics.validate_flow_events(events)
        self.assertFalse(report["ok"])
        self.assertTrue(any("seq 不连续" in item for item in report["errors"]))

    def test_repair_cap_event_is_warn(self):
        class Recorder:
            def __init__(self):
                self.events = []

            def emit(self, etype, stage="", actor="system", status="ok", data=None):
                self.events.append({"type": etype, "status": status, "data": data or {}})

        state = dw.start("# 规格原文", minimal_result(), require_product_checks=False)
        state["issues"] = [dw._issue("审查不通过", ["T1"])]
        state["cycle"] = dw.MAX_REPAIR_CYCLE
        recorder = Recorder()
        dw._repair(state, None, None, None, recorder)
        self.assertEqual(recorder.events[-1]["type"], "repair.cap")
        self.assertEqual(recorder.events[-1]["status"], "warn")


if __name__ == "__main__":
    unittest.main()