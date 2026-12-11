"""Publishing must work on both huggingface_hub APIs.

huggingface_hub 2.x replaced ``update_repo_visibility`` with
``update_repo_settings``; the pipeline must not break when a publish is requested.
"""
import ast
from pathlib import Path
import types
import unittest

SCRIPTS = Path(__file__).resolve().parents[1] / "model-converter"


def load_helper(fake_api_cls):
    tree = ast.parse((SCRIPTS / "make_files.py").read_text())
    function = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "set_repo_visibility")
    namespace = {"HfApi": fake_api_cls}
    exec(compile(ast.Module(body=[function], type_ignores=[]), "make_files.py", "exec"), namespace)
    return namespace["set_repo_visibility"]


class RepoVisibilityTests(unittest.TestCase):
    def test_uses_update_repo_settings_when_available(self):
        calls = []

        class FakeApi:
            def update_repo_settings(self, **kwargs):
                calls.append(("settings", kwargs))

            def update_repo_visibility(self, **kwargs):  # pragma: no cover - must not run
                calls.append(("visibility", kwargs))

        helper = load_helper(FakeApi)
        helper("user/repo", private=False, api_token="tok")
        self.assertEqual(calls, [("settings", {"repo_id": "user/repo", "private": False, "token": "tok"})])

    def test_falls_back_to_update_repo_visibility(self):
        calls = []

        class FakeApi:
            def update_repo_visibility(self, **kwargs):
                calls.append(("visibility", kwargs))

        helper = load_helper(FakeApi)
        helper("user/repo", private=False, api_token="tok")
        self.assertEqual(calls, [("visibility", {"repo_id": "user/repo", "private": False, "token": "tok"})])


if __name__ == "__main__":
    unittest.main()
