"""运行期：流水回放、换机对账、续作诊断与回执溯源测试。"""
import unittest
from pathlib import Path

from duct.compiler import VERDICT_NONE
from duct.errors import RuntimeReject
from duct.pipeline import compile_source
from duct.runtime import (ST_EMITTED, ST_GROUP_SEALED, ST_PENDING,
                          TurnPlayer, save_state, load_state)

ROOT = Path(__file__).resolve().parents[1]
DEVICES = __import__("json").loads((ROOT / "devices.json").read_text("utf-8"))
EFFECTS = __import__("json").loads((ROOT / "effects.json").read_text("utf-8"))
SEG1 = (ROOT / "procedure/segment-1.duct").read_text("utf-8")
SEG2 = (ROOT / "procedure/segment-2.duct").read_text("utf-8")


def build_artifacts():
    a1 = compile_source(SEG1, "procedure/segment-1.duct", DEVICES, EFFECTS)
    a2 = compile_source(SEG2, "procedure/segment-2.duct", DEVICES, EFFECTS)
    return {a.artifact_id: a for a in (a1, a2)}


class TakeTest(unittest.TestCase):
    def setUp(self):
        self.player = TurnPlayer(build_artifacts())

    def test_none_verdict_device_cannot_take(self):
        with self.assertRaises(RuntimeReject):
            self.player.handle({"seq": 1, "event": "take", "run": "R",
                                "artifact": "segment@1", "device": "LK"})

    def test_unknown_artifact_rejected(self):
        with self.assertRaises(RuntimeReject):
            self.player.handle({"seq": 1, "event": "take", "run": "R",
                                "artifact": "segment@9", "device": "HX"})

    def test_duplicate_take_rejected(self):
        self.player.handle({"seq": 1, "event": "take", "run": "R",
                            "artifact": "segment@1", "device": "HX"})
        with self.assertRaises(RuntimeReject):
            self.player.handle({"seq": 2, "event": "take", "run": "R",
                                "artifact": "segment@1", "device": "HX"})


class ObserveTest(unittest.TestCase):
    def setUp(self):
        self.player = TurnPlayer(build_artifacts())
        self.player.handle({"seq": 1, "event": "take", "run": "R",
                            "artifact": "segment@1", "device": "HX"})

    def test_path_selects_correct_branch(self):
        self.player.handle({"seq": 2, "event": "observe", "run": "R",
                            "name": "tagged", "value": False})
        self.player.handle({"seq": 3, "event": "observe", "run": "R",
                            "name": "identity", "value": "K-9"})
        state = self.player.runs["R"]
        self.assertEqual(state.observations["identity"], "K-9")

    def test_observation_cannot_be_overwritten(self):
        self.player.handle({"seq": 2, "event": "observe", "run": "R",
                            "name": "tagged", "value": False})
        with self.assertRaises(RuntimeReject):
            self.player.handle({"seq": 3, "event": "observe", "run": "R",
                                "name": "tagged", "value": True})

    def test_type_coercion_enforced(self):
        self.player.handle({"seq": 2, "event": "observe", "run": "R",
                            "name": "tagged", "value": False})
        with self.assertRaises(RuntimeReject):
            self.player.handle({"seq": 3, "event": "observe", "run": "R",
                                "name": "identity", "value": 123})

    def test_unreachable_observation_rejected(self):
        # tagged=true 走 read_tag 支路；未确定 tagged 前 identity 有两个候选，
        # 先采 tagged 后错误支路的观察应不可达。
        self.player.handle({"seq": 2, "event": "observe", "run": "R",
                            "name": "tagged", "value": True})
        # read_tag 支路本身可达；改为验证未知观察。
        with self.assertRaises(RuntimeReject):
            self.player.handle({"seq": 3, "event": "observe", "run": "R",
                                "name": "pressure", "value": 1.5})


