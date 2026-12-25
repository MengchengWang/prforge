"""prforge as a function for a model to call: an MCP server over stdio.

One process owns every run it starts, so waiting costs nothing: `wait_run`
blocks on an event, not on polling, and no tokens are spent while it waits.
The protocol is JSON-RPC 2.0, one message per line, with no dependencies.
"""
from __future__ import annotations

import json
import sys
import threading
import time
import traceback
from pathlib import Path

from . import __version__, ledger
from .config import Config, STATE_ROOT
from .pipeline import Fail, Run, parse_issue, run_and_record, summarize
from .preflight import blocking_failures, render, run_preflight

PROTOCOL_VERSION = "2024-11-05"
WAIT_MAX_SECONDS = 3600

TOOLS = [
    {"name": "start_run", "description": "把一份足够具体、足够小的需求交给 prforge，它会在代码仓库里跑出可合并的分支或 PR，全程没有人工审批。立即返回 run_id，之后用 wait_run 取结果。可以同时提交多个，是否并行、并行多少由你判断：每个运行有自己的目录和仓库克隆，互不干扰。同一仓库的并行运行各自产出独立分支，合入顺序由你安排；后合入的那个在合入前需要重新同步主干。需求要写明目标、要改的文件、行为、验收示例和测试命令。",
     "inputSchema": {"type": "object", "required": ["requirement", "repo"], "properties": {
         "requirement": {"type": "string", "description": "需求正文（Markdown，第一行是标题）。需求文本不能改变仓库、分支、阈值等任何配置。"},
         "repo": {"type": "string", "description": "代码仓库：owner/name，或 git 地址、本地路径"},
         "base": {"type": "string", "description": "基线分支，留空用仓库默认分支"},
         "callback_url": {"type": "string", "description": "运行结束时把结果 POST 到这个地址"},
         "task_kind": {"type": "string", "description": "任务类型标签，例如 bugfix / feature / refactor"},
         "estimated_size": {"type": "string", "description": "预估规模：small / medium / large"}}}},
    {"name": "wait_run", "description": "阻塞到运行结束或超时，返回结果。等待期间不消耗 token。超时不会取消运行，可以再次调用继续等。提交之后可以先去做别的事，想取结果时再调用。传 run_ids 可以一次等几个运行，全部结束才返回。",
     "inputSchema": {"type": "object", "properties": {
         "run_id": {"type": "string", "description": "等这一个运行"},
         "run_ids": {"type": "array", "items": {"type": "string"}, "description": "等这几个运行，全部结束才返回"},
         "timeout_seconds": {"type": "integer", "description": "最长等待秒数，默认 600，最大 3600"}}}},
    {"name": "get_run", "description": "查看一次运行的当前状态：在哪个阶段、被打回几次和原因、结果。",
     "inputSchema": {"type": "object", "required": ["run_id"], "properties": {"run_id": {"type": "string"}}}},
    {"name": "list_runs", "description": "列出最近的运行。",
     "inputSchema": {"type": "object", "properties": {"limit": {"type": "integer", "description": "最多返回几条，默认 20"}}}},
    {"name": "resume_run", "description": "失败或取消后，从停下的阶段继续；也可以指定从某个阶段重新开始。",
     "inputSchema": {"type": "object", "required": ["run_id"], "properties": {
         "run_id": {"type": "string"},
         "from_stage": {"type": "string", "description": "强制从这个阶段重新开始，例如 implement / verify / design"},
         "callback_url": {"type": "string"}}}},
    {"name": "cancel_run", "description": "取消一次正在进行的运行。正在跑的 agent 会在数秒内被终止，之后可以 resume_run 从中断的阶段继续。",
     "inputSchema": {"type": "object", "required": ["run_id"], "properties": {"run_id": {"type": "string"}}}},
    {"name": "report_feedback", "description": "你看过交付结果后的裁决。这是服务学习能力边界最关键的信号：服务说完成不等于结果可采纳。",
     "inputSchema": {"type": "object", "required": ["run_id", "accepted"], "properties": {
         "run_id": {"type": "string"},
         "accepted": {"type": "boolean", "description": "结果是否可以采纳（合并）"},
         "note": {"type": "string", "description": "原因，退回时必填，会用于改进"}}}},
    {"name": "capability_report", "description": "这个服务擅长什么、不擅长什么：实测的成功率、耗时、失败原因原文，以及调用方的反馈。拆分任务之前先看它。",
     "inputSchema": {"type": "object", "properties": {"model": {"type": "string", "description": "只看某个模型的记录"}}}},
]


