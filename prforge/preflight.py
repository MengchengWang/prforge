"""Entry preflight: fail cheaply, before any agent runs.

Every check reports one of four outcomes and never silently upgrades an
"unknown" to a pass. Nothing here starts an agent, writes to a repository or
prints a credential; the only network traffic is a reachability probe and,
for the direct-API backend, a one-line ping so a dead model surfaces now
rather than forty minutes in.
"""
from __future__ import annotations

import os
import shlex
import shutil
from dataclasses import dataclass

from .config import Config
from .shell import run

PASS, SKIP, FAIL, UNKNOWN = "pass", "not_applicable", "fail", "unknown"
LABELS = {PASS: "通过", SKIP: "不适用", FAIL: "不满足", UNKNOWN: "不确定"}


@dataclass
class Check:
    name: str
    status: str
    evidence: str
    blocking: bool = True
    affects: str = ""


def _which(command: str) -> bool:
    return shutil.which(command) is not None


def _first_word(command: str) -> str:
    try:
        parts = shlex.split(command)
    except ValueError:
        parts = command.split()
    return parts[0] if parts else ""


def run_preflight(cfg: Config, repo_spec: str | None, base: str | None = None, ping: bool = True) -> list[Check]:
    checks: list[Check] = []
    agent = cfg.agent
    preset = agent["preset"]

    if preset == "api":
        checks.append(Check("模型接口地址和模型名已配置",
                            PASS if agent["api_base_url"] and agent["api_model"] else FAIL,
                            f"api_base_url={agent['api_base_url'] or '未填'} api_model={agent['api_model'] or '未填'}",
                            affects="所有 agent 阶段"))
        key = os.environ.get(agent["api_key_env"], "")
        checks.append(Check(f"环境变量 {agent['api_key_env']} 已设置", PASS if key else FAIL,
                            "已设置" if key else "未设置（密钥只从环境变量读取）", affects="所有 agent 阶段"))
        if ping and key and agent["api_base_url"] and agent["api_model"]:
            checks.append(_ping(cfg))
    elif preset in ("codex", "claude", "kimi"):
        checks.append(Check(f"命令行 {preset} 可用", PASS if _which(preset) else FAIL,
                            f"which {preset} → {'找到' if _which(preset) else '未找到'}", affects="所有 agent 阶段"))
        checks.append(Check("模型能否调通", UNKNOWN,
                            "命令行工具只能启动后才知道；第一次调用 agent 时才会暴露模型或鉴权问题",
                            blocking=False, affects="所有 agent 阶段"))
    elif preset == "custom":
        checks.append(Check("自定义 agent 命令已填写", PASS if agent["command"].strip() else FAIL,
                            agent["command"][:80] or "未填写", affects="所有 agent 阶段"))
        checks.append(Check("自定义 agent 命令能否运行", UNKNOWN, "工具无法替你判断自定义命令",
                            blocking=False, affects="所有 agent 阶段"))
    else:
        checks.append(Check("agent preset 合法", FAIL, f"未知的 preset：{preset}"))

    email = cfg.git["email"] or run(["git", "config", "--get", "user.email"], check=False).stdout.strip()
    checks.append(Check("git 提交身份", PASS if email else FAIL,
                        "来自配置" if cfg.git["email"] else (f"git 全局配置：{email[:3]}…" if email else "git 没有配置 user.email"),
                        affects="规格提交及之后"))

    if repo_spec:
        slug = _slug(repo_spec)
        if slug:
            auth = run(["gh", "auth", "status"], check=False, timeout=60)
            checks.append(Check("gh 已安装并登录", PASS if auth.code == 0 else FAIL,
                                f"gh auth status 退出码 {auth.code}", affects="克隆、PR"))
            view = run(["gh", "repo", "view", slug, "--json", "nameWithOwner,defaultBranchName"], check=False, timeout=60)
            checks.append(Check("仓库可访问", PASS if view.code == 0 else FAIL,
                                f"gh repo view {slug} 退出码 {view.code}" + ("" if view.code else f"：{view.stderr.strip()[-200:]}"),
                                affects="克隆"))
        else:
            remote = run(["git", "ls-remote", "--heads", repo_spec], check=False, timeout=120)
            checks.append(Check("仓库可访问", PASS if remote.code == 0 else FAIL,
                                f"git ls-remote 退出码 {remote.code}" + ("" if remote.code else f"：{remote.stderr.strip()[-200:]}"),
                                affects="克隆"))
        if base:
            if slug:
                has = view.code == 0 and f'"defaultBranchName":"{base}"' in view.stdout.replace(" ", "")
                heads = run(["gh", "api", f"repos/{slug}/branches/{base}", "--silent"], check=False, timeout=60)
                ok = has or heads.code == 0
            else:
                ok = remote.code == 0 and f"refs/heads/{base}" in remote.stdout
            checks.append(Check(f"基线分支 {base} 存在", PASS if ok else FAIL,
                                "远端有这个分支" if ok else "远端没有这个分支", affects="克隆及之后"))

    version = run(["bash", "-c", f"{cfg.delivery['openspec_command']} --version"], check=False, timeout=600)
    checks.append(Check("OpenSpec 命令行可用", PASS if version.code == 0 else FAIL,
                        f"退出码 {version.code} {version.out.strip()[-120:]}", affects="需求定型之后"))

    command = cfg.check_command(_repo_name(repo_spec)) if repo_spec else ""
    if not command:
        checks.append(Check("检查命令", SKIP, "没有配置检查命令，只靠验证 agent 跑 tasks.md 里的测试"))
    else:
        program = _first_word(command)
        found = _which(program)
        checks.append(Check("检查命令里的程序存在", PASS if found else FAIL,
                            f"{command} → {program} {'找到' if found else '未找到'}；命令本身能否跑通要到失败时用基线对照确认",
                            affects="检查阶段"))
    quality = cfg.quality
    if quality["coverage_mode"] == "off":
        checks.append(Check("覆盖率门禁", SKIP, "coverage_mode = off，关闭了覆盖率门禁", affects="覆盖率阶段"))
    elif quality["coverage_mode"] == "command":
        checks.append(Check("覆盖率命令已填写", PASS if quality["coverage_command"] else FAIL,
                            quality["coverage_command"][:80] or "未填写", affects="覆盖率阶段"))
    else:
        from . import quality as q

        tool = q.ensure_coverage(cfg.tools_dir(), download=True)
        checks.append(Check("覆盖率工具 coverage 可用", PASS if tool["ok"] else FAIL,
                            (tool["message"] + f"（sha256 {tool['sha256'][:12]}）" if tool["ok"] else tool["message"])[:200],
                            affects="覆盖率阶段"))
        command = quality["test_command"] or q.derive_test_command(command)
        if command:
            checks.append(Check("能在覆盖率统计下运行测试", PASS, command[:160], affects="覆盖率阶段"))
        else:
            checks.append(Check("能在覆盖率统计下运行测试", FAIL,
                                "无法从检查命令推导（它不是 python -m … 或 pytest …）。"
                                "请配置 quality.test_command，例如 python3 -m coverage run --branch --source=. -m pytest",
                                affects="覆盖率阶段"))
    return checks


