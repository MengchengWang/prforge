"""Built-in agent that talks to an OpenAI-compatible chat API directly.

This is what makes the backend truly pluggable: a model that no CLI on the
machine exposes (GLM, DeepSeek, a local server, ...) only needs an endpoint,
a model name and an API key in the environment. The loop is deliberately
small: the model gets a shell and a file writer, and success is still judged
by the pipeline from the files it was told to produce.
"""
from __future__ import annotations

import json
import os
import subprocess
import time
import urllib.error
import urllib.request
from pathlib import Path

SYSTEM_PROMPT = """你是一个编码 agent，在用户的代码仓库里独立完成一个阶段的工作。没有人会回答问题，不要提问或等待。

你有两个工具：
- shell：在仓库目录里执行一条 bash 命令，用来阅读代码、搜索、运行测试和 git 命令。
- write_file：把文本写入文件，用来写报告和修改文件（路径必须是仓库目录或报告目录内的绝对路径）。

工作方式：先读清楚任务指定的文件，再动手；每一步都用真实命令输出核实。完成或确认无法完成时，停止调用工具，用一段话说明结果。"""

TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "shell",
            "description": "在仓库目录里执行一条 bash 命令，返回标准输出和错误输出的末尾部分。",
            "parameters": {
                "type": "object",
                "properties": {"command": {"type": "string", "description": "要执行的 bash 命令"}},
                "required": ["command"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "write_file",
            "description": "把文本写入文件（覆盖已有内容）。只能写仓库目录或报告目录内的路径。",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "目标文件的绝对路径"},
                    "content": {"type": "string", "description": "完整的文件内容"},
                },
                "required": ["path", "content"],
            },
        },
    },
]

OUTPUT_LIMIT = 4000
SHELL_TIMEOUT = 900


class ApiError(Exception):
    pass



def execute_tool(name: str, args: dict, workdir: Path, reports: Path, cancel_check=None) -> str:
    if name == "shell":
        try:
            # Command output can hold arbitrary bytes (binary files, cut-off multibyte text); never let that kill the run.
            proc = subprocess.Popen(["bash", "-c", str(args.get("command", ""))], cwd=workdir, text=True,
                                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, errors="replace", start_new_session=True)
            cancelled = False
            while proc.poll() is None:
                if cancel_check and cancel_check():
                    cancelled = True
                    try:
                        os.killpg(proc.pid, 9)
                    except (ProcessLookupError, PermissionError):
                        pass
                    break
                time.sleep(0.5)
            out, err = proc.communicate(timeout=SHELL_TIMEOUT)
            if cancelled:
                return "运行已被取消，这条命令被终止"
            output = (out or "") + (err or "")
            return f"exit={proc.returncode}\n{output[-OUTPUT_LIMIT:]}"
        except subprocess.TimeoutExpired:
            return f"exit=124\n命令超过 {SHELL_TIMEOUT} 秒未结束"
    if name == "write_file":
        target = Path(str(args.get("path", ""))).resolve()
        allowed = (workdir.resolve(), reports.resolve())
        if not any(target == root or root in target.parents for root in allowed):
            return f"拒绝写入：{target} 不在仓库目录或报告目录内"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(str(args.get("content", "")), encoding="utf-8")
        return f"已写入 {target}（{len(str(args.get('content', '')))} 字符）"
    return f"未知工具：{name}"


def encode(protocol: str, model: str, messages: list[dict], max_tokens: int | None = None) -> tuple[str, dict, dict]:
    """Turn canonical messages into (path, headers, body) for one wire protocol.

    Canonical message: {"role": "system"|"user"|"assistant"|"tool", "content": str,
    "tool_calls": [{"id", "name", "arguments": dict}], "tool_call_id": str}.
    """
    if protocol == "anthropic":
        system = "\n\n".join(m["content"] for m in messages if m["role"] == "system")
        wire: list[dict] = []
        for m in messages:
            if m["role"] == "system":
                continue
            if m["role"] == "tool":
                block = {"type": "tool_result", "tool_call_id": m.get("tool_call_id", ""), "content": m["content"]}
                # Consecutive tool results share one user message, as the API expects.
                if wire and wire[-1]["role"] == "user" and isinstance(wire[-1]["content"], list) \
                        and wire[-1]["content"][0].get("type") == "tool_result":
                    wire[-1]["content"].append(block)
                else:
                    wire.append({"role": "user", "content": [block]})
                continue
            if m["role"] == "assistant" and m.get("tool_calls"):
                blocks = [{"type": "text", "text": m["content"]}] if m["content"] else []
                blocks += [{"type": "tool_use", "id": c["id"], "name": c["name"], "input": c["arguments"]}
                           for c in m["tool_calls"]]
                wire.append({"role": "assistant", "content": blocks})
                continue
            wire.append({"role": m["role"], "content": m["content"]})
        body = {"model": model, "max_tokens": max_tokens or 8192, "system": system, "messages": wire,
                "tools": [{"name": t["function"]["name"], "description": t["function"]["description"],
                           "input_schema": t["function"]["parameters"]} for t in TOOLS]}
        return "/v1/messages", {"x-api-key": "", "anthropic-version": "2023-06-01"}, body
    wire = []
    for m in messages:
        item = {"role": m["role"], "content": m["content"]}
        if m.get("tool_calls"):
            item["tool_calls"] = [{"id": c["id"], "type": "function",
                                   "function": {"name": c["name"], "arguments": json.dumps(c["arguments"], ensure_ascii=False)}}
                                  for c in m["tool_calls"]]
        if m["role"] == "tool":
            item["tool_call_id"] = m.get("tool_call_id", "")
        wire.append(item)
    return "/chat/completions", {"Authorization": ""}, {"model": model, "messages": wire, "tools": TOOLS,
                                                  **({"max_tokens": max_tokens} if max_tokens else {})}


