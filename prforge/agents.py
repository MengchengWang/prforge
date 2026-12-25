"""Pluggable coding-agent backends.

Every preset is a shell command template. The prompt is always written to a
file and handed over via ``{prompt_file}``, so an agent that cannot read stdin
still works. Success is judged by the caller from the exit code and the files
the agent was told to produce, never from its chat output.
"""
from __future__ import annotations

import shlex
from dataclasses import dataclass
from pathlib import Path

from .shell import stream

MODEL_FLAGS = {"codex": "-m", "claude": "--model", "kimi": "-m"}

PRESETS = {
    "codex": "codex exec --sandbox {sandbox} --cd {workdir} --color never{model} - < {prompt_file}",
    "claude": "claude -p --dangerously-skip-permissions{model} < {prompt_file}",
    "kimi": 'kimi --auto{model} -p "$(cat {prompt_file})"',
}


@dataclass
class AgentResult:
    code: int
    log_path: Path


class UnknownPreset(ValueError):
    pass


def build_command(preset: str, custom: str, model: str, sandbox: str) -> str:
    if preset == "custom":
        if not custom.strip():
            raise UnknownPreset("preset = custom 需要 agent.command")
        return custom
    if preset not in PRESETS:
        raise UnknownPreset(f"未知 agent preset：{preset}（可选 {' / '.join([*PRESETS, 'custom'])}）")
    flag = MODEL_FLAGS.get(preset, "-m")
    return PRESETS[preset].format(sandbox=shlex.quote(sandbox), model=f" {flag} {shlex.quote(model)}" if model else "",
                                  workdir="{workdir}", prompt_file="{prompt_file}")


def run_agent(agent_cfg: dict, prompt: str, *, workdir: Path, run_dir: Path, stage: str, echo, cancel_check=None) -> AgentResult:
    (run_dir / "prompts").mkdir(parents=True, exist_ok=True)
    (run_dir / "prompts" / f"{stage}.md").write_text(prompt, encoding="utf-8")
    log_path = run_dir / "logs" / f"{stage}.log"
    if agent_cfg["preset"] == "api":
        from .api_agent import run_api_agent

        code = run_api_agent(agent_cfg, prompt, workdir=workdir, run_dir=run_dir, log_path=log_path, echo=echo,
                             cancel_check=cancel_check)
        return AgentResult(code, log_path)
    command = build_command(agent_cfg["preset"], agent_cfg["command"], agent_cfg["model"], agent_cfg["sandbox"])
    prompt_file = run_dir / "prompts" / f"{stage}.md"
    script = command.format(workdir=shlex.quote(str(workdir)), prompt_file=shlex.quote(str(prompt_file)))
    code = stream(script, cwd=workdir, log_path=log_path, echo=echo,
                  timeout=float(agent_cfg["timeout_minutes"]) * 60, cancel_check=cancel_check)
    return AgentResult(code, log_path)
