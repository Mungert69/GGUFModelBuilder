"""The source model card must be restored when conversion was skipped.

A pre-existing BF16 GGUF (recovery or rerun) bypasses download_convert.py,
which normally copies the upstream README into the working directory.
"""
import ast
import os
from pathlib import Path
import tempfile
import types
import unittest

SCRIPTS = Path(__file__).resolve().parents[1] / "model-converter"


class _Response:
    def __init__(self, payload):
        self._payload = payload
        self.requested = None

    def read(self):
        return self._payload

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def load_helper(api_token="token", payload=b"---\nlicense: apache-2.0\n---\n# card\n"):
    tree = ast.parse((SCRIPTS / "make_files.py").read_text())
    nodes = [
        n for n in tree.body
        if (isinstance(n, ast.FunctionDef) and n.name == "ensure_source_readme")
        or (isinstance(n, ast.Assign)
            and any(isinstance(t, ast.Name) and t.id == "GENERATED_README_MARKER" for t in n.targets))
    ]

    calls = []
    response = _Response(payload)

    def urlopen(request, timeout=60):
        calls.append(request.full_url)
        return response

    fake_urllib = types.SimpleNamespace(
        request=types.SimpleNamespace(
            Request=lambda url, headers=None: types.SimpleNamespace(full_url=url, headers=headers),
            urlopen=urlopen,
        ),
    )
    namespace = {"os": os, "urllib": fake_urllib, "api_token": api_token}
    exec(compile(ast.Module(body=nodes, type_ignores=[]), "make_files.py", "exec"), namespace)
    return namespace["ensure_source_readme"], calls


class SourceReadmeTests(unittest.TestCase):
    def test_downloads_card_when_missing(self):
        helper, calls = load_helper()
        with tempfile.TemporaryDirectory() as tmp:
            path = helper(tmp, "Qwen/Qwen4-35B-A3B")
            self.assertTrue(os.path.isfile(path))
            self.assertIn(b"# card", Path(path).read_bytes())
        self.assertEqual(calls, ["https://huggingface.co/Qwen/Qwen4-35B-A3B/raw/main/README.md"])

    def test_keeps_existing_card(self):
        helper, calls = load_helper()
        with tempfile.TemporaryDirectory() as tmp:
            existing = Path(tmp) / "README.md"
            existing.write_text("local card")
            helper(tmp, "Qwen/Qwen4-35B-A3B")
            self.assertEqual(existing.read_text(), "local card")
        self.assertEqual(calls, [])

    def test_missing_model_id_is_a_noop(self):
        helper, calls = load_helper()
        with tempfile.TemporaryDirectory() as tmp:
            path = helper(tmp, "")
            self.assertFalse(os.path.exists(path))
        self.assertEqual(calls, [])

    def test_refreshes_a_previously_generated_card(self):
        helper, calls = load_helper()
        generated = "# generated\n<!--Begin Original Model Card-->\n# old upstream\n"
        with tempfile.TemporaryDirectory() as tmp:
            existing = Path(tmp) / "README.md"
            existing.write_text(generated)
            helper(tmp, "Qwen/Qwen4-35B-A3B")
            self.assertNotIn("<!--Begin Original Model Card-->", existing.read_text())
            self.assertIn("# card", existing.read_text())
        self.assertEqual(calls, ["https://huggingface.co/Qwen/Qwen4-35B-A3B/raw/main/README.md"])

    def test_fetch_failure_does_not_raise(self):
        tree = ast.parse((SCRIPTS / "make_files.py").read_text())
        nodes = [
            n for n in tree.body
            if (isinstance(n, ast.FunctionDef) and n.name == "ensure_source_readme")
            or (isinstance(n, ast.Assign)
                and any(isinstance(t, ast.Name) and t.id == "GENERATED_README_MARKER" for t in n.targets))
        ]
        def boom(*a, **k):
            raise OSError("offline")
        fake_urllib = types.SimpleNamespace(
            request=types.SimpleNamespace(Request=lambda url, headers=None: None, urlopen=boom),
        )
        namespace = {"os": os, "urllib": fake_urllib, "api_token": None}
        exec(compile(ast.Module(body=nodes, type_ignores=[]), "make_files.py", "exec"), namespace)
        with tempfile.TemporaryDirectory() as tmp:
            path = namespace["ensure_source_readme"](tmp, "Qwen/Qwen4-35B-A3B")
            self.assertFalse(os.path.exists(path))


if __name__ == "__main__":
    unittest.main()