def _ping(cfg: Config) -> Check:
    from .api_agent import ApiError, chat

    try:
        data = chat(cfg.agent["api_base_url"], os.environ[cfg.agent["api_key_env"]], cfg.agent["api_model"],
                    [{"role": "user", "content": "只回复 OK"}], timeout=60, protocol=cfg.agent["api_protocol"],
                    max_tokens=8)
    except ApiError as exc:
        return Check("模型接口可以调通", FAIL, str(exc)[:300], affects="所有 agent 阶段")
    except Exception as exc:  # the ping must never be the thing that breaks a run
        return Check("模型接口可以调通", UNKNOWN, f"探测出错：{type(exc).__name__}: {exc}"[:300], affects="所有 agent 阶段")
    return Check("模型接口可以调通", PASS, f"model={cfg.agent['api_model']} 有响应", affects="所有 agent 阶段")


def _slug(repo_spec: str) -> str | None:
    import re

    match = re.fullmatch(r"[\w.-]+/[\w.-]+", repo_spec)
    if match:
        return repo_spec
    match = re.search(r"github\.com[:/]([\w.-]+/[\w.-]+?)(?:\.git)?/?$", repo_spec)
    return match.group(1) if match else None


def _repo_name(repo_spec: str | None) -> str:
    return (repo_spec or "").rstrip("/").removesuffix(".git").rsplit("/", 1)[-1]


def blocking_failures(checks: list[Check]) -> list[Check]:
    return [c for c in checks if c.blocking and c.status == FAIL]


def render(checks: list[Check]) -> str:
    lines = ["# 入口预检", "", "| 检查项 | 结论 | 证据 | 影响阶段 |", "|---|---|---|---|"]
    lines += [f"| {c.name} | {LABELS[c.status]} | {c.evidence.replace('|', '/')} | {c.affects} |" for c in checks]
    unknown = [c for c in checks if c.status == UNKNOWN]
    if unknown:
        lines += ["", "“不确定”的项不是通过：关键条件要在执行前补证；这些是非关键项，风险见证据一栏。"]
    lines += ["", "预检是此刻的快照：不证明任务可实现，也不保证环境一直可用。"]
    return "\n".join(lines) + "\n"
