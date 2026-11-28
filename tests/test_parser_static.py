"""解析器与静态检查测试。"""
import unittest
from pathlib import Path

from duct.errors import ParseError, StaticError
from duct.parser import parse_text
from duct.static import check

ROOT = Path(__file__).resolve().parents[1]
EFFECTS = {
    "entrance": ["text"],
    "condition": ["text", "bool"],
    "pressure_note": ["text", "decimal"],
}


class ParserTest(unittest.TestCase):
    def test_parses_sample_procedure(self):
        program = parse_text(
            (ROOT / "procedure/segment-1.duct").read_text(encoding="utf-8"),
            "segment-1.duct")
        self.assertEqual(program.artifact_id, "segment@1")
        self.assertEqual(len(program.main), 4)
        self.assertIn("standing", program.checks)
        definition = program.checks["standing"]
        self.assertEqual([p.name for p in definition.params], ["id", "clean"])
        group = definition.body[0]
        self.assertEqual(group.kind, "atomic")
        self.assertEqual(len(group.items), 4)

    def test_comments_and_blank_lines_ignored(self):
        text = """
procedure demo@1
# 这是注释
observe x: bool source entry_label  # 行尾注释

if x
  observe y: text source type_id
end
"""
        program = parse_text(text)
        self.assertEqual(program.name, "demo")
        self.assertEqual(len(program.main), 2)

    def test_missing_end_rejected(self):
        with self.assertRaises(ParseError):
            parse_text("procedure d@1\nobserve x: bool source entry_label\n"
                       "if x\n  observe y: text source type_id\n")

    def test_register_outside_group_rejected(self):
        text = ("procedure d@1\nobserve x: text source type_id\n"
                "register entrance(x)\n")
        with self.assertRaises(ParseError):
            parse_text(text)

    def test_named_and_literal_arguments(self):
        text = ('procedure d@1\nobserve x: bool source entry_label\n'
                'check step(x)\ncheck step(flag: bool)\n'
                'group g independent\n register condition("K-1", flag)\n'
                ' wait condition\nend\ndone\n')
        program = parse_text(text)
        call = program.main[1]
        self.assertEqual(call.args[0].value, "x")
        reg = program.checks["step"].body[0].items[0]
        self.assertEqual(reg.args[0].value, "K-1")
        self.assertTrue(reg.args[0].is_literal)


class StaticTest(unittest.TestCase):
    def _check(self, text, effects=None):
        check(parse_text(text), effects or EFFECTS)

    def test_unknown_effect_rejected(self):
        text = ('procedure d@1\nobserve x: text source type_id\n'
                'group g independent\n register ghost(x)\n wait ghost\nend\n')
        with self.assertRaises(StaticError):
            self._check(text)

    def test_wait_without_register_rejected(self):
        text = ('procedure d@1\nobserve x: text source type_id\n'
                'group g independent\n register entrance(x)\n wait entrance\n'
                ' wait condition\nend\n')
        with self.assertRaises(StaticError):
            self._check(text)

    def test_register_without_wait_rejected(self):
        text = ('procedure d@1\nobserve x: text source type_id\n'
                'group g independent\n register entrance(x)\nend\n')
        with self.assertRaises(StaticError):
            self._check(text)

    def test_unknown_condition_rejected(self):
        text = ("procedure d@1\nif missing\n  observe x: bool source entry_label\n"
                "else\n  observe x: bool source entry_label\nend\n")
        with self.assertRaises(StaticError):
            self._check(text)

    def test_direct_recursion_rejected(self):
        text = ('procedure d@1\nobserve x: bool source entry_label\ncheck a(x)\n'
                'check a(flag: bool)\n check b(flag)\n group g independent\n'
                ' register entrance("z")\n wait entrance\nend\ndone\n'
                'check b(flag: bool)\n check a(flag)\n group h independent\n'
                ' register entrance("z")\n wait entrance\nend\ndone\n')
        with self.assertRaises(StaticError):
            self._check(text)

    def test_type_mismatch_rejected(self):
        text = ('procedure d@1\nobserve x: bool source entry_label\n'
                'group g independent\n register entrance(x)\n wait entrance\nend\n')
        with self.assertRaises(StaticError):
            self._check(text)

    def test_arg_arity_mismatch_rejected(self):
        text = ('procedure d@1\nobserve x: text source type_id\n'
                'check step(x)\ncheck step(a: text, b: bool)\n'
                'group g independent\n register entrance(a)\n wait entrance\nend\ndone\n')
        with self.assertRaises(StaticError):
            self._check(text)

    def test_valid_procedure_passes(self):
        text = (ROOT / "procedure/segment-1.duct").read_text(encoding="utf-8")
        self._check(text)

    def test_nested_group_in_branch_rejected(self):
        text = ('procedure d@1\nobserve x: bool source entry_label\n'
                'if x\n'
                ' group g independent\n  register entrance("z")\n'
                '  wait entrance\n end\n'
                'end\n')
        with self.assertRaises(ParseError):
            parse_text(text)

    def test_block_scoped_observation_visible_to_later_statement(self):
        # 支路内声明的观察可被同支路后续条件引用；分组仍只能在顶层。
        text = ('procedure d@1\n'
                'observe x: bool source entry_label\n'
                'if x\n'
                '  observe y: bool source visual_boolean\n'
                '  if y\n'
                '    observe z: text source type_id\n'
                '  else\n'
                '    observe z: text source type_id\n'
                '  end\n'
                'else\n'
                '  observe y: bool source visual_boolean\n'
                '  observe z: text source type_id\n'
                'end\n'
                'group g independent\n register entrance(z)\n  wait entrance\nend\n')
        self._check(text)


if __name__ == "__main__":
    unittest.main()
