"""End-to-end check that no imatrix-dependent type reaches blk.40 / uncovered tensors.

Qwen4-35B-A3B ships a nextn/MTP block (``blk.40.*``) that the published
importance matrix does not cover. The rule engine must emit a type llama-quantize
can apply without statistics, and must leave covered tensors on their low-bit
preset.
"""
import importlib.util
import os
from pathlib import Path
import shlex
import tempfile
import unittest

import numpy as np

SCRIPTS = Path(__file__).resolve().parents[1] / "model-converter"
RULES = SCRIPTS / "quant_rules.json"


def load_builder():
    spec = importlib.util.spec_from_file_location("tensor_list_builder_blk40", SCRIPTS / "tensor_list_builder.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def tensor_args_dict(args_string):
    """Parse '--tensor-type PATTERN=TYPE ...' into {pattern: type}."""
    tokens = shlex.split(args_string)
    result = {}
    for index, token in enumerate(tokens):
        if token == "--tensor-type" and index + 1 < len(tokens):
            pattern, _, quant = tokens[index + 1].rpartition("=")
            result[pattern] = quant
    return result


class Blk40QuantArgsTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import gguf

        cls.gguf = gguf
        cls.builder = load_builder()
        cls.tmp = tempfile.TemporaryDirectory()
        root = cls.tmp.name

        # --- source GGUF -------------------------------------------------
        cls.model_path = os.path.join(root, "model.gguf")
        writer = gguf.GGUFWriter(cls.model_path, "qwen4moe", use_temp_file=False)
        rng = np.random.default_rng(1)

        def add(name, shape):
            data = rng.standard_normal(shape).astype(np.float32)
            writer.add_tensor(name + ".weight", (data.view(np.uint32) >> 16).astype(np.uint16),
                              raw_dtype=gguf.GGMLQuantizationType.BF16)

        add("blk.0.attn_k", (256, 64))
        add("blk.0.ffn_up_exps", (256, 64))
        add("blk.39.attn_k", (256, 64))
        add("blk.40.attn_k", (256, 64))
        add("blk.40.ffn_up_exps", (256, 64))
        add("blk.40.attn_q", (256, 64))
        add("per_layer_token_embd", (256, 64))
        writer.write_header_to_file()
        writer.write_kv_data_to_file()
        writer.write_tensors_to_file()
        writer.close()

        # --- importance matrix covering blk.0 only ----------------------
        cls.imatrix_path = os.path.join(root, "imatrix.gguf")
        imatrix = gguf.GGUFWriter(cls.imatrix_path, "llama", use_temp_file=False)
        for name in ("blk.0.attn_k", "blk.0.ffn_up_exps"):
            # gguf-py stores dims reversed relative to the numpy array, so this
            # synthetic GGUF reports ne0=64 for the (256, 64) input above.
            imatrix.add_tensor(name + ".weight.in_sum", np.zeros(64, dtype=np.float32))
            imatrix.add_tensor(name + ".weight.counts", np.zeros(1, dtype=np.float32))
        imatrix.write_header_to_file()
        imatrix.write_kv_data_to_file()
        imatrix.write_tensors_to_file()
        imatrix.close()

        cls.args = cls.builder.process_quantization(
            gguf_file=cls.model_path,
            quant_rules_file=str(RULES),
            target_type="IQ2_XS",
            is_moe=True,
            quant_mode="normal",
            imatrix_file=cls.imatrix_path,
        )
        cls.types = tensor_args_dict(cls.args)

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def type_for(self, tensor):
        import re

        pattern = "^" + re.escape(tensor) + r"(?:\.weight)?$"
        return self.types.get(pattern)

    def test_blk40_is_forced_to_q4_k(self):
        for tensor in ("blk.40.attn_k", "blk.40.ffn_up_exps", "blk.40.attn_q"):
            self.assertEqual(self.type_for(tensor), "Q4_K", msg=tensor)

    def test_uncovered_tensors_never_use_an_imatrix_type(self):
        forbidden = {"IQ1_S", "IQ1_M", "IQ2_XXS", "IQ2_XS", "IQ2_S", "IQ3_XXS"}
        for pattern, quant in self.types.items():
            if quant in forbidden:
                self.assertNotIn(r"^blk\.40", pattern, msg=f"{pattern}={quant}")

    def test_covered_tensor_keeps_its_bumped_preset(self):
        # IQ2_XS gets a two-level expert bump for attention; blk.0 is covered.
        self.assertEqual(self.type_for("blk.0.attn_k"), "IQ3_XXS")

    def test_guard_downgrades_uncovered_non_blk40_tensor(self):
        # blk.39 is not in the synthetic matrix either; the generic guard (not
        # the blk.40 rule) has to catch it.
        self.assertEqual(self.type_for("blk.39.attn_k"), "Q8_0")


if __name__ == "__main__":
    unittest.main()
