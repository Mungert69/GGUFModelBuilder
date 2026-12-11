"""Tests for the importance-matrix coverage guard.

Low-bit IQ types need per-tensor imatrix statistics. When a downloaded matrix
does not cover a tensor (Qwen4's nextn ``blk.40`` block is a real example),
llama-quantize aborts after hours of work. The guard must pick a type that does
not need the matrix instead.
"""
import ast
import os
import tempfile
from pathlib import Path
import unittest

import numpy as np

SCRIPTS = Path(__file__).resolve().parents[1] / "model-converter"


def load_guard(namespace=None):
    tree = ast.parse((SCRIPTS / "tensor_list_builder.py").read_text())
    wanted = {
        "force_safe_types_without_imatrix",
        "imatrix_tensor_names",
        "imatrix_entry_sizes",
        "preserve_incompatible_imatrix_tensors",
    }
    nodes = [
        n for n in tree.body
        if (isinstance(n, ast.FunctionDef) and n.name in wanted)
        or (isinstance(n, ast.Assign)
            and any(isinstance(t, ast.Name) and t.id == "IMATRIX_REQUIRED_QUANTS" for t in n.targets))
    ]
    scope = {"frozenset": frozenset, "np": np}
    if namespace:
        scope.update(namespace)
    exec(compile(ast.Module(body=nodes, type_ignores=[]), "tensor_list_builder.py", "exec"), scope)
    return scope


class ImatrixGuardTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.scope = load_guard()

    def force(self, suggestions, names):
        return self.scope["force_safe_types_without_imatrix"](suggestions, names)

    def test_covered_tensor_keeps_requested_type(self):
        result, adjusted = self.force([("blk.0.attn_k", "IQ2_XS", "rule")], {"blk.0.attn_k"})
        self.assertEqual(result, [("blk.0.attn_k", "IQ2_XS", "rule")])
        self.assertEqual(adjusted, [])

    def test_missing_tensor_falls_back_to_safe_type(self):
        result, adjusted = self.force([("blk.40.attn_k", "IQ2_XS", "rule")], set())
        self.assertEqual(result[0][0], "blk.40.attn_k")
        self.assertEqual(result[0][1], "Q8_0")
        self.assertEqual(adjusted, ["blk.40.attn_k"])

    def test_types_without_imatrix_requirement_are_untouched(self):
        suggestions = [
            ("a", "Q8_0", "r"),
            ("b", "Q5_K", "r"),
            ("c", "IQ4_XS", "r"),
            ("d", "BF16", "r"),
            ("e", "IQ3_S", "r"),  # IQ3_S does not require imatrix data
        ]
        result, adjusted = self.force(suggestions, set())
        self.assertEqual(result, suggestions)
        self.assertEqual(adjusted, [])

    def test_every_imatrix_dependent_type_is_guarded(self):
        required = self.scope["IMATRIX_REQUIRED_QUANTS"]
        self.assertTrue({"IQ1_S", "IQ1_M", "IQ2_XXS", "IQ2_XS", "IQ2_S", "IQ3_XXS"} <= required)
        for quant in required:
            result, adjusted = self.force([("t", quant, "r")], set())
            self.assertEqual(result[0][1], "Q8_0", msg=quant)
            self.assertEqual(adjusted, ["t"], msg=quant)

    def test_imatrix_names_are_normalised(self):
        import gguf

        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "imatrix.gguf")
            writer = gguf.GGUFWriter(path, "llama", use_temp_file=False)
            data = np.zeros(8, dtype=np.float32)
            writer.add_tensor("blk.0.attn_k.weight.in_sum", data)
            writer.add_tensor("blk.0.attn_k.weight.counts", np.zeros(1, dtype=np.float32))
            writer.add_tensor("blk.0.ffn_up_exps.weight.stats", data)
            writer.write_header_to_file()
            writer.write_kv_data_to_file()
            writer.write_tensors_to_file()
            writer.close()

            names = self.scope["imatrix_tensor_names"](path)
            sizes = self.scope["imatrix_entry_sizes"](path)
        self.assertEqual(names, {"blk.0.attn_k"})
        self.assertEqual(sizes, {"blk.0.attn_k.weight": 8})

    def test_incompatible_imatrix_shape_preserves_source_type(self):
        preserve = self.scope["preserve_incompatible_imatrix_tensors"]
        suggestions = [
            ("blk.1.ple_conv1d", "F16", "rule"),
            ("blk.0.attn_k", "IQ2_XS", "rule"),
        ]
        entry_sizes = {
            "blk.1.ple_conv1d.weight": 32768,  # generated for a different layout
            "blk.0.attn_k.weight": 2048,
        }
        sources = {"blk.1.ple_conv1d": "BF16 (30)", "blk.0.attn_k": "BF16 (30)"}
        shapes = {"blk.1.ple_conv1d": (4, 8192), "blk.0.attn_k": (2048, 512)}
        result, preserved = preserve(suggestions, entry_sizes, sources, shapes)
        self.assertEqual(result[0][1], "BF16")
        self.assertIn("imatrix size 32768 != 4", result[0][2])
        self.assertEqual(result[1][1], "IQ2_XS")
        self.assertEqual(preserved, ["blk.1.ple_conv1d"])

    def test_expert_tensor_shape_uses_ne2(self):
        preserve = self.scope["preserve_incompatible_imatrix_tensors"]
        # ne[0] * ne[2] * ne[3] == 2048 * 256 = 524288, matching the matrix.
        result, preserved = preserve(
            [("blk.0.ffn_up_exps", "IQ3_XXS", "rule")],
            {"blk.0.ffn_up_exps.weight": 524288},
            {"blk.0.ffn_up_exps": "BF16 (30)"},
            {"blk.0.ffn_up_exps": (2048, 512, 256)},
        )
        self.assertEqual(result[0][1], "IQ3_XXS")
        self.assertEqual(preserved, [])


if __name__ == "__main__":
    unittest.main()
