import json
import subprocess
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from prforge.config import Config
from prforge.pipeline import Fail, Run


def make_repo(root: Path) -> str:
    """A bare remote with one commit on main, plus a clone of it. Returns the clone's path."""
    work = root / "work"
    work.mkdir()
    def git(*args, cwd=work):
        subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *args], cwd=cwd, check=True,
                       capture_output=True, text=True)
    git("init", "-q", "-b", "main")
    (work / "base.txt").write_text("base", encoding="utf-8")
    git("add", "-A")
    git("commit", "-qm", "init")
    git("clone", "-q", "--bare", ".", str(root / "origin.git"))
    git("remote", "add", "origin", str(root / "origin.git"))
    git("push", "-q", "origin", "main")
    clone = root / "repo"
    subprocess.run(["git", "clone", "-q", "--branch", "main", str(root / "origin.git"), str(clone)], check=True)
    return str(clone)


class BaselineComparisonTests(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        root = Path(self.tmp.name)
        make_repo(root)
        run_dir = root / "run"
        run_dir.mkdir()
        (run_dir / "state.json").write_text(json.dumps({"repo_spec": str(root / "origin.git"), "base": "main"}), encoding="utf-8")
        self.run = Run(Config.load(Path("/nonexistent/prforge.toml")), run_dir)
        # The pipeline expects its clone at <run_dir>/repo; symlink the prepared clone there.
        (run_dir / "repo").symlink_to(root / "repo")

    def tearDown(self):
        self.tmp.cleanup()

    def test_failure_the_change_introduced(self):
        (self.run.repo / "feature.txt").write_text("new", encoding="utf-8")
        self.run.check_command = "test ! -f feature.txt"
        summary = self.run.baseline_check()
        self.assertIn("基线上通过", summary)
        self.assertIn("本次改动引入", summary)
        self.assertTrue((self.run.reports / "baseline-check.log").exists())

    def test_failure_the_repository_already_had(self):
        self.run.check_command = "grep missing base.txt"
        summary = self.run.baseline_check()
        self.assertIn("同样失败", summary)
        self.assertIn("不要修改无关代码", summary)

    def test_command_that_cannot_run_anywhere_is_a_configuration_error(self):
        self.run.check_command = "no-such-program-xyz --all"
        with self.assertRaises(Fail) as caught:
            self.run.baseline_check()
        self.assertIn("命令本身在这台机器上不可用", str(caught.exception))

    def test_runs_once_per_run_and_leaves_no_worktree_behind(self):
        self.run.check_command = "false"
        first = self.run.baseline_check()
        second = self.run.baseline_check()
        self.assertEqual(first, second)
        self.assertFalse((self.run.dir / "baseline").exists())
        listed = self.run.git("worktree", "list").stdout
        self.assertNotIn("baseline", listed)


if __name__ == "__main__":
    unittest.main()