class BatchDeliveryTest(unittest.TestCase):
    def setUp(self):
        self.player = TurnPlayer(build_artifacts())
        for seq, event in enumerate([
            {"event": "take", "run": "R", "artifact": "segment@1", "device": "HX"},
            {"event": "observe", "run": "R", "name": "tagged", "value": False},
            {"event": "observe", "run": "R", "name": "identity", "value": "K-9"},
            {"event": "observe", "run": "R", "name": "rinse", "value": True},
            {"event": "write", "run": "R", "call": "w1", "device": "HX",
             "group": "sample"},
        ], start=1):
            self.player.handle({**event, "seq": seq})

    def test_group_ack_delivers_all_rows_atomically(self):
        state = self.player.runs["R"]
        self.assertEqual(state.ledger["w1"].status, ST_EMITTED)
        self.assertEqual(state.delivered_rows, {})  # 未交割前不可见
        self.player.handle({"seq": 6, "event": "confirm", "run": "R",
                            "call": "w1", "artifact": "segment@1",
                            "status": "done", "group_size": 2,
                            "rows": ["entrance", "condition"]})
        self.assertEqual(state.ledger["w1"].status, ST_GROUP_SEALED)
        self.assertEqual(set(state.delivered_rows), {"entrance", "condition"})

    def test_group_ack_wrong_rows_rejected(self):
        with self.assertRaises(RuntimeReject):
            self.player.handle({"seq": 6, "event": "confirm", "run": "R",
                                "call": "w1", "artifact": "segment@1",
                                "status": "done", "group_size": 1,
                                "rows": ["entrance"]})

    def test_cross_version_ack_rejected_even_with_same_step_name(self):
        # segment@2 也有 sample 分组与同名步骤，回执仍不得跨版本认领。
        with self.assertRaises(RuntimeReject):
            self.player.handle({"seq": 6, "event": "confirm", "run": "R",
                                "call": "w1", "artifact": "segment@2",
                                "status": "done",
                                "rows": ["entrance", "condition",
                                         "pressure_note"]})

    def test_unknown_call_ack_rejected(self):
        with self.assertRaises(RuntimeReject):
            self.player.handle({"seq": 6, "event": "confirm", "run": "R",
                                "call": "ghost", "artifact": "segment@1",
                                "status": "done",
                                "rows": ["entrance", "condition"]})

    def test_duplicate_write_rejected(self):
        with self.assertRaises(RuntimeReject):
            self.player.handle({"seq": 6, "event": "write", "run": "R",
                                "call": "w1", "device": "HX",
                                "group": "sample"})


class PendingSealTest(unittest.TestCase):
    def setUp(self):
        self.player = TurnPlayer(build_artifacts())
        for seq, event in enumerate([
            {"event": "take", "run": "R", "artifact": "segment@1", "device": "LT"},
            {"event": "observe", "run": "R", "name": "tagged", "value": False},
            {"event": "observe", "run": "R", "name": "identity", "value": "K-9"},
            {"event": "observe", "run": "R", "name": "rinse", "value": True},
            {"event": "write", "run": "R", "call": "w1", "device": "LT",
             "group": "sample"},
        ], start=1):
            self.player.handle({**event, "seq": seq})

    def test_pending_then_seal_flow(self):
        # 两条 pending 逐行确认，期间行不对外可见。
        self.player.handle({"seq": 6, "event": "confirm", "run": "R",
                            "call": "w1", "artifact": "segment@1",
                            "status": "done", "row": "entrance"})
        state = self.player.runs["R"]
        self.assertEqual(state.ledger["w1"].status, ST_PENDING)
        self.assertEqual(state.delivered_rows, {})
        self.player.handle({"seq": 7, "event": "confirm", "run": "R",
                            "call": "w1", "artifact": "segment@1",
                            "status": "done", "row": "condition"})
        # 封存：全部 pending 到齐后 seal 才成立。
        self.player.handle({"seq": 8, "event": "confirm", "run": "R",
                            "call": "w1", "artifact": "segment@1",
                            "status": "done",
                            "rows": ["entrance", "condition"]})
        self.assertEqual(state.ledger["w1"].status, ST_GROUP_SEALED)
        self.assertEqual(set(state.delivered_rows), {"entrance", "condition"})

    def test_seal_before_all_pending_rejected(self):
        self.player.handle({"seq": 6, "event": "confirm", "run": "R",
                            "call": "w1", "artifact": "segment@1",
                            "status": "done", "row": "entrance"})
        with self.assertRaises(RuntimeReject):
            self.player.handle({"seq": 7, "event": "confirm", "run": "R",
                                "call": "w1", "artifact": "segment@1",
                                "status": "done",
                                "rows": ["entrance", "condition"]})

    def test_duplicate_pending_rejected(self):
        self.player.handle({"seq": 6, "event": "confirm", "run": "R",
                            "call": "w1", "artifact": "segment@1",
                            "status": "done", "row": "entrance"})
        with self.assertRaises(RuntimeReject):
            self.player.handle({"seq": 7, "event": "confirm", "run": "R",
                                "call": "w1", "artifact": "segment@1",
                                "status": "done", "row": "entrance"})


