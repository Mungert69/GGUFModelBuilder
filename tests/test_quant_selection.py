"""Tests for explicit quant selection in make_files.py.

Explicit --quants names must bypass the model-size heuristic so a user can
force low-bit presets that the heuristic would otherwise skip.
"""
import ast
from pathlib import Path
import unittest

SCRIPTS = Path(__file__).resolve().parents[1] / "model-converter"

CONFIGS = [
    ("iq1_m", "IQ1_M", "Q5_K", "Q5_K", True, False),
    ("iq2_xs", "IQ2_XS", "Q5_K", "Q5_K", True, False),
    ("iq2_xxs", "IQ2_XXS", "Q5_K", "Q5_K", True, False),
    ("iq2_m", "IQ2_M", "Q5_K", "Q5_K", True, False),
    ("iq3_xxs", "IQ3_XXS", "Q5_K", "Q5_K", True, False),
]


def load_function(filename, name):
    tree = ast.parse((SCRIPTS / filename).read_text())
    function = next(
        n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == name
    )
    namespace = {}
    exec(compile(ast.Module(body=[function], type_ignores=[]), filename, "exec"), namespace)
    return namespace[name]


class QuantSelectionTests(unittest.TestCase):
    def setUp(self):
        self.select = load_function("make_files.py", "select_quant_configs")

    def test_no_selection_returns_all_configs(self):
        self.assertEqual(self.select(CONFIGS, None), CONFIGS)
        self.assertEqual(self.select(CONFIGS, []), CONFIGS)

    def test_selection_preserves_config_order(self):
        selected = self.select(CONFIGS, ["iq2_xxs", "iq2_xs"])
        self.assertEqual([cfg[0] for cfg in selected], ["iq2_xs", "iq2_xxs"])

    def test_selection_is_case_and_space_insensitive(self):
        selected = self.select(CONFIGS, [" IQ2_XS ", "IQ2_M"])
        self.assertEqual([cfg[0] for cfg in selected], ["iq2_xs", "iq2_m"])

    def test_low_bit_preset_can_be_forced(self):
        # IQ2_XXS is normally skipped as "too aggressive"; explicit naming wins.
        selected = self.select(CONFIGS, ["iq2_xxs"])
        self.assertEqual([cfg[0] for cfg in selected], ["iq2_xxs"])

    def test_unknown_quant_is_rejected_with_available_list(self):
        with self.assertRaises(ValueError) as ctx:
            self.select(CONFIGS, ["iq2_xs", "nope"])
        message = str(ctx.exception)
        self.assertIn("nope", message)
        self.assertIn("iq2_xs", message)

    def test_duplicate_names_yield_single_config(self):
        selected = self.select(CONFIGS, ["iq2_xs", "IQ2_XS"])
        self.assertEqual([cfg[0] for cfg in selected], ["iq2_xs"])

    def test_empty_names_are_ignored(self):
        selected = self.select(CONFIGS, ["", "  ", "iq2_m"])
        self.assertEqual([cfg[0] for cfg in selected], ["iq2_m"])

    def test_only_empty_names_is_rejected(self):
        with self.assertRaises(ValueError):
            self.select(CONFIGS, ["", "  "])


class VisibilityTests(unittest.TestCase):
    """Publishing is opt-in; the default must never make files public."""

    def setUp(self):
        self.resolve = load_function("make_files.py", "resolve_visibility")

    def test_default_is_private(self):
        self.assertEqual(self.resolve(False, False), "private")

    def test_private_flag_stays_private(self):
        self.assertEqual(self.resolve(True, False), "private")

    def test_publish_is_explicit(self):
        self.assertEqual(self.resolve(False, True), "public")

    def test_contradictory_flags_are_rejected(self):
        with self.assertRaises(ValueError):
            self.resolve(True, True)


class MixedSelectionTests(unittest.TestCase):
    """Mixed runs default to low-bit presets, but explicit names win."""

    def setUp(self):
        tree = ast.parse((SCRIPTS / "make_files.py").read_text())
        functions = [
            node for node in tree.body
            if isinstance(node, ast.FunctionDef)
            and node.name in {"select_quant_configs", "select_mixed_configs"}
        ]
        namespace = {
            "is_low_bit_preset": lambda t: t.startswith(
                ("IQ1_", "IQ2_", "IQ3_", "Q1_", "Q2_", "Q3_", "TQ1_", "TQ2_")
            )
        }
        exec(compile(ast.Module(body=functions, type_ignores=[]), "make_files.py", "exec"), namespace)
        self.select = namespace["select_mixed_configs"]

    def test_default_stays_low_bit(self):
        selected = self.select(CONFIGS + [("q4_0", "Q4_0", None, None, True, False)], None)
        names = [cfg[0] for cfg in selected]
        self.assertNotIn("q4_0", names)
        self.assertIn("iq2_xs", names)

    def test_explicit_q4_0_is_allowed(self):
        selected = self.select(CONFIGS + [("q4_0", "Q4_0", None, None, True, False)], ["q4_0"])
        self.assertEqual([cfg[0] for cfg in selected], ["q4_0"])
        self.assertTrue(selected[0][4], "mixed runs must pass the imatrix")

    def test_explicit_name_is_case_insensitive(self):
        selected = self.select(CONFIGS + [("q5_0", "Q5_0", None, None, True, False)], ["Q5_0"])
        self.assertEqual([cfg[0] for cfg in selected], ["q5_0"])

    def test_unknown_explicit_name_is_rejected(self):
        with self.assertRaises(ValueError):
            self.select(CONFIGS, ["nope"])


if __name__ == "__main__":
    unittest.main()