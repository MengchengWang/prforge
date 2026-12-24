import json
import subprocess
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from prforge import quality as q
from prforge.config import Config
from prforge.pipeline import Retry, Run

BASE_CALC = "def add(a, b):\n    return a + b\n"
# Three added executable lines of which one (the raise) no test reaches: 67% < 90%.
UNTESTED_BRANCH = '''

def subtract(a, b):
    if not isinstance(a, (int, float)) or not isinstance(b, (int, float)):
        raise ValueError("numbers only")
    return a - b
'''
HAPPY_TEST = '''

class SubtractTests(unittest.TestCase):
    def test_subtracts(self):
        self.assertEqual(subtract(5, 3), 2)
'''
GUARD_TEST = '''
    def test_rejects_non_numbers(self):
        with self.assertRaises(ValueError):
            subtract("5", 3)
'''


def git(repo: Path, *args):
    return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *args], cwd=repo, check=True,
                          capture_output=True, text=True).stdout


def available() -> bool:
    """Is coverage.py usable without downloading anything (system install or prforge's own copy)?"""
    return q.ensure_coverage(Config.load(None).tools_dir(), download=False)["ok"]


@unittest.skipUnless(available(), "coverage.py is not installed; prforge downloads it on first real use")
class CoverageGateTests(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        root = Path(self.tmp.name)
        repo = root / "repo"
        repo.mkdir()
        git(repo, "init", "-q", "-b", "main")
        (repo / "src").mkdir()
        (repo / "tests").mkdir()
        (repo / "src" / "calc.py").write_text(BASE_CALC, encoding="utf-8")
        (repo / "tests" / "test_calc.py").write_text(
            "import unittest\nfrom src.calc import add\n\nclass AddTests(unittest.TestCase):\n"
            "    def test_adds(self):\n        self.assertEqual(add(1, 2), 3)\n", encoding="utf-8")
        git(repo, "add", "-A")
        git(repo, "commit", "-qm", "init")
        # The gate measures lines added since the branch left the base, so the base must exist on a remote.
        git(repo, "clone", "-q", "--bare", ".", str(root / "origin.git"))
        git(repo, "remote", "add", "origin", str(root / "origin.git"))
        git(repo, "push", "-q", "origin", "main")
        self.repo = repo
        run_dir = root / "run"
        run_dir.mkdir()
        (run_dir / "state.json").write_text(json.dumps({"repo_spec": str(root / "repo.git"), "base": "main"}), encoding="utf-8")
        self.run = Run(Config.load(Path("/nonexistent/prforge.toml")), run_dir)
        self.run.repo = repo  # work directly on the prepared clone
        self.run.check_command = "python3 -m unittest discover -s tests"

    def tearDown(self):
        self.tmp.cleanup()

    def commit(self, calc: str, test_addition: str, message: str) -> None:
        (self.repo / "src" / "calc.py").write_text(BASE_CALC + calc, encoding="utf-8")
        (self.repo / "tests" / "test_calc.py").write_text(
            (self.repo / "tests" / "test_calc.py").read_text(encoding="utf-8").replace(
                "from src.calc import add", "from src.calc import add, subtract") + test_addition, encoding="utf-8")
        git(self.repo, "commit", "-qam", message)

    def test_an_untested_branch_is_sent_back_with_the_uncovered_lines(self):
        self.commit(UNTESTED_BRANCH, HAPPY_TEST, "subtract without guard test")
        with self.assertRaises(Retry) as caught:
            self.run.run_coverage()
        self.assertEqual(caught.exception.stage, "implement")
        reason = caught.exception.reason
        self.assertIn("低于要求的 90%", reason)
        self.assertIn("src/calc.py", reason)
        self.assertNotIn("coverage_passed_tree", self.run.state)
        self.assertTrue((self.run.reports / "coverage.md").exists())

    def test_passes_once_the_branch_is_tested(self):
        self.commit(UNTESTED_BRANCH, HAPPY_TEST + GUARD_TEST, "subtract fully tested")
        self.run.run_coverage()
        self.assertEqual(self.run.state["coverage"]["percent"], 100.0)
        self.assertIn("coverage_passed_tree", self.run.state)
        digest = self.run.state["coverage"]["tool_sha256"]
        self.assertTrue(digest == "system" or len(digest) == 64, digest)

    def test_threshold_is_configuration_not_code(self):
        self.commit(UNTESTED_BRANCH, HAPPY_TEST, "subtract without guard test")
        self.run.cfg.quality["coverage_threshold"] = 50
        self.run.run_coverage()
        self.assertLess(self.run.state["coverage"]["percent"], 90)

    def test_rerunning_does_not_measure_twice(self):
        self.commit(UNTESTED_BRANCH, HAPPY_TEST + GUARD_TEST, "subtract fully tested")
        self.run.run_coverage()
        self.run.cfg.quality["coverage_command"] = "exit 1"
        self.run.cfg.quality["coverage_mode"] = "command"
        self.run.run_coverage()  # same content: the earlier approval holds, nothing is measured again


if __name__ == "__main__":
    unittest.main()
