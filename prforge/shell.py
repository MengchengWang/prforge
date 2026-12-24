"""Thin wrappers around subprocess so every command has the same error shape."""
from __future__ import annotations

import os
import shlex
import signal
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path


class CmdError(Exception):
    """A command exited non-zero. ``output`` holds the tail of stdout+stderr."""

    def __init__(self, command: str, code: int, output: str):
        self.command = command
        self.code = code
        self.output = output[-4000:]
        super().__init__(f"{command}（exit {code}）：{self.output[-1500:]}")


@dataclass
class Result:
    command: str
    code: int
    stdout: str
    stderr: str

    @property
    def out(self) -> str:
        return "\n".join(part for part in (self.stdout.strip(), self.stderr.strip()) if part)


def run(args: list[str], cwd: Path | None = None, check: bool = True, timeout: float | None = None,
        input_text: str | None = None, env: dict | None = None) -> Result:
    command = shlex.join([str(a) for a in args])
    try:
        proc = subprocess.run(
            [str(a) for a in args], cwd=str(cwd) if cwd else None, text=True, capture_output=True,
            timeout=timeout, input=input_text,
            env={**os.environ, **env} if env else None,
        )
    except subprocess.TimeoutExpired:
        raise CmdError(command, 124, f"超时（{timeout}s）")
    except FileNotFoundError as exc:
        raise CmdError(command, 127, f"找不到命令：{exc}")
    result = Result(command, proc.returncode, proc.stdout, proc.stderr)
    if check and result.code != 0:
        raise CmdError(command, result.code, result.out)
    return result


def shell(script: str, cwd: Path | None = None, check: bool = True, timeout: float | None = None) -> Result:
    return run(["bash", "-c", script], cwd=cwd, check=check, timeout=timeout)


def stream(script: str, cwd: Path, log_path: Path, echo, timeout: float) -> int:
    """Run a shell script, teeing its output into a log file and ``echo(line)``.

    Returns the exit code. The whole process group is killed on timeout so the
    agent's child processes do not outlive it.
    """
    log_path.parent.mkdir(parents=True, exist_ok=True)
    with log_path.open("w", encoding="utf-8") as log:
        proc = subprocess.Popen(
            ["bash", "-c", script], cwd=str(cwd), text=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            start_new_session=True,
        )
        start = time.monotonic()
        killed = False
        assert proc.stdout is not None
        try:
            for line in proc.stdout:
                log.write(line)
                log.flush()
                echo(line.rstrip("\n"))
                if time.monotonic() - start > timeout:
                    killed = True
                    os.killpg(proc.pid, signal.SIGKILL)
                    break
        finally:
            if proc.poll() is None and not killed:
                os.killpg(proc.pid, signal.SIGKILL)
            proc.wait()
        if killed:
            log.write(f"\n[prforge] 超时（{int(timeout // 60)} 分钟），已终止\n")
            return 124
        return proc.returncode