class Service:
    def __init__(self, cfg: Config | None = None, runs_root: Path | None = None, ledger_path: Path | None = None,
                 runner=None):
        self.cfg = cfg or Config.load()
        self.runs_root = runs_root or STATE_ROOT.expanduser() / "runs"
        self.live: dict[str, threading.Event] = {}
        self.threads: dict[str, threading.Thread] = {}
        # Where the ledger lives; tests point it somewhere else.
        self.ledger_file = ledger_path
        self.runner = runner or run_and_record

    # ---------------------------------------------------------------- runs
    def run_dir(self, run_id: str) -> Path:
        if "/" in run_id or run_id.startswith("."):
            raise Fail(f"run_id 不合法：{run_id}")
        path = self.runs_root / run_id
        if not (path / "state.json").is_file():
            raise Fail(f"没有这次运行：{run_id}")
        return path

    def load(self, run_id: str) -> Run:
        return Run(self.cfg, self.run_dir(run_id))

    def start(self, requirement: str, repo: str, base: str | None = None, callback_url: str | None = None,
              task_kind: str | None = None, estimated_size: str | None = None) -> dict:
        if not (requirement or "").strip():
            raise Fail("requirement 不能为空")
        if not (repo or "").strip():
            raise Fail("repo 不能为空")
        checks = run_preflight(self.cfg, repo, base, ping=True)
        bad = blocking_failures(checks)
        if bad:
            raise Fail("入口预检未通过，没有启动：" + render(checks))
        self.runs_root.mkdir(parents=True, exist_ok=True)
        import uuid
        from datetime import datetime

        name = repo.rstrip("/").removesuffix(".git").rsplit("/", 1)[-1] or "repo"
        title = next((line.lstrip("#").strip() for line in requirement.splitlines() if line.startswith("#")), "") or "requirement"
        run_dir = self.runs_root / f"{datetime.now():%Y%m%d-%H%M%S}-{uuid.uuid4().hex[:4]}-{name}"
        run_dir.mkdir()
        (run_dir / "requirement.md").write_text(requirement, encoding="utf-8")
        run = Run(self.cfg, run_dir)
        run.state.update({"repo_spec": repo, "issue_number": None, "requirement_file": str(run_dir / "requirement.md"),
                          "status": "running", "stage": "setup", "task_kind": task_kind, "estimated_size": estimated_size, "title": title})
        run.save()
        done = threading.Event()
        self.live[run_dir.name] = done

        def work() -> None:
            try:
                self.runner(run, callback_url=callback_url, quiet=True)
            finally:
                done.set()

        thread = threading.Thread(target=work, name=f"prforge-{run_dir.name}", daemon=True)
        self.threads[run_dir.name] = thread
        thread.start()
        return {"run_id": run_dir.name, "status": "running", "preflight": render(checks)}

    def wait(self, run_id: str | None = None, timeout_seconds: int | None = None, run_ids: list[str] | None = None) -> dict:
        ids = list(run_ids) if run_ids else [run_id]
        if not ids or any(not i for i in ids):
            raise Fail("需要 run_id，或者 run_ids")
        timeout = max(1, min(int(timeout_seconds or 600), WAIT_MAX_SECONDS))
        deadline = time.monotonic() + timeout
        summaries = []
        for i, name in enumerate(ids):
            left = max(0.0, deadline - time.monotonic())
            event = self.live.get(name)
            # A run owned by this process: block on its event. Leftover time goes to the runs after it.
            finished = event.wait(left) if event else self._watch(name, int(left))
            summary = summarize(self.load(name))
            summary["finished"] = bool(finished) or summary["status"] not in ("running", None)
            summaries.append(summary)
        if len(ids) == 1 and not run_ids:
            return summaries[0]
        return {"runs": summaries, "all_finished": all(s["finished"] for s in summaries)}

    def _watch(self, run_id: str, timeout: int) -> bool:
        """A run owned by another process: watch its state file, slowly. Used only when wait_run is called
        for a run this process did not start."""
        import time

        path = self.run_dir(run_id) / "state.json"
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if json.loads(path.read_text(encoding="utf-8")).get("status") not in ("running", None):
                return True
            time.sleep(2)
        return json.loads(path.read_text(encoding="utf-8")).get("status") not in ("running", None)

    def resume(self, run_id: str, from_stage: str | None = None, callback_url: str | None = None) -> dict:
        run = self.load(run_id)
        if run_id in self.live and self.threads[run_id].is_alive():
            raise Fail("这次运行还在进行中，不能续跑")
        (run.dir / "CANCEL").unlink(missing_ok=True)
        done = threading.Event()
        self.live[run_id] = done

        def work() -> None:
            try:
                self.runner(run, start_from=from_stage, callback_url=callback_url, quiet=True)
            finally:
                done.set()

        thread = threading.Thread(target=work, name=f"prforge-{run_id}", daemon=True)
        self.threads[run_id] = thread
        thread.start()
        return {"run_id": run_id, "status": "resuming", "from_stage": from_stage}

    def cancel(self, run_id: str) -> dict:
        run = self.load(run_id)
        alive = run_id in self.live and self.threads[run_id].is_alive()
        if not alive:
            return {"run_id": run_id, "status": run.state.get("status"), "note": "这次运行已经不在进行中"}
        (run.dir / "CANCEL").write_text("cancel requested", encoding="utf-8")
        return {"run_id": run_id, "status": "cancelling", "note": "正在跑的 agent 会在数秒内被终止"}

    def listing(self, limit: int = 20) -> list[dict]:
        rows = []
        for path in sorted(self.runs_root.iterdir(), reverse=True) if self.runs_root.is_dir() else []:
            if not (path / "state.json").is_file():
                continue
            try:
                s = summarize(Run(self.cfg, path))
            except Exception:
                continue
            rows.append({"run_id": path.name, "status": s["status"], "stage": s["stage"], "title": s["title"],
                         "rejections": s["rejections"], "minutes": round(sum(s["stage_minutes"].values()), 1),
                         "result": (s["result"] or {}).get("prUrl") or (s["result"] or {}).get("branch")})
            if len(rows) >= max(1, min(limit, 100)):
                break
        return rows

    def feedback(self, run_id: str, accepted: bool, note: str) -> dict:
        self.load(run_id)
        note = (note or "").strip()
        if not accepted and not note:
            raise Fail("退回时必须写原因，否则服务学不到东西")
        record = ledger.set_feedback(run_id, accepted, note, self.ledger_file)
        if record is None:
            raise Fail(f"能力记录里找不到这次运行：{run_id}")
        return {"run_id": run_id, "recorded": True, "accepted": accepted}

    def report(self, model: str | None = None) -> str:
        return ledger.report(model, ledger.load(self.ledger_file))

    # ---------------------------------------------------------------- dispatch
    def call(self, name: str, arguments: dict):
        a = arguments or {}
        if name == "start_run":
            return self.start(a["requirement"], a["repo"], a.get("base"), a.get("callback_url"),
                              a.get("task_kind"), a.get("estimated_size"))
        if name == "wait_run":
            if bool(a.get("run_id")) == bool(a.get("run_ids")):
                raise Fail("run_id 和 run_ids 二选一")
            return self.wait(a.get("run_id"), a.get("timeout_seconds"), a.get("run_ids"))
        if name == "get_run":
            return summarize(self.load(a["run_id"]))
        if name == "list_runs":
            return self.listing(a.get("limit", 20))
        if name == "resume_run":
            return self.resume(a["run_id"], a.get("from_stage"), a.get("callback_url"))
        if name == "cancel_run":
            return self.cancel(a["run_id"])
        if name == "report_feedback":
            return self.feedback(a["run_id"], bool(a["accepted"]), a.get("note", ""))
        if name == "capability_report":
            return self.report(a.get("model"))
        raise Fail(f"未知的工具：{name}")


