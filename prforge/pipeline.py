"""The pipeline: issue in, mergeable PR out.

Each stage is a method ``st_<name>`` returning the name of the next stage. A
stage that wants a redo raises ``Retry(target, reason)``; ``execute`` counts
those per target and fails the run when a limit is reached. The next stage is
persisted before it runs, so ``prforge resume`` picks up exactly where a run
stopped.
"""
from __future__ import annotations

import json
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

from . import __version__, prompts
from . import quality as q
from .agents import run_agent
from .config import Config
from .openspec import Change, OpenSpec, change_documents, git_changed_paths
from .shell import CmdError, run

VERDICT_RE = re.compile(r"VERDICT:\s*(PASS|REJECT)", re.I)
ISSUE_URL_RE = re.compile(r"github\.com/([\w.-]+/[\w.-]+)/issues/(\d+)")
ISSUE_SHORT_RE = re.compile(r"([\w.-]+/[\w.-]+)#(\d+)")
ISSUE_HASH_RE = re.compile(r"#(\d+)")
REPO_RE = re.compile(r"^[\w.-]+/[\w.-]+$")
GITHUB_SLUG_RE = re.compile(r"github\.com[:/]([\w.-]+/[\w.-]+?)(?:\.git)?/?$")

# Retrying a stage is bounded by a limit keyed on the stage being retried.
LIMIT_KEYS = {
    "clarify": None,
    "design": "design_reworks",
    "implement": "implement_reworks",
    "conflict_resolve": "conflict_attempts",
    "sync_main": "sync_rounds",
    "ci_fix": "ci_fixes",
}
CACHE_NAMES = {"__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache", "node_modules", ".cache"}


# Script stages chained without an agent call in between; far more than any legitimate path needs.
STAGES = frozenset({
    "setup", "clarify", "prepare", "design", "validate_spec", "spec_review", "spec_pr", "code_branch", "implement",
    "verify", "review", "checks", "archive", "archive_fix", "archive_check", "code_pr", "sync_main",
    "conflict_resolve", "conflict_spec_review", "push_updated", "mergeable", "coverage", "ci_fix",
})

# Failures of the agent's own environment. Retrying cannot fix these, so they stop the run on first sight.
INFRA_ERROR = re.compile(
    r"404 Not Found|not supported by any configured account|invalid[ _-]?api[ _-]?key|401 Unauthorized|Incorrect API key"
    r"|authentication_error|环境变量 \S+ 没有设置|insufficient_quota|exceeded your current quota|No such file or directory\s*$",
    re.I)


def infra_reason(result) -> str | None:
    """Why this agent failure is the environment's fault rather than the work's; None when it might be the work."""
    if result.code == 127:
        return "agent 命令不存在或无法启动（退出码 127）"
    if result.code == 124:
        return "agent 超时被终止（退出码 124）"
    tail = result.log_path.read_text(encoding="utf-8", errors="replace")[-8000:]
    match = INFRA_ERROR.search(tail)
    return f"agent 的运行环境有问题，重试没有用。日志里的错误：{match.group(0)}" if match else None


MAX_HOPS = 40
RETRY_BACKOFF_MAX = 120


BLOCKER_LINE = re.compile(r"(?im)^[ \t]*(?:[-*>]|\d+\.)?[ \t]*BLOCKER[ \t]*[:：][^\n]*")


def find_blockers(text: str) -> list[str]:
    """Lines that declare a blocker. A sentence merely saying "no BLOCKER" does not count."""
    return [match.group(0).strip() for match in BLOCKER_LINE.finditer(text)]


PATH_LINE = re.compile(r"^\s*(?:[-*>]|\d+\.)?\s*`?((?:[A-Za-z0-9_.-]+/)+[A-Za-z0-9_.-]+\.[A-Za-z0-9]+)`?\s*(.*)$")


def target_files(requirement: str, include_new: bool = False) -> list[str]:
    """Repository paths listed under the requirement's "目标文件" heading.

    Existing files to change, plus (only when include_new) the ones marked 新建. Just that section
    counts: the rest of the document mentions paths for other reasons (files not to create, config
    that is absent, examples).
    """
    existing: list[str] = []
    new: list[str] = []
    in_section = False
    for line in requirement.splitlines():
        if line.startswith("#"):
            in_section = "目标文件" in line
            continue
        if not in_section:
            continue
        match = PATH_LINE.match(line)
        if not match:
            continue
        path, rest = match.group(1), match.group(2)
        if re.search(r"新建", rest):
            new.append(path)
        elif not re.search(r"不存在|无需|无需修改|不修改|不新增", rest):
            existing.append(path)
    return existing + new if include_new else existing


class Retry(Exception):
    def __init__(self, stage: str, reason: str):
        self.stage = stage
        self.reason = reason
        super().__init__(reason)


class Fail(Exception):
    pass


class Cancelled(Exception):
    """cancel_run was called; the run stops at the next stage boundary."""


def now() -> str:
    return datetime.now(timezone.utc).astimezone().strftime("%H:%M:%S")


def parse_issue(ref: str | None, requirement_file: str | None, repo_opt: str | None) -> dict:
    """Accept an issue URL, ``owner/repo#123``, ``#123``, or a requirement file."""
    if requirement_file:
        path = Path(requirement_file).expanduser()
        if not path.is_file():
            raise Fail(f"需求文件不存在：{path}")
        if not repo_opt:
            raise Fail("用需求文件启动时必须用 --repo 指定代码仓库")
        return {"repo_spec": repo_opt, "issue_number": None, "requirement_file": str(path.resolve())}
    if not ref:
        raise Fail("需要一个 issue（链接、owner/repo#123 或 #123），或用 --requirement 给出需求文件")
    if Path(ref).expanduser().is_file():
        return parse_issue(None, ref, repo_opt)
    for pattern in (ISSUE_URL_RE, ISSUE_SHORT_RE):
        match = pattern.search(ref)
        if match:
            return {"repo_spec": match.group(1), "issue_number": int(match.group(2)), "requirement_file": None}
    match = ISSUE_HASH_RE.fullmatch(ref.strip())
    if match:
        if not repo_opt:
            raise Fail("#123 形式需要同时用 --repo 指定仓库")
        return {"repo_spec": repo_opt, "issue_number": int(match.group(1)), "requirement_file": None}
    raise Fail(f"无法识别的 issue：{ref}")


def github_slug(repo_spec: str) -> str | None:
    match = REPO_RE.match(repo_spec)
    if match:
        return repo_spec
    match = GITHUB_SLUG_RE.search(repo_spec)
    return match.group(1) if match else None


def change_doc(change_id: str) -> str:
    """The prompt line telling the agent where the Change documents live (or that there is none yet)."""
    if not change_id:
        return "Change 尚未创建：本阶段只读仓库，不得创建 openspec/ 下的内容。"
    return (f"活动 Change 在 openspec/changes/{change_id}/。如果这个目录不存在，说明 Change 已经归档，"
            f"文档在 openspec/changes/archive/ 下名字以 {change_id} 结尾的目录里。已归档后不得重新创建活动目录，也不得再次归档。")


