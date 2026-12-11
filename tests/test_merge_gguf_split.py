"""Tests for the streaming GGUF shard merger.

The stock ``llama-gguf-split --merge`` buffer cannot hold Qwen4's 38 GiB
per-layer embedding on an 11 GiB host, so the pipeline uses
``merge_gguf_split.py``. These tests cover shard discovery and a byte-exact
round trip through real ``llama-gguf-split`` output.
"""
import importlib.util
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

import numpy as np

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT = REPO_ROOT / "model-converter" / "merge_gguf_split.py"


def load_module():
    spec = importlib.util.spec_from_file_location("merge_gguf_split_test_module", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def find_split_binary():
    candidates = [
        os.environ.get("GGUF_SPLIT_BIN"),
        shutil.which("llama-gguf-split"),
        os.path.expanduser("~/code/models/llama.cpp/build/bin/llama-gguf-split"),
    ]
    for candidate in candidates:
        if candidate and os.path.isfile(candidate):
            return candidate
    return None


class ShardPathTests(unittest.TestCase):
    def setUp(self):
        self.module = load_module()

    def test_parses_split_name(self):
        with tempfile.TemporaryDirectory() as tmp:
            for index in (1, 2, 3):
                (Path(tmp) / f"m-{index:05d}-of-00003.gguf").write_bytes(b"")
            paths = self.module.shard_paths(os.path.join(tmp, "m-00001-of-00003.gguf"))
        self.assertEqual([os.path.basename(p) for p in paths],
                         ["m-00001-of-00003.gguf", "m-00002-of-00003.gguf", "m-00003-of-00003.gguf"])

    def test_rejects_non_split_name(self):
        with self.assertRaises(ValueError):
            self.module.shard_paths("/tmp/model.gguf")

    def test_reports_missing_shard(self):
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "m-00001-of-00002.gguf").write_bytes(b"")
            with self.assertRaises(FileNotFoundError):
                self.module.shard_paths(os.path.join(tmp, "m-00001-of-00002.gguf"))


class MergeRoundTripTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.binary = find_split_binary()

    def setUp(self):
        if not self.binary:
            self.skipTest("llama-gguf-split not available")
        self.module = load_module()

    def _write_source(self, directory):
        import gguf
        from gguf.quants import quantize

        rng = np.random.default_rng(0)
        data = rng.standard_normal((300, 128)).astype(np.float32)
        path = os.path.join(directory, "tiny.gguf")
        writer = gguf.GGUFWriter(path, "llama", use_temp_file=False)
        writer.add_tensor("f32", data)
        writer.add_tensor("f16", data.astype(np.float16))
        bf16 = (data.view(np.uint32) >> 16).astype(np.uint16)
        writer.add_tensor("bf16", bf16, raw_dtype=gguf.GGMLQuantizationType.BF16)
        writer.add_tensor("q8", quantize(data, gguf.GGMLQuantizationType.Q8_0),
                          raw_dtype=gguf.GGMLQuantizationType.Q8_0)
        writer.write_header_to_file()
        writer.write_kv_data_to_file()
        writer.write_tensors_to_file()
        writer.close()
        return path

    def test_round_trip_is_byte_exact(self):
        import gguf

        with tempfile.TemporaryDirectory() as tmp:
            source = self._write_source(tmp)
            split = subprocess.run(
                [self.binary, "--split", "--split-max-tensors", "2", source, os.path.join(tmp, "s.gguf")],
                capture_output=True, text=True,
            )
            self.assertEqual(split.returncode, 0, msg=split.stderr)

            parts = self.module.shard_paths(os.path.join(tmp, "s.gguf-00001-of-00002.gguf"))
            merged = os.path.join(tmp, "merged.gguf")
            self.module.merge_shards(parts, merged)
            self.module.verify_merged(parts, merged)

            original = gguf.GGUFReader(source)
            rebuilt = gguf.GGUFReader(merged)
            self.assertEqual(len(original.tensors), len(rebuilt.tensors))
            for before, after in zip(original.tensors, rebuilt.tensors):
                self.assertEqual(before.name, after.name)
                self.assertEqual(before.tensor_type, after.tensor_type)
                self.assertEqual(tuple(before.data.shape), tuple(after.data.shape))
                self.assertTrue(np.array_equal(np.asarray(before.data), np.asarray(after.data)),
                                msg=before.name)
            self.assertNotIn("split.count", rebuilt.fields)

    def test_refuses_to_overwrite(self):
        with tempfile.TemporaryDirectory() as tmp:
            source = self._write_source(tmp)
            subprocess.run(
                [self.binary, "--split", "--split-max-tensors", "2", source, os.path.join(tmp, "s.gguf")],
                check=True, capture_output=True,
            )
            parts = self.module.shard_paths(os.path.join(tmp, "s.gguf-00001-of-00002.gguf"))
            output = os.path.join(tmp, "merged.gguf")
            Path(output).write_bytes(b"")
            with self.assertRaises(FileExistsError):
                self.module.merge_shards(parts, output)


if __name__ == "__main__":
    unittest.main()
