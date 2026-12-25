"""Quality rules: change scope, sensitive content and new-code coverage.

Pure functions only, so each rule can be tested on its own. The pipeline feeds
them git facts and decides what to do; nothing here runs an agent or touches a
repository. Thresholds and ranges come from configuration, never from here.
"""
from __future__ import annotations

import fnmatch
import json
import re
import subprocess
import threading
from pathlib import Path

HUNK = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@")
FILE_OLD = re.compile(r"^--- (?:a/)?(.*)$")
FILE_NEW = re.compile(r"^\+\+\+ (?:b/)?(.*)$")

# Lines an agent may always add or change: more tests are never out of scope.
TEST_FILE = re.compile(r"(^|/)(tests?|__tests__|specs?)/|(^|/)test_[^/]*\.py$|_test\.(py|go|rs|rb)$"
                       r"|\.(test|spec)\.(js|jsx|ts|tsx|mjs)$|(^|/)conftest\.py$|Test[A-Z][^/]*\.go$")

# Defaults only; the owner can add to either list in configuration.
DEFAULT_PROTECTED = [
    ".github/**", ".gitlab-ci.yml", ".circleci/**", "Jenkinsfile", "azure-pipelines*.yml", "azure-pipelines*.yaml",
    ".pre-commit-config.yaml", "prforge.toml", ".prforge.toml",
]

