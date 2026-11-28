"""编译器：机型裁决、替代降级与原子交割边界测试。"""
import json
import unittest
from pathlib import Path

from duct.compiler import (VERDICT_FULL, VERDICT_PARTIAL, VERDICT_NONE,
                           compile_program)
from duct.contracts import load_contracts
from duct.ir import build_ir
from duct.parser import parse_text
from duct.pipeline import compile_source
from duct.static import check

ROOT = Path(__file__).resolve().parents[1]
DEVICES, EFFECTS = load_contracts(ROOT / "devices.json", ROOT / "effects.json")
EFFECT_TYPES = {k: v for k, v in EFFECTS.items() if k != "proofs"}


def compile_text(text: str, file: str = "<t>"):
    program = parse_text(text, file)
    check(program, EFFECT_TYPES)
    return compile_program(build_ir(program), DEVICES, EFFECTS, file, text)


SEG1 = (ROOT / "procedure/segment-1.duct").read_text(encoding="utf-8")
SEG2 = (ROOT / "procedure/segment-2.duct").read_text(encoding="utf-8")


class FeasibilityTest(unittest.TestCase):
    def test_segment1_verdicts(self):
        artifact = compile_text(SEG1)
        reports = artifact.models
        self.assertEqual(reports["HX"].verdict, VERDICT_FULL)
        self.assertEqual(reports["LX"].verdict, VERDICT_FULL)
        self.assertEqual(reports["LT"].verdict, VERDICT_PARTIAL)
        self.assertEqual(reports["LK"].verdict, VERDICT_NONE)

    def test_lt_blocked_only_on_tagged_branch(self):
        report = compile_text(SEG1).models["LT"]
        # 受阻支路必须携带 tagged=true 前提，而非整机否决。
        self.assertTrue(all(
            any("tagged=true" in cond for cond in path)
            for path in report.blocked_paths))
        self.assertTrue(any(
            "tagged=false" in path for path in report.supported_paths))
        codes = {b.code for b in report.blockers}
        self.assertIn("missing_observe_operator", codes)

    def test_hx_uses_native_batch_group_ack(self):
        report = compile_text(SEG1).models["HX"]
        plan = report.plans[0]
        self.assertEqual(plan.delivery, "batch")
        self.assertEqual(plan.ack_granularity, "group")
        self.assertFalse(plan.substituted)
        self.assertEqual(plan.proof_kind, "group")

    def test_lt_substitutes_pending_seal_with_record_ack(self):
        report = compile_text(SEG1).models["LT"]
        plan = next(p for p in report.plans if p.group_name == "sample")
        self.assertEqual(plan.delivery, "pending_seal")
        self.assertTrue(plan.substituted)
        self.assertEqual(plan.ack_granularity, "record")
        self.assertEqual(plan.proof_kind, "seal")

    def test_lk_cannot_split_atomic_group(self):
        report = compile_text(SEG1).models["LK"]
        blocker = next(b for b in report.blockers
                       if b.code == "atomic_boundary_broken")
        self.assertIn("atomic", blocker.reason)
        self.assertEqual(blocker.model, "LK")
        # 诊断必须带源位置与继续条件。
        self.assertTrue(blocker.location.endswith(":11"))
        self.assertIn("buffer", blocker.how_to_continue)

    def test_segment2_lx_blocked_by_buffer_only(self):
        report = compile_text(SEG2).models["LX"]
        self.assertEqual(report.verdict, VERDICT_NONE)
        self.assertEqual({b.code for b in report.blockers}, {"buffer_too_small"})

    def test_high_config_branch_allowed_for_low_device(self):
        # 高配专属支路（read_tag）走不到时，低配机仍可执行其余路径。
        report = compile_text(SEG1).models["LT"]
        self.assertTrue(report.supported_paths)

    def test_blocker_carries_source_and_model(self):
        blocker = compile_text(SEG2).models["LT"].blockers[0]
        self.assertTrue(blocker.location.startswith("<t>"))
        self.assertEqual(blocker.model, "LT")
        self.assertTrue(blocker.path)
        self.assertTrue(blocker.how_to_continue)

    def test_independent_group_may_use_write_when_buffer_zero(self):
        text = ('procedure d@1\nobserve x: text source type_id\n'
                'group g independent\n register entrance(x)\n wait entrance\nend\n')
        report = compile_text(text).models["LK"]
        # 单登记 independent 分组不需要跨记录缓冲，write 可逐条交割。
        self.assertEqual(report.verdict, VERDICT_FULL)
        self.assertEqual(report.plans[0].delivery, "write")

    def test_multiple_groups_mixed_atomic_and_independent(self):
        text = (
            'procedure multi@3\n'
            'observe tagged: bool source entry_label\n'
            'if tagged\n'
            '  observe identity: text source read_tag\n'
            'else\n'
            '  observe identity: text source type_id\n'
            'end\n'
            'observe rinse: bool source visual_boolean\n'
            'group first atomic\n'
            ' register entrance(identity)\n'
            ' register condition(identity, rinse)\n'
            ' wait entrance\n wait condition\nend\n'
            'group second independent\n'
            ' register entrance(identity)\n wait entrance\nend\n')
        artifact = compile_text(text)
        # HX 两个分组都走原生 batch。
        hx = artifact.models["HX"]
        self.assertEqual(hx.verdict, VERDICT_FULL)
        self.assertTrue(all(p.delivery == "batch" for p in hx.plans))
        # LK：独立分组能出 write 计划，原子分组仍被交割边界否决。
        lk = artifact.models["LK"]
        self.assertIn("write", [p.delivery for p in lk.plans])
        self.assertIn("atomic_boundary_broken",
                      {b.code for b in lk.blockers})
        self.assertIn("missing_observe_operator",
                      {b.code for b in lk.blockers})
        # LT 仅 read_tag 支路受阻，分组在另一支路可降级。
        self.assertEqual(artifact.models["LT"].verdict, VERDICT_PARTIAL)


class ArtifactTest(unittest.TestCase):
    def test_artifact_is_self_contained(self):
        artifact = compile_source(SEG1, "segment-1.duct", DEVICES, EFFECTS)
        data = artifact.to_dict()
        self.assertEqual(data["source_text"], SEG1)
        self.assertIn("HX", data["devices"])
        # 部署物可序列化。
        encoded = json.dumps(data, ensure_ascii=False)
        self.assertIn("segment@1", encoded)

    def test_source_map_covers_every_statement(self):
        artifact = compile_text(SEG2)
        for sid, src in artifact.ir.source_map.items():
            self.assertTrue(src.file)
            self.assertGreater(src.line, 0)


if __name__ == "__main__":
    unittest.main()
