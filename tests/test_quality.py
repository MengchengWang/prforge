import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from prforge import quality as q

# What `git diff -U0` prints: hunks carry added lines only, no context lines.
DIFF = """diff --git a/src/calc.py b/src/calc.py
--- a/src/calc.py
+++ b/src/calc.py
@@ -1,0 +2,3 @@
+    if not isinstance(a, (int, float)):
+        raise ValueError("x")
+
@@ -9,0 +13,2 @@
+def subtract(a, b):
+    return a - b
diff --git a/README.md b/README.md
--- /dev/null
+++ b/README.md
@@ -0,0 +1,1 @@
+hello
"""


class DiffParsingTests(unittest.TestCase):
    def test_added_line_numbers_per_file(self):
        self.assertEqual(q.added_lines(DIFF), {"src/calc.py": [2, 3, 4, 13, 14], "README.md": [1]})

    def test_added_line_texts(self):
        texts = q.added_line_texts(DIFF)
        self.assertIn(("src/calc.py", 3, '        raise ValueError("x")'), texts)
        self.assertIn(("README.md", 1, "hello"), texts)
        self.assertNotIn(("src/calc.py", 1, " def add(a, b):"), texts)


class CoverageTests(unittest.TestCase):
    def test_only_added_executable_lines_count(self):
        report = {"files": {"src/calc.py": {"executed_lines": [1, 2, 5, 13, 14], "missing_lines": [3, 4]}}}
        result = q.new_line_coverage(report, q.added_lines(DIFF))
        self.assertEqual((result["measurable"], result["covered"]), (5, 3))
        self.assertAlmostEqual(result["percent"], 60.0)
        self.assertEqual(result["files"]["src/calc.py"]["missing"], [3, 4])
        self.assertNotIn("README.md", result["files"])  # documentation has no executable lines

    def test_a_module_the_tests_never_imported_counts_as_uncovered(self):
        report = {"files": {"src/new.py": {"executed_lines": [], "missing_lines": [1, 2, 3]}}}
        result = q.new_line_coverage(report, {"src/new.py": [1, 2, 3]})
        self.assertEqual(result["percent"], 0.0)

    def test_files_do_not_count_towards_coverage(self):
        # One uncovered product line, plus forty test lines that obviously execute: still 0%, not 98%.
        report = {"files": {"src/calc.py": {"executed_lines": [], "missing_lines": [1]},
                            "tests/test_calc.py": {"executed_lines": list(range(1, 41)), "missing_lines": []}}}
        result = q.new_line_coverage(report, {"src/calc.py": [1], "tests/test_calc.py": list(range(1, 41))})
        self.assertEqual((result["percent"], result["measurable"]), (0.0, 1))

    def test_nothing_measurable_is_not_a_failure(self):
        result = q.new_line_coverage({"files": {}}, {"docs/a.md": [1]})
        self.assertIsNone(result["percent"])
        self.assertEqual(result["measurable"], 0)

    def test_paths_match_on_suffix(self):
        report = {"files": {"src/calc.py": {"executed_lines": [2], "missing_lines": []}}}
        result = q.new_line_coverage(report, {"/repo/src/calc.py": [2]})
        self.assertEqual(result["percent"], 100.0)

    def test_test_command_is_derived_from_the_check_command(self):
        self.assertEqual(q.derive_test_command("python3 -m unittest discover -s tests"),
                         "python3 -m coverage run --branch --source=. -m unittest discover -s tests")
        self.assertEqual(q.derive_test_command("python -B -m pytest -q"), "python3 -m coverage run --branch --source=. -m pytest -q")
        self.assertEqual(q.derive_test_command("pytest tests/"), "python3 -m coverage run --branch --source=. -m pytest tests/")
        self.assertIsNone(q.derive_test_command("make test"))

    def test_percent_parsed_from_custom_command_output(self):
        self.assertEqual(q.parse_percent("TOTAL\n1234  100  91  91.09%"), 91.09)
        self.assertIsNone(q.parse_percent("no numbers here"))


class ScopeTests(unittest.TestCase):
    def test_requirement_targets_and_test_files_are_allowed(self):
        outside, refused = q.out_of_scope(
            ["src/calc.py", "tests/test_calc.py", "app/test_x.py", "pkg/foo_test.go", "web/a.spec.ts"],
            ["src/calc.py"], [], [".github/**"])
        self.assertEqual((outside, refused), ([], []))

    def test_unlisted_files_are_out_of_scope(self):
        outside, _ = q.out_of_scope(["src/calc.py", "src/other.py", "config/prod.yaml"], ["src/calc.py"], [], [])
        self.assertEqual(outside, ["config/prod.yaml", "src/other.py"])

    def test_configured_globs_extend_the_range(self):
        outside, _ = q.out_of_scope(["docs/guide.md"], [], ["docs/**"], [])
        self.assertEqual(outside, [])

    def test_protected_paths_win_even_when_listed(self):
        outside, refused = q.out_of_scope([".github/workflows/ci.yml", "prforge.toml"], [".github/workflows/ci.yml"],
                                          [".github/**"], [".github/**", "prforge.toml"])
        self.assertEqual(outside, [])
        self.assertEqual(refused, [".github/workflows/ci.yml", "prforge.toml"])

    def test_default_protected_list(self):
        self.assertIn(".github/**", q.DEFAULT_PROTECTED)


class SensitiveTests(unittest.TestCase):
    def test_secrets_in_added_lines_are_found(self):
        findings = q.sensitive_findings([
            ("src/a.py", 3, 'API_KEY = "sk-abcdefghijklmnopqrstuvwxyz0123456789"'),
            ("src/b.py", 4, "aws = 'AKIAIOSFODNN7EXAMPLE'"),
            ("keys/k.pem", 1, "-----BEGIN RSA PRIVATE KEY-----"),
            ("src/c.py", 9, "db_host = '192.168.1.20'"),
        ])
        self.assertEqual([f["kind"] for f in findings],
                         ["GitHub / OpenAI style token", "AWS access key", "private key", "private network address"])

    def test_ordinary_code_is_not_flagged(self):
        findings = q.sensitive_findings([
            ("src/a.py", 1, "def add(a, b): return a + b"),
            ("src/b.py", 2, "password = os.environ['PASSWORD']  # read from the environment"),
            ("README.md", 3, "Connect to `localhost` or see https://example.com/docs"),
            ("src/c.py", 4, "# values 10 and 192 are defaults"),
        ])
        self.assertEqual(findings, [])


class EnsureCoverageTests(unittest.TestCase):
    def test_lookup_answers_either_way_with_a_message(self):
        result = q.ensure_coverage(Path("/nonexistent-prforge-tools"), download=False)
        self.assertIn(result["ok"], (True, False))
        if not result["ok"]:
            self.assertIn("coverage", result["message"])
            self.assertEqual(result["env"], {})


if __name__ == "__main__":
    unittest.main()