SENSITIVE = [
    ("private key", re.compile(r"-----BEGIN (?:RSA |EC |DSA |OPENSSH |PGP )?PRIVATE KEY(?: BLOCK)?-----")),
    ("AWS access key", re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b")),
    ("GitHub / OpenAI style token", re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{30,}|github_pat_[A-Za-z0-9_]{30,}|sk-[A-Za-z0-9]{32,})\b")),
    ("cloud account key", re.compile(r"\bAIza[0-9A-Za-z_\-]{35}\b|\bxox[baprs]-[A-Za-z0-9\-]{10,}\b")),
    ("assigned secret", re.compile(
        r"(?i)\b(?:api[_-]?key|secret[_-]?key|access[_-]?token|auth[_-]?token|client[_-]?secret|password|passwd)"
        r"\s*(?::=|=>|[:=])\s*['\"][^'\"\s]{8,}['\"]")),
    ("private network address", re.compile(r"\b(?:10\.\d{1,3}\.\d{1,3}\.\d{1,3}"
                                            r"|192\.168\.\d{1,3}\.\d{1,3}"
                                            r"|172\.(?:1[6-9]|2\d|3[01])\.\d{1,3}\.\d{1,3})\b")),
]
# Things that look like the patterns but are not secrets.
SENSITIVE_EXCEPTION = re.compile(r"^(?:192\.168\.\d+\.\d+|10\.\d+\.\d+\.\d+)$|example\.com|localhost|127\.0\.0\.1|0\.0\.0\.0")


# ------------------------------------------------------------------ diff parsing
def added_lines(diff_text: str) -> dict[str, list[int]]:
    """Line numbers added by a `git diff -U0`, per new-side path."""
    added: dict[str, list[int]] = {}
    current = None
    for line in diff_text.splitlines():
        match = FILE_NEW.match(line)
        if match and match.group(1) != "/dev/null":
            current = match.group(1)
            added.setdefault(current, [])
            continue
        if line.startswith("diff --git"):
            current = None
            continue
        match = HUNK.match(line)
        if match and current is not None:
            start = int(match.group(1))
            count = int(match.group(2)) if match.group(2) is not None else 1
            if count:
                added[current].extend(range(start, start + count))
    return added


def added_line_texts(diff_text: str) -> list[tuple[str, int, str]]:
    """(path, line number, text) for every added line in a `git diff -U0`."""
    result = []
    current, line_no = None, None
    for line in diff_text.splitlines():
        if line.startswith("diff --git"):
            current = None
            continue
        match = FILE_NEW.match(line)
        if match and match.group(1) != "/dev/null":
            current = match.group(1)
            continue
        match = HUNK.match(line)
        if match:
            line_no = int(match.group(1))
            continue
        if current is None or line_no is None or line.startswith(("+++", "---", "\\", "@@")):
            continue
        if line.startswith("+"):
            result.append((current, line_no, line[1:]))
            line_no += 1
        elif line.startswith("-") or line.startswith(" "):
            if not line.startswith("-"):
                line_no += 1
    return result


# ------------------------------------------------------------------ scope
def matches(path: str, patterns: list[str]) -> bool:
    for pattern in patterns:
        if pattern.endswith("/**"):
            if path.startswith(pattern[:-2]):
                return True
        elif fnmatch.fnmatch(path, pattern) or path == pattern:
            return True
    return False


def out_of_scope(changed: list[str], allowed_paths: list[str], allowed_globs: list[str],
                 protected: list[str]) -> tuple[list[str], list[str]]:
    """(out-of-scope paths, protected paths touched). Protected wins: a path may be listed and still be refused."""
    outside, refused = [], []
    for path in changed:
        if matches(path, protected):
            refused.append(path)
        elif TEST_FILE.search(path) or path in allowed_paths or matches(path, allowed_globs):
            continue
        else:
            outside.append(path)
    return sorted(set(outside)), sorted(set(refused))


# ------------------------------------------------------------------ sensitive content
def sensitive_findings(lines: list[tuple[str, int, str]]) -> list[dict]:
    findings = []
    for path, number, text in lines:
        if SENSITIVE_EXCEPTION.search(text):
            continue
        for label, pattern in SENSITIVE:
            match = pattern.search(text)
            if match:
                findings.append({"path": path, "line": number, "kind": label, "excerpt": text.strip()[:120]})
                break
    return findings


# ------------------------------------------------------------------ coverage
def new_line_coverage(coverage_json: dict, added: dict[str, list[int]]) -> dict:
    """Share of the added executable product lines that the tests executed (test files excluded)."""
    files = {}
    by_path = {}
    for name, data in (coverage_json.get("files") or {}).items():
        by_path[Path(name).as_posix()] = data
        by_path[Path(name).name] = data
    for path, numbers in added.items():
        if TEST_FILE.search(path):
            # Test code executes when the tests run; counting it would dilute the product code's coverage.
            continue
        data = by_path.get(Path(path).as_posix()) or by_path.get(Path(path).name)
        if not data:
            continue
        executed = set(data.get("executed_lines") or [])
        missing = set(data.get("missing_lines") or [])
        measurable = [n for n in numbers if n in executed or n in missing]
        if not measurable:
            continue
        uncovered = sorted(n for n in measurable if n not in executed)
        files[path] = {"measurable": len(measurable), "covered": len(measurable) - len(uncovered), "missing": uncovered}
    measurable = sum(f["measurable"] for f in files.values())
    covered = sum(f["covered"] for f in files.values())
    return {"measurable": measurable, "covered": covered,
            "percent": (100.0 * covered / measurable) if measurable else None, "files": files}


def derive_test_command(check_command: str) -> str | None:
    """A command that runs the repository's tests under coverage.py, or None when it cannot be derived."""
    command = check_command.strip()
    match = re.match(r"^(?:\w+/)?py(?:thon3?)?(?:\s+-\S+)*\s+-m\s+(.*)$", command)
    if match:
        return f"python3 -m coverage run --branch --source=. -m {match.group(1)}"
    if re.match(r"^(?:\w+/)?pytest\b", command):
        return f"python3 -m coverage run --branch --source=. -m {command}"
    return None


COVERAGE_VERSION = "7.10.7"


_tool_lock = threading.Lock()


def ensure_coverage(tools_dir: Path, download: bool = True) -> dict:
    """Make coverage.py importable without touching the system Python.

    Returns {"ok": bool, "env": {...}, "version": str, "sha256": str, "message": str}. Like the SOP this
    borrows from, the tool is fetched at a pinned version into prforge's own directory and its hash recorded.
    """
    try:
        version = subprocess.run(["python3", "-m", "coverage", "--version"], text=True, capture_output=True, timeout=30)
        if version.returncode == 0:
            return {"ok": True, "env": {}, "version": version.stdout.strip().splitlines()[0], "sha256": "system",
                    "message": "使用系统已安装的 coverage"}
    except (OSError, subprocess.TimeoutExpired):
        pass
    site = tools_dir / "py"
    marker = tools_dir / f"coverage-{COVERAGE_VERSION}.ok"
    if marker.is_file():
        return {"ok": True, "env": {"PYTHONPATH": str(site)}, "version": COVERAGE_VERSION, "sha256": marker.read_text().strip(),
                "message": f"使用 prforge 自带的 coverage {COVERAGE_VERSION}"}
    if not download:
        return {"ok": False, "env": {}, "version": "", "sha256": "", "message": "coverage 未安装"}
    import hashlib
    import zipfile

    # Runs may start in parallel; only one of them fetches the tool, the others reuse it.
    with _tool_lock:
        if marker.is_file():
            return {"ok": True, "env": {"PYTHONPATH": str(site)}, "version": COVERAGE_VERSION,
                    "sha256": marker.read_text().strip(), "message": f"使用 prforge 自带的 coverage {COVERAGE_VERSION}"}
        return _fetch_coverage(tools_dir, site, marker)


def _fetch_coverage(tools_dir: Path, site: Path, marker: Path) -> dict:
    try:
        done = subprocess.run(["python3", "-m", "pip", "download", f"coverage=={COVERAGE_VERSION}", "--no-deps",
                               "--only-binary=:all:", "--dest", str(tools_dir), "--quiet", "--disable-pip-version-check"],
                              text=True, capture_output=True, timeout=300)
    except (OSError, subprocess.TimeoutExpired) as exc:
        done = None
        error = str(exc)
    if done is None or done.returncode != 0:
        return {"ok": False, "env": {}, "version": "", "sha256": "",
                "message": f"无法下载 coverage {COVERAGE_VERSION}。请手动安装：pip install coverage=={COVERAGE_VERSION}"
                           + (f"（{error}）" if done is None else f"（{(done.stderr or done.stdout).strip()[-300:]}）")}
    wheels = sorted(tools_dir.glob(f"coverage-{COVERAGE_VERSION}-*.whl"))
    if not wheels:
        return {"ok": False, "env": {}, "version": "", "sha256": "", "message": "pip 没有给出 coverage 的 wheel 文件"}
    wheel = wheels[-1]
    digest = hashlib.sha256(wheel.read_bytes()).hexdigest()
    zipfile.ZipFile(wheel).extractall(site)
    # The marker is what tells later runs the tool is complete, so it appears only once the files are all there.
    pending = marker.with_suffix(".pending")
    pending.write_text(digest, encoding="utf-8")
    pending.replace(marker)
    return {"ok": True, "env": {"PYTHONPATH": str(site)}, "version": COVERAGE_VERSION, "sha256": digest,
            "message": f"已下载并固定 coverage {COVERAGE_VERSION}（sha256 {digest[:12]}）"}


def parse_percent(output: str) -> float | None:
    """The coverage percentage a custom command printed: the last number in its output."""
    numbers = re.findall(r"\d+(?:\.\d+)?", output.replace(",", ""))
    return float(numbers[-1]) if numbers else None