class Run:
    def __init__(self, cfg: Config, run_dir: Path):
        self.cfg = cfg
        self.dir = run_dir
        self.repo = run_dir / "repo"
        self.reports = run_dir / "reports"
        self.logs = run_dir / "logs"
        self.state_path = run_dir / "state.json"
        self.state: dict = json.loads(self.state_path.read_text(encoding="utf-8")) if self.state_path.exists() else {}
        self.slug = github_slug(self.state.get("repo_spec", ""))
        self.github = self.slug is not None
        self.check_command = cfg.check_command(Path(self.state.get("repo_spec", "").rstrip("/").removesuffix(".git")).name)
        self.os = OpenSpec(cfg.delivery["openspec_command"], self.repo)

    # ---------------------------------------------------------------- bookkeeping
    def save(self) -> None:
        self.state_path.write_text(json.dumps(self.state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    def say(self, message: str) -> None:
        line = f"[{now()}] {message}"
        print(line, flush=True)
        with (self.dir / "events.jsonl").open("a", encoding="utf-8") as handle:
            handle.write(json.dumps({"at": datetime.now(timezone.utc).isoformat(), "message": message}, ensure_ascii=False) + "\n")

    def echo(self, line: str) -> None:
        print("  │ " + (line if len(line) <= 300 else line[:300] + " …"), flush=True)

    def limit(self, stage: str) -> int:
        key = LIMIT_KEYS.get(stage)
        return int(self.cfg.limits[key]) if key else 3

    # ---------------------------------------------------------------- commands
    def git(self, *args: str, check: bool = True):
        return run(["git", *args], cwd=self.repo, check=check, timeout=600)

    def gh(self, *args: str, check: bool = True, cwd: Path | None = None):
        return run(["gh", *args], cwd=cwd or self.repo, check=check, timeout=300)

    def os_run(self, *args: str, timeout: float = 300) -> str:
        return self.os(*args, timeout=timeout)

    def change(self) -> Change:
        return Change(self.repo, self.state["change_id"])

    def untracked(self) -> list[str]:
        result = self.git("status", "--porcelain", "--untracked-files=all")
        return [line[3:].strip().strip('"') for line in result.stdout.splitlines() if line.startswith("??")]

    def drop_caches(self) -> None:
        """Delete untracked build/test caches so commit_all never picks them up."""
        for path in self.untracked():
            if any(part in CACHE_NAMES for part in Path(path).parts) or path.endswith((".pyc", ".pyo")):
                target = self.repo / path
                if target.is_dir():
                    run(["rm", "-rf", str(target)])
                elif target.exists():
                    target.unlink()

    def tree(self) -> tuple:
        """What a read-only stage must leave untouched: HEAD, tracked changes, new files (caches aside)."""
        head = self.git("rev-parse", "HEAD").stdout.strip()
        tracked = self.git("status", "--porcelain", "--untracked-files=no").stdout
        self.drop_caches()
        return head, tracked, tuple(sorted(self.untracked()))

    def commit_all(self, message: str) -> bool:
        self.drop_caches()
        if not self.git("status", "--porcelain", "--untracked-files=all").stdout.strip():
            return False
        self.git("add", "-A")
        self.git("commit", "-q", "-m", message)
        return True

    # ---------------------------------------------------------------- agents
    def ctx(self, **values: str) -> dict:
        state = self.state
        base = dict(
            repo=str(self.repo), reports=str(self.reports), issue_url=state.get("issue_url", ""),
            base=state.get("base", ""), change_id=state.get("change_id", ""),
            change_doc=change_doc(state.get("change_id", "")),
            openspec_cmd=self.cfg.delivery["openspec_command"], phase_note="", feedback="", bootstrap_note="", extra="",
            coverage_note=self.coverage_note(),
        )
        base.update(values)
        return base

    def call(self, stage: str, template: str, **values: str):
        # A stage entered through a Retry is told why it was sent back.
        reason = self.state.setdefault("feedback", {}).pop(stage, None)
        if reason:
            values["extra"] = (values.get("extra", "") + f"\n## 上一轮被打回的原因（必须解决）\n{reason.strip()}").strip()
        self.hops = 0
        prompt = prompts.render(template, **self.ctx(**values))
        self.say(f"调用 agent：{stage}（提示词 {self.dir / 'prompts' / f'{stage}.md'}）")
        result = run_agent(self.cfg.agent, prompt, workdir=self.repo, run_dir=self.dir, stage=stage, echo=self.echo,
                           cancel_check=lambda: (self.dir / "CANCEL").exists())
        if result.code == 130 and (self.dir / "CANCEL").exists():
            self.state.update({"status": "cancelled", "reason": "调用方取消了这次运行", "stage": stage})
            self.save()
            self.say(f"{stage} 进行中被取消，agent 已终止")
            raise Cancelled()
        self.say(f"agent {stage} 退出码 {result.code}（日志 {result.log_path}）")
        return result

    def failure(self, result, what: str) -> str:
        """Why an agent stage failed, ending with the real error from its log rather than just an exit code."""
        environment = infra_reason(result)
        if environment:
            raise Fail(f"{what}：{environment}\n\n日志：{result.log_path}")
        tail = result.log_path.read_text(encoding="utf-8", errors="replace").strip()[-1200:]
        return f"{what}（退出码 {result.code}）。日志末尾：\n{tail}"

    def report_text(self, name: str) -> str | None:
        path = self.reports / name
        return path.read_text(encoding="utf-8") if path.is_file() else None

    def critique(self, name: str) -> str:
        text = self.report_text(name) or ""
        return text.strip()[-6000:]

    def review(self, stage: str, template: str, report: str, pass_to: str, reject_to: str, **values: str) -> str:
        """Run a read-only reviewer and route on the VERDICT line of its report."""
        before = self.tree()
        self.reports.mkdir(parents=True, exist_ok=True)
        (self.reports / report).unlink(missing_ok=True)
        result = self.call(stage, template, **values)
        after = self.tree()
        environment = infra_reason(result)
        if environment:
            raise Fail(f"{stage}：{environment}\n\n日志：{result.log_path}")
        text = self.report_text(report) or ""
        found = VERDICT_RE.findall(text) or VERDICT_RE.findall(result.log_path.read_text(encoding="utf-8", errors="replace"))
        verdict = found[-1].upper() if found else None
        # A verdict is a conclusion, not a failure, and it has to agree with the findings: only a
        # [blocking] finding justifies REJECT, and PASS with a [blocking] finding is not a PASS.
        blocking = [line.strip() for line in text.splitlines() if re.match(r"(?i)^\W*\[blocking]", line)]
        advisories = [line.strip() for line in text.splitlines() if re.match(r"(?i)^\W*\[advisory]", line)]
        if verdict in ("PASS", "REJECT") and bool(blocking) != (verdict == "REJECT"):
            return self.retry(stage, f"评审结论和发现的问题对不上：结论是 {verdict}，但标注 [blocking] 的发现有 {len(blocking)} 条。"
                                    "每条发现必须以 [blocking] 或 [advisory] 开头；只有存在 [blocking] 时才能 REJECT，"
                                    "只有 [advisory] 时应写 PASS。请重新给出结论一致的原报告。")
        if before != after:
            return self.retry(reject_to, f"{stage} 是只读评审，但仓库被改动了（HEAD 或已跟踪文件有变化）")
        if result.code == 0 and verdict == "PASS" and text.strip():
            self.state["reviewed_head"] = after[0]
            if advisories:
                self.state.setdefault("advisories", {})[stage] = advisories
                self.say(f"{stage} 通过，另有 {len(advisories)} 条建议级发现已记录")
            return pass_to
        reason = text.strip()[-2000:] if text.strip() else f"没有写出 {report}，或报告缺少 VERDICT 行"
        return self.retry(reject_to, f"{stage} 未通过（{verdict or '无结论'}）：\n{reason}")

    def retry(self, stage: str, reason: str) -> str:
        raise Retry(stage, reason)

    # ---------------------------------------------------------------- stages
    def st_setup(self) -> str:
        state = self.state
        if state.get("requirement_file"):
            text = Path(state["requirement_file"]).read_text(encoding="utf-8")
            title = next((line.lstrip("#").strip() for line in text.splitlines() if line.startswith("#")), text.strip().splitlines()[0])
            body, url = text, state["requirement_file"]
        else:
            slug = self.slug
            if not slug:
                raise Fail(f"无法从仓库地址识别 GitHub 仓库：{state['repo_spec']}")
            issue = json.loads(self.gh("api", f"repos/{slug}/issues/{state['issue_number']}").stdout)
            if issue.get("pull_request"):
                raise Fail(f"#{state['issue_number']} 是 PR，不是 issue")
            title, body, url = issue["title"], issue.get("body") or "", issue.get("html_url", "")
        state["title"] = title.strip()
        state["issue_url"] = url
        self.reports.mkdir(parents=True, exist_ok=True)
        (self.reports / "issue.md").write_text(f"# {title.strip()}\n\n{body}\n", encoding="utf-8")

        if not (self.repo / ".git").exists():
            self.repo.parent.mkdir(parents=True, exist_ok=True)
            self.say(f"克隆 {state['repo_spec']} …")
            if self.github and not GITHUB_SLUG_RE.search(state["repo_spec"]):
                self.gh("repo", "clone", self.slug, str(self.repo), "--", "--quiet", cwd=self.dir)
            else:
                run(["git", "clone", "--quiet", state["repo_spec"], str(self.repo)], cwd=self.dir, timeout=900)
        base = self.cfg.delivery["base_branch"] or self.default_branch()
        state["base"] = base
        self.git("fetch", "--quiet", "origin")
        self.git("rev-parse", "--verify", "--quiet", f"origin/{base}")
        if not self.git("config", "--get", "user.email", check=False).stdout.strip():
            if not (self.cfg.git["name"] and self.cfg.git["email"]):
                raise Fail("git 没有配置提交身份：请执行 git config --global user.name/user.email，或在 prforge 配置的 [git] 段填写")
            self.git("config", "user.name", self.cfg.git["name"])
            self.git("config", "user.email", self.cfg.git["email"])
        state.setdefault("attempts", {})
        state.setdefault("phase", "initial")
        state["toolchain"] = {
            "prforge": __version__,
            "agent": self.cfg.agent["preset"],
            "model": self.cfg.agent["model"] or self.cfg.agent.get("api_model") or "(命令行默认)",
            "git": self.git("--version").stdout.strip(),
            "openspec": run(["bash", "-c", f"{self.cfg.delivery['openspec_command']} --version"], check=False).out.strip()[-60:],
        }
        self.save()
        return "clarify"

    def default_branch(self) -> str:
        if self.github and not GITHUB_SLUG_RE.search(self.state["repo_spec"]):
            return json.loads(self.gh("repo", "view", self.slug, "--json", "defaultBranchName").stdout)["defaultBranchName"]
        result = self.git("symbolic-ref", "--short", "refs/remotes/origin/HEAD", check=False)
        if result.code == 0 and result.stdout.strip().startswith("origin/"):
            return result.stdout.strip().removeprefix("origin/")
        return "main"

    def st_clarify(self) -> str:
        result = self.call("clarify", prompts.CLARIFY, change_id="")
        text = self.report_text("requirement.md")
        if result.code != 0 or not (text or "").strip():
            return self.retry("clarify", "需求定型失败或没有写出 requirement.md")
        blockers = find_blockers(text)
        import hashlib

        self.state["requirement_sha256"] = hashlib.sha256(text.encode()).hexdigest()
        if blockers:
            raise Fail(f"需求存在无法推进的阻塞项（见 {self.reports / 'requirement.md'}）：\n" + "\n".join(blockers))
        return "prepare"

    @staticmethod
    def excerpt(text: str, marker: str, lines: int = 6) -> str:
        rows = text.splitlines()
        hits = [i for i, row in enumerate(rows) if marker in row]
        return "\n".join(rows[i:i + lines][-1] for i in hits[:3]) if hits else ""

    def st_prepare(self) -> str:
        state = self.state
        base = state["base"]
        self.git("switch", "--quiet", base, check=False)
        self.git("switch", "-C", base, f"origin/{base}", "--quiet")
        self.target_precheck()

        bootstrap: list[str] = []
        if not self.os.config.is_file():
            if not self.cfg.delivery["openspec_init"]:
                raise Fail("仓库没有 openspec/config.yaml，且配置里关闭了 openspec_init")
            before = set(git_changed_paths(self.repo))
            self.os_run("init", *self.cfg.delivery["openspec_init_args"].split(), timeout=600)
            if not self.os.config.is_file():
                raise Fail("openspec init 执行后没有生成 openspec/config.yaml")
            bootstrap = sorted(set(git_changed_paths(self.repo)) - before)
            state["bootstrap_paths"] = bootstrap

        title = state.get("title", "")
        words = re.findall(r"[a-z0-9]+", title.lower())[:5] or ["change"]
        number = f"issue-{state['issue_number']}-" if state.get("issue_number") else ""
        # Titles without latin words (e.g. all Chinese) would all collapse to one id, so add a content digest.
        import hashlib

        digest = hashlib.sha256((str(state.get("issue_number") or "") + (self.report_text("requirement.md") or "")).encode()).hexdigest()[:8]
        change_id = f"{number}{'-'.join(words)}-{digest}"[:60].rstrip("-")
        change = Change(self.repo, change_id)
        if not change.dir.is_dir() and change.archived_dirs():
            raise Fail(f"Change {change_id} 已有归档记录；为避免覆盖历史，请修改 issue 标题后重试")
        state["change_id"] = change_id
        branch = f"prforge/spec-{change_id}"
        state["spec_branch"] = branch
        if self.git("switch", "--quiet", branch, check=False).code != 0:
            self.git("switch", "-c", branch, "--quiet")
        if not change.dir.is_dir():
            self.os_run("new", "change", change_id, "--json")
        if not change.dir.is_dir():
            raise Fail(f"OpenSpec 没有创建预期的目录：{change.dir}")
        self.save()
        self.say(f"Change 就绪：{change_id}（规格分支 {branch}）")
        return "design"

    def target_precheck(self) -> None:
        """Existing files the requirement names as targets must exist on the base branch."""
        requirement = self.report_text("requirement.md") or ""
        missing = [f"- {path}（“目标文件”里列为现有文件，但基线分支上不存在）"
                   for path in target_files(requirement) if not (self.repo / path).is_file()]
        if missing:
            raise Fail("需求里要求修改的现有文件在仓库中不存在。请确认仓库、基线分支或路径；工具不会擅自创建替代文件。\n"
                       + "\n".join(missing))

    def st_design(self) -> str:
        result = self.call("design", prompts.DESIGN, bootstrap_note=self.bootstrap_note())
        if result.code != 0:
            return self.retry("design", self.failure(result, "设计 agent 失败"))
        return "validate_spec"

    def bootstrap_note(self) -> str:
        """Files openspec init created when the repo first adopted OpenSpec; they belong in the spec commit."""
        paths = self.state.get("bootstrap_paths") or []
        return f"，以及仓库首次接入 OpenSpec 的初始化文件（{', '.join(paths)}）" if paths else ""

    def st_validate_spec(self) -> str:
        state = self.state
        change = self.change()
        try:
            change.documents()
        except ValueError as exc:
            return self.retry("design", str(exc))
        placeholders = change.placeholders()
        if placeholders:
            return self.retry("design", "\n".join(placeholders))
        # validate only warns here, but archive refuses a MODIFIED requirement for a spec that does not exist.
        dangling = [
            f"{path.relative_to(self.repo)} 声明了 MODIFIED Requirements，但 openspec/specs/{path.parent.name}/spec.md 不存在；新能力应写 ADDED"
            for path in change.spec_files
            if re.search(r"(?m)^##\s+MODIFIED\s+Requirements", path.read_text(encoding="utf-8"))
            and not (self.repo / "openspec" / "specs" / path.parent.name / "spec.md").is_file()
        ]
        if dangling:
            return self.retry("design", "\n".join(dangling))
        try:
            self.os_run("validate", change.id, "--type", "change", "--strict", "--json")
        except CmdError as exc:
            return self.retry("design", f"OpenSpec 严格校验未通过：\n{exc.output[-3000:]}")
        stats = change.task_stats()
        if stats["total"] == 0:
            return self.retry("design", "tasks.md 里没有可勾选的实施任务")
        allowed = change.allowed_prefixes(state.get("bootstrap_paths"))
        invalid = [p for p in git_changed_paths(self.repo) if not p.startswith(allowed)]
        if invalid:
            return self.retry("design", "规格阶段只能修改本次 Change 的文档，发现越界文件：\n- " + "\n- ".join(invalid))
        state["spec_hash"] = change.spec_hash()
        self.say(f"严格校验通过：任务 {stats['total']} 项，specHash={state['spec_hash'][:12]}")
        return "spec_review"

    def st_spec_review(self) -> str:
        if self.review("spec_review", prompts.SPEC_REVIEW, "spec-review.md", "spec_pr", "design",
                       bootstrap_note=self.bootstrap_note()) == "spec_pr":
            self.state["spec_hash"] = self.change().spec_hash()
            return "spec_pr"
        return "design"

    def st_spec_pr(self) -> str:
        state = self.state
        push = bool(self.cfg.delivery["push"])
        title = state["title"]
        self.commit_all(f"docs(openspec): {title}")
        if not push:
            self.say("push = false：规格文档只提交在本地")
            return "code_branch"
        self.git("push", "-u", "--quiet", "origin", state["spec_branch"])
        if not self.github:
            # A local repository has no PR to merge; the spec commits ride along on the code branch.
            state["spec_merged"] = False
            return "code_branch"
        change = self.change()
        proposal = (change.dir / "proposal.md").read_text(encoding="utf-8") if (change.dir / "proposal.md").is_file() else ""
        body = self.reports / "spec-pr-body.md"
        body.write_text(
            f"由 prforge 自动创建。Change ID：`{change.id}`\n\n{proposal[:4000]}\n", encoding="utf-8")
        state["spec_pr"] = self.ensure_pr(state["spec_branch"], f"docs(openspec): {title}", body)
        self.say(f"规格 PR：{state['spec_pr']['url']}")
        if not self.cfg.delivery["merge_spec_pr"]:
            return "code_branch"
        self.merge_pr(state["spec_pr"]["number"], state["spec_branch"])
        state["spec_merged"] = True
        self.git("fetch", "--quiet", "origin")
        return "code_branch"

    def ensure_pr(self, branch: str, title: str, body: Path) -> dict:
        existing = json.loads(self.gh("pr", "list", "--head", branch, "--state", "open", "--json", "number,url", "--limit", "1").stdout)
        if existing:
            return existing[0]
        self.git("push", "-u", "--quiet", "origin", branch)
        url = self.gh("pr", "create", "--base", self.state["base"], "--head", branch, "--title", title[:250],
                      "--body-file", str(body)).stdout.strip()
        number = int(re.search(r"/pull/(\d+)", url).group(1))
        return {"number": number, "url": url}

    def merge_pr(self, number: int, branch: str) -> None:
        head = self.git("rev-parse", "HEAD").stdout.strip()
        method = self.cfg.delivery.get("spec_merge_method", "squash")
        for candidate in ([method, "merge"] if method == "squash" else [method]):
            result = self.gh("pr", "merge", str(number), f"--{candidate}", "--match-head-commit", head, check=False)
            if result.code == 0:
                break
        else:
            raise Fail(f"规格 PR #{number} 合并被拒绝（分支保护、检查未通过或当前 gh 账号无合并权限）：\n{result.out[-2500:]}")
        state = self.pr_state(number, "state,mergeCommit,mergedAt,url")
        for _ in range(12):
            if state.get("state") == "MERGED":
                break
            time.sleep(5)
            state = self.pr_state(number, "state,mergeCommit,mergedAt,url")
        if state.get("state") != "MERGED" or not (state.get("mergeCommit") or {}).get("oid"):
            raise Fail(f"规格 PR #{number} 的合并命令已接受，但 GitHub 上没有变为 MERGED")
        self.state["spec_pr"].update({"mergedAt": state.get("mergedAt"), "mergeCommit": state["mergeCommit"]["oid"]})
        self.say(f"规格 PR #{number} 已合并（{candidate}）")

    def pr_state(self, number: int, fields: str) -> dict:
        return json.loads(self.gh("pr", "view", str(number), "--json", fields).stdout)

    def st_code_branch(self) -> str:
        state = self.state
        self.git("fetch", "--quiet", "origin")
        start = f"origin/{state['base']}" if state.get("spec_merged") else state["spec_branch"]
        branch = f"prforge/code-{state['change_id']}"
        state["code_branch"] = branch
        if self.git("rev-parse", "--verify", "--quiet", f"refs/heads/{branch}", check=False).code != 0:
            self.git("switch", "-c", branch, start, "--quiet")
        else:
            self.git("switch", "--quiet", branch)
        self.save()
        self.say(f"代码分支：{branch}（起点 {start}）")
        return "implement"

    def st_implement(self) -> str:
        note = prompts.POST_MERGE_NOTE if self.state["phase"] == "post-merge" else ""
        result = self.call("implement", prompts.IMPLEMENT, phase_note=note)
        if result.code != 0:
            return self.retry("implement", self.failure(result, "实现 agent 失败"))
        if not (self.report_text("implementation.md") or "").strip():
            return self.retry("implement", "没有写出 implementation.md")
        # Commit before verification so tests and reviews refer to one definite tree, not a moving worktree.
        self.commit_all(f"{self.state['title']}：实现")
        return "verify"

    def st_verify(self) -> str:
        note = prompts.POST_MERGE_NOTE if self.state["phase"] == "post-merge" else ""
        return self.review("verify", prompts.VERIFY, "test-report.md", "review", "implement", phase_note=note)

    def st_review(self) -> str:
        note = prompts.POST_MERGE_NOTE if self.state["phase"] == "post-merge" else ""
        return self.review("review", prompts.REVIEW, "review.md",
                           "checks" if self.state["phase"] == "initial" else "push_updated", "implement", phase_note=note)

    def st_archive(self) -> str:
        change = self.change()
        if not change.dir.is_dir():
            if not change.archived_dirs():
                raise Fail("活动 Change 和归档都不存在，无法继续")
            return "archive_check"
        if change.archived_dirs():
            # Never expected: archive moves the change. Deleting either copy could lose the only documents.
            raise Fail(f"活动 Change（{change.dir.relative_to(self.repo)}）和归档（{change.archived_dirs()[-1].relative_to(self.repo)}）同时存在。"
                       "请人工核对哪一份是最新的，处理后用 prforge resume --from archive 继续；工具不会擅自删除任何一份")
        if change.spec_hash() != self.state.get("spec_hash"):
            raise Fail("实现或验证阶段改动了已评审通过的规格文档。请检查 git diff 后用 prforge resume --from design 重新走规格评审")
        stats = change.task_stats()
        if stats["pending"] or not stats["total"]:
            return self.retry("implement", f"tasks.md 还有 {stats['pending']}/{stats['total']} 项未完成，不能归档")
        try:
            self.os_run("validate", change.id, "--type", "change", "--strict", "--json")
        except CmdError as exc:
            return self.retry("implement", f"归档前的严格校验失败：\n{exc.output[-3000:]}")
        self.state["pre_archive_documents"] = change_documents(change.dir)
        try:
            self.os_run("archive", change.id, "--yes", "--json")
        except CmdError as exc:
            raise Fail(f"openspec archive 失败（不是实现问题，需要人工看一下归档输出）：\n{exc.output[-3000:]}") from exc
        if change.dir.is_dir() or not change.archived_dirs():
            raise Fail("归档命令执行后活动 Change 仍然存在，或找不到归档目录")
        return "archive_check"

    def st_archive_check(self) -> str:
        change = self.change()
        # validate --all is happy with no change at all, so make sure the archived documents really exist.
        if not change.archived_dirs():
            raise Fail("找不到包含 proposal.md 的归档目录，规格文档可能丢失。工具拒绝推送一个没有规格文档的分支")
        try:
            self.os_run("validate", "--all", "--strict", "--json")
        except CmdError as exc:
            return self.retry("archive_fix", f"归档后的全量严格校验未通过：\n{exc.output[-3500:]}")
        self.say(f"已归档：{change.archived_dirs()[-1].relative_to(self.repo)}；全量严格校验通过")
        if not self.check_command and not self.coverage_enabled():
            # Without any configured gate the post-archive validation is the last one: pin the content it approved.
            self.state["verified_tree"] = self.fingerprint()
        # Gates ran before archiving; only redo them if the tree changed since (e.g. archive_fix edited it).
        return "code_pr" if self.gates_passed() else "checks"

    def post_archive(self) -> None:
        """Archiving must have moved every document intact; an exit code of 0 does not prove that."""
        before = self.state.get("pre_archive_documents") or {}
        archived = self.change().archived_dirs()
        after = change_documents(archived[-1]) if archived else {}
        lost = sorted(set(before) - set(after))
        changed = sorted(name for name in set(before) & set(after) if before[name] != after[name])
        if lost or changed:
            raise Fail("归档后文档与归档前不一致，拒绝继续（不会推送）。"
                       + (f"\n丢失：{lost}" if lost else "") + (f"\n内容变了：{changed}" if changed else "")
                       + "\n归档目录：" + (str(archived[-1].relative_to(self.repo)) if archived else "不存在"))
        if not after:
            raise Fail("归档目录里没有任何文档")

    def st_archive_fix(self) -> str:
        # `openspec archive` writes a placeholder Purpose for a capability it just created, and
        # validate --all refuses it. Only openspec/specs may be touched to repair that.
        before = set(self.git("status", "--porcelain", "--untracked-files=all").stdout.splitlines())
        result = self.call("archive_fix", prompts.ARCHIVE_FIX)
        touched = {line[3:].strip().strip('"').removesuffix("/") for line in
                   self.git("status", "--porcelain", "--untracked-files=all").stdout.splitlines()} - \
                  {line[3:].strip().strip('"').removesuffix("/") for line in before}
        stray = sorted(path for path in touched if not path.startswith("openspec/specs/"))
        if result.code != 0 or stray:
            return self.retry("archive_fix", "补写失败" + (f"，并且改动了规格以外的路径：{stray}" if stray else ""))
        return "archive_check"

    def fingerprint(self) -> str:
        """Hash of the working tree's content (tracked diff plus untracked files), committed or not."""
        import hashlib

        self.drop_caches()
        digest = hashlib.sha256()
        digest.update(self.git("diff", "HEAD").stdout.encode())
        for path in sorted(self.untracked()):
            digest.update(path.encode())
            target = self.repo / path
            if target.is_file():
                digest.update(target.read_bytes())
        return digest.hexdigest()

    def run_checks(self) -> None:
        """Run the repository's own check command; remember the tree it passed on."""
        if not self.check_command:
            return
        tree = self.fingerprint()
        if self.state.get("checks_passed_tree") == tree:
            return
        if self.state.get("checks_failed_tree") == tree:
            # Nothing changed since the last failure, so a redo cannot fix it: the command itself is suspect.
            raise Fail("检查命令在代码没有任何变化的情况下连续失败，重新实现解决不了。"
                       f"请确认配置里的检查命令是否正确：{self.check_command}")
        self.say(f"运行检查命令：{self.check_command}")
        result = run(["bash", "-c", self.check_command], cwd=self.repo, check=False, timeout=3600)
        if result.code != 0:
            self.state["checks_failed_tree"] = tree
            raise Retry("implement", f"检查命令失败（exit {result.code}）：{self.check_command}\n{result.out[-3000:]}\n\n"
                                    + self.baseline_check())
        self.state["checks_passed_tree"] = tree
        self.state.pop("checks_failed_tree", None)

    def baseline_check(self) -> str:
        """Run the same check command on the untouched base, once per run, only after a failure.

        This is what tells a failure the change introduced from one the repository already had.
        """
        done = self.state.get("baseline_check")
        if done:
            return done["summary"]
        base_sha = self.git("rev-parse", f"origin/{self.state['base']}").stdout.strip()
        worktree = self.dir / "baseline"
        run(["rm", "-rf", str(worktree)])
        self.git("worktree", "add", "--detach", "--quiet", str(worktree), base_sha)
        self.say(f"检查失败，在改动前的基线（{base_sha[:12]}）上跑同一命令做对照 …")
        try:
            result = run(["bash", "-c", self.check_command], cwd=worktree, check=False, timeout=3600)
        finally:
            self.git("worktree", "remove", "--force", str(worktree), check=False)
        self.reports.mkdir(parents=True, exist_ok=True)
        (self.reports / "baseline-check.log").write_text(
            f"$ {self.check_command}\nexit={result.code}\n\n{result.out}", encoding="utf-8")
        if result.code == 0:
            summary = f"基线对照：同一命令在改动前的基线上通过（退出码 0）。所以当前失败是本次改动引入的，必须修复。"
        elif result.code == 127:
            raise Fail(f"检查命令在基线上也无法运行（退出码 127）：{self.check_command}。命令本身在这台机器上不可用，请修正配置")
        else:
            summary = (f"基线对照：同一命令在改动前的基线上同样失败（退出码 {result.code}）。"
                       f"\n基线上失败的输出末尾：\n{result.out[-2000:]}\n"
                       "→ 基线上同样失败的用例属于仓库既有失败，不是本次改动引入的：不要修改无关代码或测试，"
                       "只在报告里列出并按 tasks.md 的基线差异规则处理。基线通过而当前失败的用例，才是本次改动引入、必须修复的。")
        self.state["baseline_check"] = {"baseSha": base_sha, "exit": result.code, "summary": summary}
        return summary

    def gates_passed(self) -> bool:
        """Have every enabled gate (check command, coverage) approved the content as it is right now?"""
        tree = self.fingerprint()
        if self.check_command and self.state.get("checks_passed_tree") != tree:
            return False
        if self.coverage_enabled() and self.state.get("coverage_passed_tree") != tree:
            return False
        return True

    def coverage_note(self) -> str:
        if not self.coverage_enabled():
            return "（本次运行未启用覆盖率门禁）"
        return f"，要求不低于 {float(self.cfg.quality['coverage_threshold']):.0f}%"

    def coverage_enabled(self) -> bool:
        return self.cfg.quality["coverage_mode"] != "off"

    def run_coverage(self) -> None:
        """Measure the share of added executable lines the tests execute; below the threshold is a rework."""
        if not self.coverage_enabled():
            return
        tree = self.fingerprint()
        if self.state.get("coverage_passed_tree") == tree:
            return
        result = self.measure_coverage()
        result["threshold"] = float(self.cfg.quality["coverage_threshold"])
        result["test_command"] = self.cfg.quality["test_command"] or q.derive_test_command(self.check_command or "")
        self.state["coverage"] = {k: v for k, v in result.items() if k != "files"}
        self.reports.mkdir(parents=True, exist_ok=True)
        (self.reports / "coverage.md").write_text(self.coverage_report(result), encoding="utf-8")
        percent, measurable = result["percent"], result["measurable"]
        if measurable == 0:
            self.say("覆盖率门禁：本次改动没有可度量的新增代码行（例如只有文档或配置），视为通过")
        elif percent < result["threshold"]:
            raise Retry("implement", f"新增代码覆盖率 {percent:.1f}%，低于要求的 {result['threshold']:.0f}%。"
                                    "下面是测试没有执行到的新增行，请为这些行为补充测试（不要为了数字删掉有效代码）：\n"
                                    + self.coverage_report(result))
        else:
            self.say(f"覆盖率门禁通过：新增代码覆盖率 {percent:.1f}%（要求 {result['threshold']:.0f}%）")
        self.state["coverage_passed_tree"] = tree

    @staticmethod
    def coverage_report(result: dict) -> str:
        lines = [f"# 新增代码覆盖率：{('%.1f%%' % result['percent']) if result['percent'] is not None else '无可度量行'}"
                 f"（要求 {result['threshold']:.0f}%）", "",
                 f"- 可度量的新增行：{result['measurable']}；被测试执行到的：{result['covered']}",
                 f"- 测试命令：{result.get('test_command')}", "", "| 文件 | 可度量 | 未执行到的新增行 |", "|---|---|---|"]
        for path, data in sorted(result.get("files", {}).items()):
            missing = ", ".join(str(n) for n in data["missing"][:40]) + (" …" if len(data["missing"]) > 40 else "")
            lines.append(f"| {path} | {data['measurable']} | {missing or '无'} |")
        return "\n".join(lines) + "\n"

    def measure_coverage(self) -> dict:
        mode = self.cfg.quality["coverage_mode"]
        if mode == "command":
            command = self.cfg.quality["coverage_command"]
            if not command:
                raise Fail("coverage_mode = command 需要配置 quality.coverage_command")
            done = run(["bash", "-c", command], cwd=self.repo, check=False, timeout=3600)
            percent = q.parse_percent(done.out)
            if done.code != 0 or percent is None:
                raise Fail(f"覆盖率命令没有给出百分比（退出码 {done.code}）：{command}\n{done.out[-1500:]}")
            return {"mode": mode, "percent": percent, "measurable": -1, "covered": -1, "files": {}}
        tool = q.ensure_coverage(self.cfg.tools_dir(), download=True)
        if not tool["ok"]:
            raise Fail("覆盖率门禁默认开启，但 coverage 工具不可用：" + tool["message"]
                       + "。也可以把 quality.coverage_mode 设为 off 关闭门禁")
        test_command = self.cfg.quality["test_command"] or q.derive_test_command(self.check_command or "")
        if not test_command:
            raise Fail("无法从检查命令推导出“在覆盖率统计下运行测试”的命令。请配置 quality.test_command"
                       "（例如 python3 -m coverage run --branch --source=. -m pytest），或把 coverage_mode 设为 command / off")
        env = {**tool["env"], "COVERAGE_FILE": str(self.dir / ".coverage")}
        tested = run(["bash", "-c", test_command], cwd=self.repo, check=False, env=env, timeout=3600)
        if tested.code != 0:
            raise Retry("implement", f"在覆盖率统计下运行测试失败（退出码 {tested.code}）：{test_command}\n{tested.out[-3000:]}")
        data_file = self.dir / "coverage.json"
        run(["bash", "-c", f"python3 -m coverage json -o '{data_file}'"], cwd=self.repo, env=env, timeout=300)
        added = q.added_lines(self.change_diff())
        result = q.new_line_coverage(json.loads(data_file.read_text(encoding="utf-8")), added)
        result.update({"mode": "python", "tool": tool["version"], "tool_sha256": tool["sha256"], "tool_note": tool["message"]})
        return result

    def st_coverage(self) -> str:
        self.run_coverage()
        return "archive" if self.change().dir.is_dir() else "code_pr"

    def verified_content(self) -> str | None:
        """The working-tree fingerprint that the final gate approved; None if nothing was approved."""
        if self.check_command:
            return self.state.get("checks_passed_tree")
        return self.state.get("coverage_passed_tree") if self.coverage_enabled() else self.state.get("verified_tree")

    def push_head(self, branch: str) -> str:
        """Push exactly the commit that was approved, identified by SHA, never whatever the branch points at later."""
        sha = self.git("rev-parse", "HEAD").stdout.strip()
        self.git("push", "--quiet", "origin", f"{sha}:refs/heads/{branch}")
        return sha

    def assert_pushed(self, branch: str) -> None:
        sha = self.git("rev-parse", "HEAD").stdout.strip()
        remote = self.git("ls-remote", "origin", f"refs/heads/{branch}").stdout.split()
        if not remote or remote[0] != sha:
            raise Fail(f"推送后远端分支 {branch} 指向 {remote[0][:12] if remote else '不存在'}，而不是本次批准的提交 {sha[:12]}")

    def st_checks(self) -> str:
        self.run_checks()
        if self.coverage_enabled():
            return "coverage"
        return "archive" if self.change().dir.is_dir() else "code_pr"

    def st_code_pr(self) -> str:
        state = self.state
        self.scope_check()
        if not self.gates_passed():
            raise Fail("检查或覆盖率门禁没有在当前内容上通过，拒绝推送")
        approved = self.verified_content()
        if approved is None and (self.check_command or self.coverage_enabled()):
            raise Fail("没有“检查已通过”的记录，拒绝推送")
        if approved is not None and approved != self.fingerprint():
            raise Fail("通过校验之后工作区又被改动，拒绝推送。用 git status / git diff 看改了什么；"
                       "排除后用 prforge resume --from review 重新评审")
        number = f" (#{state['issue_number']})" if state.get("issue_number") else ""
        self.commit_all(f"{state['title']}{number}")
        # Committing does not change content, so the approval still holds; re-pin it to the committed state.
        # Re-pin every approval to the committed state: committing does not change content.
        for key in ("checks_passed_tree", "coverage_passed_tree", "verified_tree"):
            if self.state.get(key) is not None:
                self.state[key] = self.fingerprint()
        if not self.cfg.delivery["push"]:
            self.say("push = false：代码只提交在本地")
            return "done"
        self.push_head(state["code_branch"])
        if not self.github:
            self.say(f"本地仓库：已推送分支 {state['code_branch']}（主干未改动）")
            return "sync_main"
        change = self.change()
        test_report = self.report_text("test-report.md") or ""
        spec_line = f"规格 PR：{state['spec_pr']['url']}\n" if state.get("spec_pr") else ""
        closes = f"Closes #{state['issue_number']}\n" if state.get("issue_number") else ""
        body = self.reports / "code-pr-body.md"
        body.write_text(
            f"由 prforge 自动创建。Change ID：`{change.id}`\n\n{closes}{spec_line}\n"
            f"## 验证报告（摘录）\n\n{test_report[:4000]}\n", encoding="utf-8")
        state["code_pr"] = self.ensure_pr(state["code_branch"], state["title"], body)
        self.say(f"代码 PR：{state['code_pr']['url']}")
        return "sync_main"

    def st_sync_main(self) -> str:
        state = self.state
        if not self.cfg.delivery["push"]:
            return "mergeable"
        self.git("fetch", "--quiet", "origin")
        remote = f"origin/{state['base']}"
        if self.git("merge-base", "--is-ancestor", remote, "HEAD", check=False).code == 0:
            return "mergeable"
        merged = self.git("merge", "--no-edit", "--quiet", remote, check=False)
        if merged.code == 0:
            self.say("已合入最新基线，需要复验和复审")
            state["phase"] = "post-merge"
            # Re-verification after integrating the base is a fresh round, not a continuation of the first.
            state["attempts"].pop("implement", None)
            return "verify"
        conflicted = self.git("diff", "--name-only", "--diff-filter=U").stdout.split()
        if not conflicted:
            self.git("merge", "--abort", check=False)
            raise Fail(f"合入最新基线失败，但没有冲突文件：\n{merged.out[-2500:]}")
        self.reports.mkdir(parents=True, exist_ok=True)
        remote_sha = self.git("rev-parse", remote).stdout.strip()
        (self.reports / "conflict.md").write_text(
            f"# 冲突说明\n\n- 当前分支：{state['code_branch']}\n- 目标分支：{state['base']}（{remote_sha}）\n"
            f"- 冲突文件（{len(conflicted)}）：\n" + "\n".join(f"- {p}" for p in conflicted) + "\n"
            "\n合并现场保留在工作区中，请直接继续解决。\n", encoding="utf-8")
        self.say(f"与最新基线冲突，共 {len(conflicted)} 个文件")
        state["phase"] = "post-merge"
        return "conflict_resolve"

    def st_conflict_resolve(self) -> str:
        result = self.call("conflict_resolve", prompts.CONFLICT, phase_note=prompts.POST_MERGE_NOTE,
                           extra=f"\n## 上一轮说明\n{self.critique('conflict-resolution.md')}" if self.critique("conflict-resolution.md") else "")
        text = self.report_text("conflict-resolution.md") or ""
        resolved = re.search(r"(?im)^\s*CONFLICTS_RESOLVED\s*[:：]\s*(YES|NO)\s*$", text)
        spec_changed = re.search(r"(?im)^\s*SPEC_REAPPROVAL_REQUIRED\s*[:：]\s*(YES|NO)\s*$", text)
        unmerged = self.git("diff", "--name-only", "--diff-filter=U").stdout.split()
        problems = []
        if result.code != 0 or not resolved or resolved.group(1).upper() != "YES":
            problems.append("冲突没有完整解决")
        if not spec_changed:
            problems.append("报告缺少 SPEC_REAPPROVAL_REQUIRED: YES/NO")
        if unmerged:
            problems.append("仍有未解决的冲突路径：\n- " + "\n- ".join(unmerged))
        if (self.repo / ".git" / "MERGE_HEAD").exists():
            problems.append("合并现场还没有提交（.git/MERGE_HEAD 存在）")
        if problems:
            return self.retry("conflict_resolve", "；".join(problems) + f"\n\n{text[-2000:]}")
        self.say("冲突已解决" + ("，规格含义有变化，需要复审" if spec_changed.group(1).upper() == "YES" else "，规格含义未变"))
        return "conflict_spec_review" if spec_changed.group(1).upper() == "YES" else "verify"

    def st_conflict_spec_review(self) -> str:
        return self.review("conflict_spec_review", prompts.CONFLICT_SPEC_REVIEW, "conflict-spec-review.md",
                           "verify", "conflict_resolve", phase_note=prompts.POST_MERGE_NOTE)

    def st_ci_fix(self) -> str:
        """CI is part of the verdict: a failing PR goes back to implementation, as a fresh round."""
        self.state["phase"] = "post-merge"
        self.state["attempts"].pop("implement", None)
        self.state.pop("reviewed_head", None)
        self.say("GitHub 上的检查失败，退回实现")
        return "implement"

    def st_push_updated(self) -> str:
        state = self.state
        self.drop_caches()
        if self.git("status", "--porcelain", "--untracked-files=all").stdout.strip():
            raise Fail("独立评审通过之后工作区又出现了未提交的改动。评审没有看过这些改动，拒绝推送；"
                       "用 git status 查看，排除后用 prforge resume --from verify 重新复验")
        head = self.git("rev-parse", "HEAD").stdout.strip()
        if state.get("reviewed_head") != head:
            raise Fail(f"当前提交 {head[:12]} 不是通过独立评审的那个提交"
                       f" {str(state.get('reviewed_head'))[:12]}，拒绝推送")
        if not self.cfg.delivery["push"]:
            return "mergeable"
        pushed = self.git("push", "--quiet", "origin", f"{head}:refs/heads/{state['code_branch']}", check=False)
        if pushed.code != 0:
            return self.retry("sync_main", f"推送被拒绝（禁止强制推送）：\n{pushed.out[-2000:]}")
        return "mergeable"

    def post_push_updated(self) -> None:
        if self.cfg.delivery["push"]:
            self.assert_pushed(self.state["code_branch"])

    def post_code_pr(self) -> None:
        if self.cfg.delivery["push"]:
            self.assert_pushed(self.state["code_branch"])

    def post_implement(self) -> None:
        """Everything the implementer did must be committed, so verification reviews one definite tree."""
        self.drop_caches()
        if self.git("status", "--porcelain", "--untracked-files=all").stdout.strip():
            raise Fail("实现结束后工作区仍有未提交的改动；验证无法针对一个确定的提交进行")
        self.scope_check()

    def change_diff(self) -> str:
        """What this branch adds relative to where it left the base."""
        base = self.git("merge-base", f"origin/{self.state['base']}", "HEAD").stdout.strip()
        return self.git("diff", "-U0", base, "HEAD").stdout

    def scope_check(self) -> None:
        """The change stays inside what the requirement and configuration allow, and carries no secrets."""
        change_id = self.state["change_id"]
        base = self.git("merge-base", f"origin/{self.state['base']}", "HEAD").stdout.strip()
        changed = [line.strip() for line in self.git("diff", "--name-only", "--no-renames", base, "HEAD").stdout.splitlines() if line.strip()]
        allowed = (target_files(self.report_text("requirement.md") or "", include_new=True)
                   + list(self.state.get("bootstrap_paths") or []))
        globs = [f"openspec/changes/{change_id}/**", f"openspec/changes/archive/*{change_id}/**",
                 f"openspec/designs/{change_id}*", "openspec/specs/**", *self.cfg.scope["allowed_paths"]]
        outside, refused = q.out_of_scope(changed, allowed, globs, self.cfg.scope["protected_paths"])
        secrets = q.sensitive_findings(q.added_line_texts(self.change_diff()))
        problems = []
        if refused:
            problems.append("改动了受保护的路径（CI 配置等，agent 不许碰）：\n- " + "\n- ".join(refused))
        if outside:
            problems.append("改动超出了需求和配置允许的范围。允许的是：需求“目标文件”里列出的文件、测试文件、"
                            f"本次 Change 的 OpenSpec 文档，以及配置里的 {[g for g in globs if not g.startswith('openspec')]}。越界的文件：\n- "
                            + "\n- ".join(outside) + "\n如果确实需要改它们：撤销这些改动，并把需要的路径写进需求的“目标文件”或配置的 scope.allowed_paths")
        if secrets:
            problems.append("改动里出现了疑似密钥或敏感信息，不会推送：\n- "
                            + "\n- ".join(f"{f['path']}:{f['line']}（{f['kind']}）{f['excerpt']}" for f in secrets[:12]))
        if problems:
            raise Retry("implement", "\n\n".join(problems))

    def st_mergeable(self) -> str:
        state = self.state
        if not self.cfg.delivery["push"]:
            state["result"] = {"mergeable": None, "note": "push = false，只做了本地提交", "branch": state.get("code_branch")}
            return "done"
        self.run_checks()
        self.run_coverage()
        if not self.github:
            return self.mergeable_locally()
        number = str(state["code_pr"]["number"])
        info = {}
        for _ in range(12):
            info = self.pr_state(int(number), "mergeable,mergeStateStatus,state,url")
            if info.get("mergeable") in ("MERGEABLE", "CONFLICTING"):
                break
            time.sleep(5)
        if info.get("mergeable") == "CONFLICTING":
            return self.retry("sync_main", "GitHub 报告代码 PR 与基线冲突")
        if info.get("mergeable") != "MERGEABLE":
            raise Fail(f"GitHub 一直无法确认 PR 是否可合并：{json.dumps(info, ensure_ascii=False)}")
        state["result"] = {
            "prUrl": info.get("url"), "mergeable": True, "mergeStateStatus": info.get("mergeStateStatus"),
            "baseBranch": state["base"], "branch": state["code_branch"],
            "specPrUrl": (state.get("spec_pr") or {}).get("url"), "merged": False,
        }
        if self.cfg.checks["wait_for_pr"]:
            checks = self.gh("pr", "checks", number, "--watch", check=False)
            if checks.code != 0:
                return self.retry("ci_fix", f"代码 PR {info.get('url')} 无冲突，但 GitHub 上的检查没有通过"
                                            f"（本地的检查和覆盖率已通过，请对照 CI 日志找差异）：\n{checks.out[-4000:]}")
        return "done"

    def mergeable_locally(self) -> str:
        """No host to ask: prove the branch merges into the base with a trial merge that touches nothing."""
        state = self.state
        self.git("fetch", "--quiet", "origin")
        trial = self.git("merge-tree", "--write-tree", "--name-only", f"origin/{state['base']}", "HEAD", check=False)
        if trial.code == 0:
            state["result"] = {"mergeable": True, "merged": False, "branch": state["code_branch"],
                               "baseBranch": state["base"], "repo": state["repo_spec"],
                               "specPrUrl": (state.get("spec_pr") or {}).get("url")}
            return "done"
        if trial.code == 1:
            return self.retry("sync_main", "试合并主干出现冲突：\n" + trial.out[-2000:])
        raise Fail(f"试合并主干失败（exit {trial.code}）：\n{trial.out[-2500:]}")

    def finish(self) -> None:
        state = self.state
        state["status"] = "done"
        state["stage"] = "done"
        state["finishedAt"] = datetime.now(timezone.utc).isoformat()
        self.save()
        self.reports.mkdir(parents=True, exist_ok=True)
        (self.reports / "result.json").write_text(json.dumps(state.get("result", {}), ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        result = state.get("result", {})
        self.say("=" * 60)
        if result.get("prUrl"):
            self.say(f"完成：代码 PR 已可合并（未合并）→ {result['prUrl']}")
            if result.get("mergeStateStatus") not in ("CLEAN", None):
                self.say(f"注意：GitHub 标记 mergeStateStatus={result['mergeStateStatus']}（可能仍在跑检查或等待评审）")
        elif result.get("mergeable"):
            self.say(f"完成：分支 {result['branch']} 已推送到 {result['repo']}，可干净并入 {result['baseBranch']}（未合并）")
            self.say(f"合并命令：git switch {result['baseBranch']} && git merge {result['branch']}")
        else:
            self.say(f"完成：改动已提交到本地分支 {result.get('branch')}（未推送）")


def execute(run: Run, start_from: str | None = None) -> int:
    state = run.state
    state["status"] = "running"
    state["reason"] = None
    if start_from:
        state["stage"] = start_from
        state["attempts"] = {}
        state["phase"] = "post-merge" if start_from in {"verify", "review", "conflict_resolve", "push_updated"} else state.get("phase", "initial")
    run.hops = 0
    while True:
        stage = state["stage"]
        state.setdefault("attempts", {})
        if (run.dir / "CANCEL").exists():
            state["status"] = "cancelled"
            state["reason"] = "调用方取消了这次运行"
            run.save()
            run.say("已取消")
            raise Cancelled()
        run.hops += 1
        if run.hops > MAX_HOPS:
            raise Fail(f"阶段之间来回跳转超过 {MAX_HOPS} 次而没有调用任何 agent，判定为循环（停在 {stage}）")
        handler = getattr(run, f"st_{stage}", None)
        if stage == "done":
            run.finish()
            return 0
        if stage not in STAGES or handler is None:
            raise Fail(f"未知的阶段：{stage}（合法阶段：{', '.join(sorted(STAGES))}）")
        run.save()
        run.say(f"▶ {stage}" + (f"（第 {state['attempts'].get(stage, 0) + 1} 次进入）" if state["attempts"].get(stage) else ""))
        try:
            pre = getattr(run, f"pre_{stage}", None)
            if pre:
                pre()
            nxt = handler()
            post = getattr(run, f"post_{stage}", None)
            if post:
                post()
            if nxt != "done" and nxt not in STAGES:
                raise Fail(f"阶段 {stage} 想跳到不存在的阶段 {nxt!r}；这是工具自身的缺陷")
        except Retry as exc:
            attempts = state["attempts"].get(exc.stage, 0) + 1
            state["attempts"][exc.stage] = attempts
            if attempts > run.limit(exc.stage):
                raise Fail(f"「{exc.stage}」被反复打回（{attempts} 次，上限 {run.limit(exc.stage)}），停止：\n{exc.reason}") from exc
            if exc.stage not in STAGES:
                raise Fail(f"想把工作打回到不存在的阶段 {exc.stage!r}；这是工具自身的缺陷") from exc
            state.setdefault("feedback", {})[exc.stage] = exc.reason
            state.setdefault("rejections", []).append({"stage": stage, "sent_back_to": exc.stage, "attempt": attempts,
                                                       "at": datetime.now(timezone.utc).isoformat(), "reason": exc.reason[:600]})
            run.say(f"↩ 打回 {exc.stage}（第 {attempts} 次）：{exc.reason[:800]}")
            if attempts <= run.limit(exc.stage):
                time.sleep(min(30 * attempts, RETRY_BACKOFF_MAX))
                run.say("  等待后继续")
            nxt = exc.stage
        state["stage"] = nxt
        run.save()


def change_size(run: Run) -> dict:
    """Files and lines this branch adds, read from git rather than from any report."""
    try:
        base = run.git("merge-base", f"origin/{run.state['base']}", "HEAD").stdout.strip()
        rows = [line.split("\t") for line in run.git("diff", "--numstat", base, "HEAD").stdout.splitlines() if line.strip()]
        return {"files_changed": len(rows),
                "lines_added": sum(int(r[0]) for r in rows if r[0].isdigit()),
                "lines_removed": sum(int(r[1]) for r in rows if r[1].isdigit())}
    except Exception:
        return {"files_changed": None, "lines_added": None, "lines_removed": None}


def stage_minutes(run: Run) -> dict:
    """Minutes each agent stage actually worked, from the event log."""
    events = run.dir / "events.jsonl"
    if not events.is_file():
        return {}
    spans: dict[str, list[float]] = {}
    open_since: dict[str, datetime] = {}
    for line in events.read_text(encoding="utf-8").splitlines():
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        message, at = event.get("message", ""), datetime.fromisoformat(event["at"])
        if message.startswith("调用 agent："):
            open_since[message.split("：", 1)[1].split("（")[0]] = at
        elif message.startswith("agent ") and "退出码" in message:
            stage = message.split()[1]
            if stage in open_since:
                spans.setdefault(stage, []).append((at - open_since.pop(stage)).total_seconds() / 60)
    return {stage: round(sum(values), 1) for stage, values in spans.items()}


def summarize(run: Run) -> dict:
    """What a caller needs to know about a run, without opening any file."""
    state = run.state
    rejections = state.get("rejections") or []
    return {
        "run_id": run.dir.name, "status": state.get("status"), "stage": state.get("stage"), "phase": state.get("phase"),
        "title": state.get("title"), "repo": state.get("repo_spec"), "branch": state.get("code_branch"),
        "change_id": state.get("change_id"), "result": state.get("result"), "reason": state.get("reason"),
        "rejections": len(rejections), "rejection_stages": sorted({r["sent_back_to"] for r in rejections}),
        "last_rejection": rejections[-1] if rejections else None,
        "coverage": (state.get("coverage") or {}).get("percent"), "advisories": {k: len(v) for k, v in (state.get("advisories") or {}).items()},
        "stage_minutes": stage_minutes(run), "task_kind": state.get("task_kind"), "estimated_size": state.get("estimated_size"),
        "model": (state.get("toolchain") or {}).get("model"), "run_dir": str(run.dir),
        "minutes": round(sum(stage_minutes(run).values()), 1),
    }


def run_and_record(run: Run, start_from: str | None = None, callback_url: str | None = None, quiet: bool = False) -> int:
    """Run to the end, then do everything that must happen afterwards exactly once:
    mark the outcome, write the ledger line, and call back the caller."""
    from . import ledger

    started = time.time()
    code = 1
    try:
        code = execute(run, start_from)
    except Cancelled:
        code = 130
    except (Fail, CmdError) as exc:
        code = failed(run, str(exc), quiet=quiet)
    except Exception as exc:  # a tool crash must still leave the run marked failed, not "running"
        import traceback

        code = failed(run, f"工具自身出错（{type(exc).__name__}: {exc}）\n{traceback.format_exc()[-2500:]}", quiet=quiet)
    summary = summarize(run)
    record = {
        "run_id": run.dir.name, "at": datetime.now(timezone.utc).isoformat(),
        "outcome": run.state.get("status"), "reason": (run.state.get("reason") or "")[:600],
        "failure_class": None if run.state.get("status") == "done" else ledger.failure_class(run.state.get("reason") or ""),
        "model": summary["model"] or run.cfg.agent["model"] or run.cfg.agent.get("api_model") or run.cfg.agent["preset"],
        "agent": run.cfg.agent["preset"], "repo": Path(str(run.state.get("repo_spec", "")).rstrip("/").removesuffix(".git")).name,
        "task_kind": run.state.get("task_kind"), "estimated_size": run.state.get("estimated_size"),
        "minutes": round((time.time() - started) / 60, 1), "stage_minutes": summary["stage_minutes"],
        "rejections": summary["rejections"], "rejection_stages": summary["rejection_stages"],
        "coverage": summary["coverage"], "change": change_size(run),
    }
    if start_from:
        record["resumed_from"] = start_from
    run.reports.mkdir(parents=True, exist_ok=True)
    (run.reports / "run-record.json").write_text(json.dumps(record, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    try:
        ledger.append(record)
    except OSError as exc:
        run.say(f"能力记录没有写进去：{exc}")
    if callback_url:
        post_callback(callback_url, summary)
    return code


def post_callback(url: str, summary: dict) -> None:
    """Tell the caller a run has ended. Best effort: the result is on disk regardless."""
    import urllib.request

    request = urllib.request.Request(url, data=json.dumps({"event": "run_finished", **summary}, ensure_ascii=False).encode(),
                                     headers={"Content-Type": "application/json"}, method="POST")
    try:
        with urllib.request.urlopen(request, timeout=15) as response:
            response.read()
    except Exception as exc:
        print(f"[{now()}] 回调失败（结果已保存在运行目录）：{url} → {type(exc).__name__}: {exc}", file=sys.stderr, flush=True)


def failed(run: Run, reason: str, quiet: bool = False) -> int:
    run.state["status"] = "failed"
    run.state["reason"] = reason
    run.save()
    if not quiet:
        print(f"\n[{now()}] ✗ 失败：{reason}\n\n运行目录：{run.dir}\n"
              f"排除问题后续跑：prforge resume {run.dir}", file=sys.stderr, flush=True)
    else:
        print(f"[{now()}] ✗ 失败：{reason[:800]}", flush=True)
    return 1