def decode(protocol: str, data: dict) -> dict:
    """Normalize a response into {"content": str, "tool_calls": [{"id", "name", "arguments": dict}]}."""
    if protocol == "anthropic":
        content, calls = [], []
        for block in data.get("content") or []:
            if block.get("type") == "text":
                content.append(block.get("text") or "")
            elif block.get("type") == "tool_use":
                calls.append({"id": block.get("id", ""), "name": block.get("name", ""),
                              "arguments": block.get("input") or {}})
        return {"content": "\n".join(content), "tool_calls": calls}
    message = (data.get("choices") or [{}])[0].get("message") or {}
    calls = []
    for call in message.get("tool_calls") or []:
        function = call.get("function") or {}
        try:
            arguments = json.loads(function.get("arguments") or "{}")
        except json.JSONDecodeError:
            arguments = {}
        calls.append({"id": call.get("id", ""), "name": function.get("name", ""), "arguments": arguments})
    return {"content": message.get("content") or "", "tool_calls": calls}


def chat(base_url: str, api_key: str, model: str, messages: list[dict], timeout: float, protocol: str = "openai",
         max_tokens: int | None = None) -> dict:
    """One request to the endpoint. Split out so tests can drive the loop without a network."""
    path, headers, body = encode(protocol, model, messages, max_tokens)
    if protocol == "anthropic":
        headers["x-api-key"] = api_key
    else:
        headers["Authorization"] = f"Bearer {api_key}"
    request = urllib.request.Request(
        base_url.rstrip("/") + path, data=json.dumps(body).encode(),
        headers={"Content-Type": "application/json", **headers}, method="POST")
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return json.loads(response.read())
    except urllib.error.HTTPError as exc:
        raise ApiError(f"接口返回 {exc.code}：{exc.read().decode(errors='replace')[:1500]}") from exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise ApiError(f"接口请求失败：{exc}") from exc


def run_api_agent(agent_cfg: dict, prompt: str, *, workdir: Path, run_dir: Path, log_path: Path, echo,
                  call=chat, cancel_check=None) -> int:
    base_url = agent_cfg.get("api_base_url", "")
    model = agent_cfg.get("api_model", "")
    api_key = os.environ.get(agent_cfg.get("api_key_env", ""), "")
    log_path.parent.mkdir(parents=True, exist_ok=True)
    with log_path.open("w", encoding="utf-8") as log:
        def out(line: str) -> None:
            log.write(line + "\n")
            log.flush()

        if not (base_url and model):
            out("[prforge] preset = api 需要配置 api_base_url 和 api_model")
            return 2
        if not api_key:
            env = agent_cfg.get("api_key_env", "")
            out(f"[prforge] 环境变量 {env} 没有设置；密钥只从环境变量读取，不要写进配置文件")
            return 2

        reports = run_dir / "reports"
        reports.mkdir(parents=True, exist_ok=True)
        protocol = agent_cfg.get("api_protocol", "openai")
        messages: list[dict] = [{"role": "system", "content": SYSTEM_PROMPT}, {"role": "user", "content": prompt}]
        deadline = time.monotonic() + float(agent_cfg["timeout_minutes"]) * 60
        max_turns = int(agent_cfg.get("api_max_turns", 200))
        out(f"[prforge] model={model} base={base_url} protocol={protocol}")
        for turn in range(1, max_turns + 1):
            if cancel_check and cancel_check():
                out(f"[prforge] 运行被取消，停在第 {turn - 1} 轮之后")
                return 130
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                out(f"[prforge] 超时，已运行 {turn - 1} 轮")
                return 124
            try:
                data = call(base_url, api_key, model, messages, timeout=min(remaining, 900), protocol=protocol)
            except ApiError as exc:
                out(f"[prforge] 第 {turn} 轮接口错误：{exc}")
                return 1
            reply = decode(protocol, data)
            assistant = {"role": "assistant", "content": reply["content"]}
            if reply["tool_calls"]:
                assistant["tool_calls"] = reply["tool_calls"]
            messages.append(assistant)
            if assistant["content"].strip():
                out(f"\n[turn {turn}] {assistant['content'].strip()[:2000]}")
                echo(assistant["content"].strip()[:300])
            if not reply["tool_calls"]:
                return 0
            for tool_call in reply["tool_calls"]:
                arguments = tool_call["arguments"]
                name = tool_call["name"]
                out(f"  $ {name} {json.dumps(arguments, ensure_ascii=False)[:600]}")
                try:
                    result = execute_tool(name, arguments, workdir, reports, cancel_check)
                except Exception as exc:  # a broken tool call is something for the model to see, not a crash
                    result = f"工具执行出错：{type(exc).__name__}: {exc}"
                out("  " + result.strip()[:OUTPUT_LIMIT])
                echo(f"{name}: {str(arguments.get('command') or arguments.get('path') or '')[:200]}")
                messages.append({"role": "tool", "tool_call_id": tool_call["id"], "content": result[:OUTPUT_LIMIT]})
        out(f"[prforge] 超过最大轮数 {max_turns}")
        return 124