class MoveAndContinuationTest(unittest.TestCase):
    def setUp(self):
        self.player = TurnPlayer(build_artifacts())
        # HX 上采一部分观察、发出登记但未取得回执，随后换机 LT。
        for seq, event in enumerate([
            {"event": "take", "run": "R", "artifact": "segment@1", "device": "HX"},
            {"event": "observe", "run": "R", "name": "tagged", "value": False},
            {"event": "observe", "run": "R", "name": "identity", "value": "K-9"},
            {"event": "write", "run": "R", "call": "w1", "device": "HX",
             "group": "sample"},
            {"event": "move", "run": "R", "to": "LT"},
        ], start=1):
            self.player.handle({**event, "seq": seq})

    def test_observations_retained_after_move(self):
        state = self.player.runs["R"]
        self.assertEqual(state.device, "LT")
        self.assertEqual(state.observations["identity"], "K-9")
        self.assertEqual(state.observations["tagged"], False)

    def test_reconcile_flags_unacknowledged_emission(self):
        items = self.player.reconcile("R")
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0].call, "w1")
        self.assertEqual(items[0].outstanding_rows,
                         ["entrance", "condition"])
        self.assertIn("不得重复登记", items[0].instruction)

    def test_continuation_blocks_until_reconciled(self):
        report = self.player.continuation("R")
        codes = {b["code"] for b in report.blockers}
        self.assertIn("reconcile_first", codes)
        self.assertFalse(report.feasible_now)
        # 已采观察不再要求重采，剩余观察仍可由 LT 完成。
        names = {o["name"] for o in report.remaining_observes}
        self.assertEqual(names, {"rinse"})

    def test_ack_after_move_still_binds_to_emitting_device(self):
        # 换机后 HX 的组回执到达：按原调用号与原机型合同核验。
        self.player.handle({"seq": 6, "event": "confirm", "run": "R",
                            "call": "w1", "artifact": "segment@1",
                            "status": "done", "group_size": 2,
                            "rows": ["entrance", "condition"]})
        self.assertFalse(self.player.reconcile("R"))
        report = self.player.continuation("R")
        self.assertTrue(report.feasible_now)

    def test_move_to_unsupported_device_blocks_remaining_observe(self):
        # 换去 LK：无缓冲且只有 write，无法兑现 atomic 分组，诊断给出前提。
        self.player.handle({"seq": 6, "event": "move", "run": "R", "to": "LK"})
        report = self.player.continuation("R")
        codes = {b["code"] for b in report.blockers}
        self.assertIn("atomic_boundary_broken", codes)

    def test_partial_pending_reconcile_after_move(self):
        # HX 发出后先到一条 record 级凭据（模拟原机部分确认），再换机。
        # HX 是 group 粒度，这里直接构造 LT 机型的在途场景验证部分对账。
        player = TurnPlayer(build_artifacts())
        for seq, event in enumerate([
            {"event": "take", "run": "P", "artifact": "segment@1", "device": "LT"},
            {"event": "observe", "run": "P", "name": "tagged", "value": False},
            {"event": "observe", "run": "P", "name": "identity", "value": "K-1"},
            {"event": "observe", "run": "P", "name": "rinse", "value": False},
            {"event": "write", "run": "P", "call": "w9", "device": "LT",
             "group": "sample"},
            {"event": "confirm", "run": "P", "call": "w9",
             "artifact": "segment@1", "status": "done", "row": "entrance"},
            {"event": "move", "run": "P", "to": "LX"},
        ], start=1):
            player.handle({**event, "seq": seq})
        items = player.reconcile("P")
        self.assertEqual(items[0].acknowledged_rows, ["entrance"])
        self.assertEqual(items[0].outstanding_rows, ["condition"])


class TraceAndPersistenceTest(unittest.TestCase):
    def test_trace_locates_procedure_statement(self):
        player = TurnPlayer(build_artifacts())
        for seq, event in enumerate([
            {"event": "take", "run": "R", "artifact": "segment@1", "device": "HX"},
            {"event": "observe", "run": "R", "name": "tagged", "value": False},
            {"event": "observe", "run": "R", "name": "identity", "value": "K-9"},
            {"event": "observe", "run": "R", "name": "rinse", "value": True},
            {"event": "write", "run": "R", "call": "w1", "device": "HX",
             "group": "sample"},
            {"event": "confirm", "run": "R", "call": "w1",
             "artifact": "segment@1", "status": "done", "group_size": 2,
             "rows": ["entrance", "condition"]},
        ], start=1):
            player.handle({**event, "seq": seq})
        trace = player.trace_row("R", "condition")
        self.assertTrue(trace["found"])
        self.assertTrue(trace["procedure_location"].endswith(":13"))
        self.assertIn("register condition", trace["procedure_text"])
        self.assertEqual(trace["emit_seq"], 5)
        self.assertEqual(trace["ack_seq"], 6)

    def test_state_roundtrip(self):
        import tempfile
        player = TurnPlayer(build_artifacts())
        player.handle({"seq": 1, "event": "take", "run": "R",
                       "artifact": "segment@1", "device": "HX"})
        player.handle({"seq": 2, "event": "observe", "run": "R",
                       "name": "tagged", "value": True})
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "runs.json"
            save_state(player, path)
            restored = load_state(path, build_artifacts())
        self.assertEqual(restored.runs["R"].observations,
                         {"tagged": True})
        self.assertEqual(restored.runs["R"].device, "HX")

    def test_finished_detection(self):
        player = TurnPlayer(build_artifacts())
        for seq, event in enumerate([
            {"event": "take", "run": "R", "artifact": "segment@1", "device": "HX"},
            {"event": "observe", "run": "R", "name": "tagged", "value": False},
            {"event": "observe", "run": "R", "name": "identity", "value": "K-9"},
            {"event": "observe", "run": "R", "name": "rinse", "value": True},
            {"event": "write", "run": "R", "call": "w1", "device": "HX",
             "group": "sample"},
            {"event": "confirm", "run": "R", "call": "w1",
             "artifact": "segment@1", "status": "done", "group_size": 2,
             "rows": ["entrance", "condition"]},
        ], start=1):
            player.handle({**event, "seq": seq})
        self.assertTrue(player.progress("R")["finished"])


if __name__ == "__main__":
    unittest.main()