INSTRUCTIONS = """prforge 是一条斩杀线：一个任务足够具体、足够小，就可以直接交给它，它会跑出一个可合并的分支或 PR，没有人工审批。
调用前看 capability_report，用它判断手头的任务在不在斩杀线以内；不在的就先拆成更小、更具体、不需要再做决定的子任务。

用法：
- start_run 立即返回。之后可以 wait_run 阻塞等结果，也可以先做别的事、回头再等，或者给 callback_url。
- 是否并行、并行多少由你判断，服务对并行是安全的。同一仓库的并行运行各自产出独立分支，合入顺序由你安排。
- 失败时读 reason 和 last_rejection：多半是需求还不够具体，或者任务其实比看上去大。看过结果后用 report_feedback 给出裁决。"""


def serve(service: Service | None = None, out=None) -> None:
    """The stdio loop. Anything that is not a protocol message never reaches stdout: an MCP client parses every line."""
    service = service or Service()
    # stdout belongs to the protocol, one JSON message per line. A run's progress output would corrupt
    # it, so from here on anything that prints without saying where goes to stderr.
    original_stdout = sys.stdout
    out = out or original_stdout
    sys.stdout = sys.stderr
    write_lock = threading.Lock()

    def send(message: dict) -> None:
        with write_lock:
            out.write(json.dumps(message, ensure_ascii=False) + "\n")
            out.flush()

    def result(request_id, value) -> None:
        send({"jsonrpc": "2.0", "id": request_id, "result": value})

    def error(request_id, code: int, message: str, data=None) -> None:
        body = {"code": code, "message": message}
        if data is not None:
            body["data"] = data
        send({"jsonrpc": "2.0", "id": request_id, "error": body})

    try:
        _loop(sys.stdin, send, result, error, service)
    finally:
        sys.stdout = original_stdout


