import os
import subprocess
import sys
import unittest


REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class TestAuthImport(unittest.TestCase):
    def _run_import(self, statement: str) -> None:
        env = os.environ.copy()
        env["PYTHONPATH"] = REPO_ROOT + (
            os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else ""
        )
        proc = subprocess.run(
            [sys.executable, "-c", statement],
            cwd=REPO_ROOT,
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(
            proc.returncode,
            0,
            msg=f"Import failed for `{statement}`:\n{proc.stderr}",
        )

    def test_import_builder_auth_before_douyin_api(self):
        self._run_import(
            "from builder.auth import DouyinAuth; "
            "from dy_apis.douyin_api import DouyinAPI; "
            "assert DouyinAuth is not None and DouyinAPI is not None"
        )

    def test_import_douyin_api_before_builder_auth(self):
        self._run_import(
            "from dy_apis.douyin_api import DouyinAPI; "
            "from builder.auth import DouyinAuth; "
            "assert DouyinAuth is not None and DouyinAPI is not None"
        )


if __name__ == "__main__":
    unittest.main()
