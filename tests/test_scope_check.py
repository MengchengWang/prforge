import json
import subprocess
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from prforge.config import Config
from prforge.pipeline import Retry, Run

REQUIREMENT = """# 需求
## 目标文件
src/calc.py
src/helpers.py 新建
"""


def git(repo: Path, *args):
    return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *args], cwd=repo, check=True,
                          capture_output=True, text=True).stdout


class ScopeCheckTests(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        root = Path(self.tmp.name)
        repo = root / "repo"
        (repo / "src").mkdir(parents=True)
        git(repo, "init", "-q", "-b", "main")
        (repo / "src" / "calc.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
        git(repo, "add", "-A")
        git(repo, "commit", "-qm", "init")
        git(repo, "clone", "-q", "--bare", ".", str(root / "origin.git"))
        git(repo, "remote", "add", "origin", str(root / "origin.git"))
        git(repo, "push", "-q", "origin", "main")
        run_dir = root / "run"
        run_dir.mkdir()
        (run_dir / "state.json").write_text(json.dumps({"repo_spec": str(root / "origin.git"), "base": "main",
                                                        "change_id": "c1"}), encoding="utf-8")
        self.run = Run(Config.load(Path("/nonexistent/prforge.toml")), run_dir)
        self.run.repo = repo
        self.run.reports.mkdir()
        (self.run.reports / "requirement.md").write_text(REQUIREMENT, encoding="utf-8")

    def tearDown(self):
        self.tmp.cleanup()

    def commit(self, files: dict[str, str], message: str) -> None:
        for name, text in files.items():
            (self.run.repo / name).parent.mkdir(parents=True, exist_ok=True)
            (self.run.repo / name).write_text(text, encoding="utf-8")
        git(self.run.repo, "add", "-A")
        git(self.run.repo, "commit", "-qm", message)

    def test_target_files_new_files_and_tests_pass(self):
        self.commit({"src/calc.py": "def add(a, b):\n    return a + b\n\n\ndef sub(a, b):\n    return a - b\n",
                     "src/helpers.py": "X = 1\n", "tests/test_calc.py": "def test_x():\n    assert 1\n",
                     "openspec/changes/c1/proposal.md": "# p"}, "in range")
        self.run.scope_check()

    def test_an_unlisted_file_is_sent_back(self):
        self.commit({"src/calc.py": "def add(a, b):\n    return a - b\n", "config/prod.yaml": "db: x\n"}, "out of range")
        with self.assertRaises(Retry) as caught:
            self.run.scope_check()
        self.assertEqual(caught.exception.stage, "implement")
        self.assertIn("config/prod.yaml", caught.exception.reason)
        self.assertIn("allowed_paths", caught.exception.reason)

    def test_a_configured_path_extends_the_range(self):
        self.run.cfg.scope["allowed_paths"] = ["config/**"]
        self.commit({"config/prod.yaml": "db: x\n"}, "configured")
        self.run.scope_check()

    def test_ci_configuration_is_refused_even_when_allowed(self):
        self.run.cfg.scope["allowed_paths"] = [".github/**"]
        self.commit({".github/workflows/ci.yml": "on: push\n"}, "touches ci")
        with self.assertRaises(Retry) as caught:
            self.run.scope_check()
        self.assertIn("受保护", caught.exception.reason)

    def test_a_secret_in_the_diff_is_refused(self):
        self.run.cfg.scope["allowed_paths"] = ["src/**"]
        self.commit({"src/settings.py": 'API_KEY = "sk-abcdefghijklmnopqrstuvwxyz0123456789"\n'}, "leaks")
        with self.assertRaises(Retry) as caught:
            self.run.scope_check()
        self.assertIn("疑似密钥", caught.exception.reason)
        self.assertIn("src/settings.py:1", caught.exception.reason)

    def test_it_runs_after_implementation(self):
        self.commit({"config/prod.yaml": "db: x\n"}, "out of range")
        with self.assertRaises(Retry):
            self.run.post_implement()


if __name__ == "__main__":
    unittest.main()
