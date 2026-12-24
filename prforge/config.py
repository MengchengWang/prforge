"""Configuration: a single TOML file, every key has a default."""
from __future__ import annotations

import tomllib
from pathlib import Path

from .quality import DEFAULT_PROTECTED

CONFIG_PATH = Path("~/.config/prforge/config.toml")
STATE_ROOT = Path("~/.local/state/prforge")

DEFAULTS: dict = {
    "agent": {
        # codex | claude | kimi | custom | api
        "preset": "codex",
        # Only for preset = custom. Placeholders: {workdir} {prompt_file} {model}
        "command": "",
        # Empty = the CLI's own default.
        "model": "",
        # Codex only: workspace-write blocks network, so dependency installs fail mid-run.
        "sandbox": "danger-full-access",
        "timeout_minutes": 60,
        # preset = api: talk to an OpenAI-compatible endpoint directly. The key is read from this
        # environment variable and never from the config file.
        "api_base_url": "",
        "api_model": "",
        "api_key_env": "PRFORGE_API_KEY",
        # openai (chat/completions) or anthropic (messages).
        "api_protocol": "openai",
        "api_max_turns": 200,
    },
    "delivery": {
        # Empty = the repository's default branch.
        "base_branch": "",
        # Squash-merge the spec PR before the code branch is cut. With false, the
        # code PR carries the spec commits and the spec PR stays open for the record.
        "merge_spec_pr": True,
        "push": True,
        "openspec_command": "npx -y @fission-ai/openspec@2.4.2",
        "openspec_init": True,
        "openspec_init_args": "--tools none --language zh --scope project --profile core --no-copilot-cloud",
    },
    "limits": {
        "design_reworks": 3,
        "implement_reworks": 3,
        "conflict_attempts": 2,
        "sync_rounds": 5,
        # Times a failing CI on the PR may send the work back to implementation.
        "ci_fixes": 2,
    },
    "git": {
        # Empty = the global git identity.
        "name": "",
        "email": "",
    },
    # New-code coverage gate. python: measure with coverage.py; command: coverage_command prints a
    # percentage; off: no gate. The threshold applies to lines this change adds, not to the whole repository.
    "quality": {
        "coverage_mode": "python",
        "coverage_threshold": 90.0,
        "coverage_command": "",
        # Empty = derived from checks.command (python -m … / pytest …).
        "test_command": "",
    },
    # What an agent may change beyond the files the requirement names. Test files are always allowed.
    "scope": {
        "allowed_paths": [],
        "protected_paths": list(DEFAULT_PROTECTED),
    },
    # Command run in the repo before anything is pushed, e.g. "make test".
    "checks": {
        "command": "",
        # Per-repo override keyed by repository name: {"my-repo": {"command": "make test"}}.
        "repos": {},
        # GitHub only: after the PR is mergeable, wait for its checks before declaring done.
        "wait_for_pr": True,
    },
}

TEMPLATE = """\
[agent]
# codex | claude | kimi | custom | api
preset = "codex"
# 留空用命令行自己的默认模型
model = ""
# codex 专用：workspace-write 会断网，依赖装不上；clone 目录里用 full access
sandbox = "danger-full-access"
timeout_minutes = 60

# preset = "api" 时直接调用 OpenAI 兼容的模型接口，不依赖任何命令行工具，例如：
# api_base_url = "https://open.bigmodel.cn/api/paas/v4"
# api_model = "glm-5.4"
# 密钥放在环境变量里（变量名如下），不要写进本文件：
# export PRFORGE_API_KEY=...
api_base_url = ""
api_model = ""
api_key_env = "PRFORGE_API_KEY"
# 报文格式：openai（/chat/completions）或 anthropic（/v1/messages）
api_protocol = "openai"

[delivery]
# 留空 = 仓库默认分支
base_branch = ""
# 规格文档单独提 PR 并自动 squash 合并，再从主干切代码分支
merge_spec_pr = true
# false = 只在本地提交和推送分支，不创建/合并 PR（走非 GitHub 远端时自动降级）
push = true
openspec_command = "npx -y @fission-ai/openspec@2.4.2"
openspec_init = true
openspec_init_args = "--tools none --language zh --scope project --profile core --no-copilot-cloud"

[limits]
design_reworks = 3
implement_reworks = 3
conflict_attempts = 2
sync_rounds = 5
# PR 上的 CI 失败时，最多退回实现几次
ci_fixes = 2

# 推送前在仓库里执行的检查命令，留空则只靠验证 agent 跑 tasks.md 里的测试
# 新增代码覆盖率门禁：python（用 coverage.py 实测）| command（自己给命令）| off（关闭）
[quality]
coverage_mode = "python"
coverage_threshold = 90
# coverage_mode = "command" 时：这条命令需要打印新增代码的覆盖率百分比
coverage_command = ""
# 在覆盖率统计下运行测试的命令；留空 = 从 checks.command 推导
test_command = ""

# agent 的改动范围：需求里列出的目标文件之外，还允许改这些路径（glob）。测试文件始终允许。
# 受保护的路径即使被列进允许范围也不许改。
[scope]
allowed_paths = []
protected_paths = [".github/**", ".gitlab-ci.yml", "Jenkinsfile", "prforge.toml"]

[checks]
command = ""
# GitHub 仓库：PR 可合并后，等它上面的检查跑完才算完成
wait_for_pr = true

# 个别仓库用不同的检查命令时，按仓库名覆盖，例如：
# [checks.repos."my-repo"]
# command = "make test"

# 提交身份，留空用 git 全局配置
[git]
name = ""
email = ""
"""


class Config:
    def __init__(self, raw: dict | None = None, path: Path | None = None):
        self.path = path
        self.raw = {section: dict(values) for section, values in DEFAULTS.items()}
        for section, values in (raw or {}).items():
            self.raw[section] = {**self.raw.get(section, {}), **values}

    @classmethod
    def load(cls, path: Path | None = None) -> "Config":
        path = path or CONFIG_PATH
        if not path.exists():
            return cls({}, None)
        with path.expanduser().open("rb") as handle:
            user = tomllib.load(handle)
        raw = {}
        for section, defaults in DEFAULTS.items():
            raw[section] = {**defaults, **user.get(section, {})}
        return cls(raw, path.expanduser())

    @property
    def agent(self) -> dict:
        return self.raw["agent"]

    @property
    def delivery(self) -> dict:
        return self.raw["delivery"]

    @property
    def limits(self) -> dict:
        return self.raw["limits"]

    @property
    def git(self) -> dict:
        return self.raw["git"]

    @property
    def quality(self) -> dict:
        return self.raw["quality"]

    @property
    def scope(self) -> dict:
        return self.raw["scope"]

    @property
    def checks(self) -> dict:
        return self.raw["checks"]

    def tools_dir(self) -> Path:
        return Path("~/.local/share/prforge/tools").expanduser()

    def check_command(self, repo_name: str) -> str:
        """The check command for one repository: its own entry, else the global one."""
        per_repo = self.checks["repos"].get(repo_name, {}) if isinstance(self.checks["repos"], dict) else {}
        return per_repo.get("command") or self.checks["command"]
