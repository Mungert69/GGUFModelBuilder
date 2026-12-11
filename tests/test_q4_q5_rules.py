"""Q4_0/Q5_0 must get the same protective treatment as the K quants.

Without explicit rules these presets leave the 20.5B-parameter per-layer
embedding at Q4_0/Q5_0 and skip the SSM/hyperconnection/attention floors.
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
    spec = importlib.util.spec_from_file_location("tlb_q4q5", SCRIPTS / "tensor_list_builder.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def parse_args(args_string):
    tokens = shlex.split(args_string)
    result = {}
    for index, token in enumerate(tokens):
        if token == "--tensor-type" and index + 1 < len(tokens):
            pattern, _, quant = tokens[index + 1].rpartition("=")
            result[pattern] = quant
    return result


class Q4Q5RuleTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import gguf

        cls.builder = load_builder()
        cls.tmp = tempfile.TemporaryDirectory()
        path = os.path.join(cls.tmp.name, "model.gguf")
        writer = gguf.GGUFWriter(path, "qwen4moe", use_temp_file=False)
        rng = np.random.default_rng(3)
        names = [
            "per_layer_token_embd", "token_embd", "output",
            "blk.0.attn_q", "blk.0.attn_k", "blk.0.hc_attn_up", "blk.0.ssm_out",
            "blk.0.ffn_gate_exps", "blk.0.ffn_down_shexp", "blk.1.ple_conv1d",
            "blk.1.ple_key", "blk.40.attn_q", "blk.40.ffn_up_exps",
        ]
        for name in names:
            data = rng.standard_normal((256, 64)).astype(np.float32)
            writer.add_tensor(
                name + ".weight", (data.view(np.uint32) >> 16).astype(np.uint16),
                raw_dtype=gguf.GGMLQuantizationType.BF16,
            )
        writer.write_header_to_file()
        writer.write_kv_data_to_file()
        writer.write_tensors_to_file()
        writer.close()
        cls.model_path = path
        cls.types = {
            target: parse_args(cls.builder.process_quantization(
                gguf_file=path, quant_rules_file=str(RULES), target_type=target,
                is_moe=True, quant_mode="mixed-v2",
            ))
            for target in ("Q4_0", "Q5_0")
        }

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def type_for(self, target, tensor):
        import re

        return self.types[target].get("^" + re.escape(tensor) + r"(?:\.weight)?$")

    def test_q4_0_uses_iq4_nl_embeddings(self):
        self.assertEqual(self.type_for("Q4_0", "per_layer_token_embd"), "IQ4_NL")
        self.assertEqual(self.type_for("Q4_0", "token_embd"), "IQ4_NL")

    def test_q5_0_uses_q5_1_and_q6_k_embeddings(self):
        self.assertEqual(self.type_for("Q5_0", "per_layer_token_embd"), "Q5_1")
        self.assertEqual(self.type_for("Q5_0", "token_embd"), "Q6_K")

    def test_q4_0_protects_ssm_hyperconnection_and_attention(self):
        for tensor in ("blk.0.hc_attn_up", "blk.0.ssm_out", "blk.0.attn_q", "blk.0.attn_k"):
            self.assertEqual(self.type_for("Q4_0", tensor), "Q8_0", msg=tensor)

    def test_q5_0_protects_ssm_hyperconnection_and_attention(self):
        for tensor in ("blk.0.hc_attn_up", "blk.0.ssm_out", "blk.0.attn_q", "blk.0.attn_k"):
            self.assertEqual(self.type_for("Q5_0", tensor), "Q8_0", msg=tensor)

    def test_experts_are_left_to_the_preset(self):
        # No rule pins routed experts for Q4_0/Q5_0: llama-quantize uses the
        # preset default, which is the point of a plain Q4_0/Q5_0 build.
        self.assertIsNone(self.type_for("Q4_0", "blk.0.ffn_gate_exps"))
        self.assertIsNone(self.type_for("Q5_0", "blk.0.ffn_gate_exps"))

    def test_blk40_and_ple_conv1d_stay_protected(self):
        for target in ("Q4_0", "Q5_0"):
            self.assertEqual(self.type_for(target, "blk.40.attn_q"), "Q4_K")
            self.assertEqual(self.type_for(target, "blk.1.ple_conv1d"), "BF16")
            self.assertEqual(self.type_for(target, "blk.1.ple_key"), "BF16")


if __name__ == "__main__":
    unittest.main()
