"""upload-files.py must never destroy files it did not upload.

The previous version removed the whole model directory and wiped the shared
Hugging Face cache unconditionally, even when every upload had failed. These
tests run the real script against stubbed Hugging Face helpers.
"""
import importlib.util
import io
import os
from pathlib import Path
import sys
import tempfile
import types
import unittest
from contextlib import redirect_stdout


def load_upload_module(base_dir, upload_impl):
    """Import upload-files.py with `make_files` and HF helpers stubbed."""
    fake_make_files = types.ModuleType("make_files")
    fake_make_files.base_dir = str(base_dir)
    fake_make_files.api_token = "test-token"
    fake_make_files.QUANT_CONFIGS = []
    fake_make_files.upload_large_file = upload_impl

    fake_hf = types.ModuleType("huggingface_hub")
    fake_hf.login = lambda token=None: None

    fake_dotenv = types.ModuleType("dotenv")
    fake_dotenv.load_dotenv = lambda *a, **k: None

    saved = {name: sys.modules.get(name) for name in ("make_files", "huggingface_hub", "dotenv")}
    sys.modules["make_files"] = fake_make_files
    sys.modules["huggingface_hub"] = fake_hf
    sys.modules["dotenv"] = fake_dotenv

    try:
        script = Path(__file__).resolve().parents[1] / "model-converter" / "upload-files.py"
        spec = importlib.util.spec_from_file_location("upload_files_under_test", script)
        module = importlib.util.module_from_spec(spec)
        # The script reads a sibling "username" file.
        module.__file__ = str(script)
        with redirect_stdout(io.StringIO()):
            spec.loader.exec_module(module)
    finally:
        for name, previous in saved.items():
            if previous is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = previous
    return module


class UploadFilesSafetyTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.model_dir = self.base / "model"
        self.model_dir.mkdir()
        for name in ("model-iq2_xs.gguf", "model-iq2_xxs.gguf", "README.md"):
            (self.model_dir / name).write_text("x")
        self.calls = []

    def tearDown(self):
        self.tmp.cleanup()

    def run_main(self, argv, failing=()):
        def upload(path, repo, folder):
            name = os.path.basename(path)
            self.calls.append(name)
            return name not in failing

        module = load_upload_module(self.base, upload)
        old_argv = sys.argv
        sys.argv = ["upload-files.py"] + argv
        try:
            with redirect_stdout(io.StringIO()):
                return module.main()
        finally:
            sys.argv = old_argv

    def test_failed_upload_is_reported_and_kept(self):
        code = self.run_main(["model"], failing={"model-iq2_xxs.gguf"})
        self.assertEqual(code, 1)
        self.assertTrue((self.model_dir / "model-iq2_xxs.gguf").exists())

    def test_model_directory_is_never_removed(self):
        self.run_main(["model"], failing=("model-iq2_xs.gguf", "model-iq2_xxs.gguf", "README.md"))
        self.assertTrue(self.model_dir.is_dir())
        self.assertEqual(len(list(self.model_dir.iterdir())), 3)

    def test_no_deletion_without_opt_in(self):
        code = self.run_main(["model"])
        self.assertEqual(code, 0)
        for name in ("model-iq2_xs.gguf", "model-iq2_xxs.gguf", "README.md"):
            self.assertTrue((self.model_dir / name).exists(), msg=name)

    def test_delete_uploaded_only_removes_successes(self):
        code = self.run_main(["model", "--delete-uploaded"], failing={"model-iq2_xxs.gguf"})
        self.assertEqual(code, 1)
        self.assertFalse((self.model_dir / "model-iq2_xs.gguf").exists())
        self.assertFalse((self.model_dir / "README.md").exists())
        self.assertTrue((self.model_dir / "model-iq2_xxs.gguf").exists())

    def test_skip_file_is_not_uploaded_or_deleted(self):
        code = self.run_main(["model", "--delete-uploaded", "--skip-file", "model-iq2_xs.gguf"])
        self.assertEqual(code, 0)
        self.assertNotIn("model-iq2_xs.gguf", self.calls)
        self.assertTrue((self.model_dir / "model-iq2_xs.gguf").exists())

    def test_missing_directory_is_an_error(self):
        code = self.run_main(["does-not-exist"])
        self.assertEqual(code, 1)


if __name__ == "__main__":
    unittest.main()