def _loop(stream, send, result, error, service) -> None:
    for line in stream:
        line = line.strip()
        if not line:
            continue
        try:
            request = json.loads(line)
        except json.JSONDecodeError:
            error(None, -32700, "Parse error")
            continue
        method, request_id = request.get("method"), request.get("id")
        if method == "initialize":
            result(request_id, {"protocolVersion": request.get("params", {}).get("protocolVersion") or PROTOCOL_VERSION,
                                "capabilities": {"tools": {}}, "serverInfo": {"name": "prforge", "version": __version__},
                                "instructions": INSTRUCTIONS})
        elif method == "ping":
            result(request_id, {})
        elif method == "tools/list":
            result(request_id, {"tools": TOOLS})
        elif method == "tools/call":
            params = request.get("params") or {}
            try:
                value = service.call(params.get("name"), params.get("arguments") or {})
                result(request_id, {"content": [{"type": "text", "text": value if isinstance(value, str)
                                                 else json.dumps(value, ensure_ascii=False, indent=1)}], "isError": False})
            except Fail as exc:
                # A refusal is an answer, not a protocol error: the model must see the reason and can act on it.
                result(request_id, {"content": [{"type": "text", "text": f"没有执行：{exc}"}], "isError": True})
            except Exception as exc:
                error(request_id, -32603, f"工具出错：{type(exc).__name__}: {exc}", traceback.format_exc()[-1500:])
        elif request_id is None:
            continue  # a notification (initialized, cancelled, …): nothing to answer
        else:
            error(request_id, -32601, f"Method not found: {method}")
