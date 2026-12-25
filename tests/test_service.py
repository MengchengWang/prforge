import io
import json
import os
import subprocess
import sys
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory

from prforge import ledger, service
from prforge.config import Config
from prforge.pipeline import Fail, Run, run_and_record
from prforge.service import INSTRUCTIONS, TOOLS, Service, serve


def temp_ledger(func):
    def wrapped(self, *args, **kwargs):
        with TemporaryDirectory() as tmp:
            self.ledger_path = Path(tmp) / "ledger.jsonl"
            return func(self, *args, **kwargs)
    return wrapped


def record(run_id, outcome="done", model="m1", size="small", minutes=10.0, reason="", **extra):
    row = {"run_id": run_id, "outcome": outcome, "model": model, "estimated_size": size, "minutes": minutes,
           "reason": reason, "failure_class": None if outcome == "done" else ledger.failure_class(reason),
           "rejections": 0, "rejection_stages": [], "stage_minutes": {}, "coverage": None,
           "change": {"files_changed": 1, "lines_added": 10, "lines_removed": 0}, "task_kind": "feature"}
    row.update(extra)
    return row


class LedgerTests(unittest.TestCase):
    def test_failure_classes(self):
        self.assertEqual(ledger.failure_class("「design」被反复打回（3 次）"), "rework_exhausted")
        self.assertEqual(ledger.failure_class("新增代码覆盖率 70.0%，低于要求的 90%"), "coverage")
        self.assertEqual(ledger.failure_class("改动里出现了疑似密钥或敏感信息"), "scope_or_secret")
        self.assertEqual(ledger.failure_class("与最新基线冲突"), "conflict")
        self.assertEqual(ledger.failure_class("设计 agent 失败：agent 的运行环境有问题"), "environment")
        self.assertEqual(ledger.failure_class("说不清的原因"), "other")

    def test_round_trip_and_feedback(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "ledger.jsonl"
            ledger.append(record("a", outcome="failed", reason="说不清"), path)
            ledger.append(record("b"), path)
            self.assertEqual([r["run_id"] for r in ledger.load(path)], ["a", "b"])
            changed = ledger.set_feedback("a", False, "范围理解错了", path)
            self.assertEqual(changed["feedback"]["accepted"], False)
            self.assertEqual(ledger.load(path)[1].get("feedback"), None)
            self.assertIsNone(ledger.set_feedback("zzz", True, "", path))

    def test_report_counts_and_quotes_reasons(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "ledger.jsonl"
            for i in range(6):
                ledger.append(record(f"r{i}", minutes=float(i), model="glm"), path)
            ledger.append(record("f1", outcome="failed", model="glm", reason="新增代码覆盖率 70.0%，低于要求的 90%"), path)
            ledger.set_feedback("r0", False, "边界情况没处理", path)
            text = ledger.report(None, ledger.load(path))
        self.assertIn("| glm / small |", text)
        self.assertIn("6", text)
        self.assertIn("86%", text)  # 6 of 7 finished
        self.assertIn("**coverage**", text)
        self.assertIn("低于要求的 90%", text)
        self.assertIn("退回 1 次", text)
        self.assertIn("边界情况没处理", text)

    def test_report_is_labelled_as_a_prior_when_data_is_thin(self):
        text = ledger.report(None, [])
        self.assertIn("不是实测", text)
        self.assertIn("BASELINE" if False else "拆分规则", text)
        thick = ledger.report(None, [record(f"r{i}") for i in range(6)])
        self.assertNotIn("先验", thick)

    def test_the_default_ledger_is_under_the_state_root(self):
        self.assertEqual(ledger.LEDGER.parent.name, "prforge")


class FakeRunner:
    """Stands in for the pipeline: marks the run done (or failed) when started."""

    def __init__(self, outcome="done"):
        self.outcome = outcome
        self.calls = []

    def __call__(self, run, start_from=None, callback_url=None, quiet=False):
        self.calls.append({"run": run.dir.name, "from": start_from, "callback": callback_url})
        time.sleep(0.05)
        run.state.update({"status": self.outcome, "stage": "done" if self.outcome == "done" else "design",
                          "reason": None if self.outcome == "done" else "「design」被反复打回（2 次）"})
        run.save()
        return 0 if self.outcome == "done" else 1


class ServiceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        root = Path(self.tmp.name)
        self.ledger_path = root / "ledger.jsonl"
        self.runner = FakeRunner()
        self.svc = Service(Config.load(Path("/nonexistent/x.toml")), runs_root=root / "runs",
                           ledger_path=self.ledger_path, runner=self.runner)
        self.original_preflight = service.run_preflight
        service.run_preflight = lambda cfg, repo, base=None, ping=True: [
            service.__dict__ and __import__("prforge.preflight", fromlist=["Check"]).Check("git 提交身份", "pass", "ok")]

    def tearDown(self):
        for thread in self.svc.threads.values():
            thread.join(5)
        service.run_preflight = self.original_preflight
        self.tmp.cleanup()

    def start(self, **extra):
        return self.svc.start("# 给计算器加乘法\n\n在 src/calc.py 新增 multiply。", "/tmp/repo.git", **extra)

    def test_start_returns_at_once_and_wait_blocks_until_done(self):
        started = self.start(task_kind="feature", estimated_size="small", callback_url="http://127.0.0.1:9/cb")
        self.assertEqual(started["status"], "running")
        result = self.svc.wait(started["run_id"], timeout_seconds=10)
        self.assertTrue(result["finished"])
        self.assertEqual(result["status"], "done")
        self.assertEqual(result["title"], "给计算器加乘法")
        self.assertEqual(result["task_kind"], "feature")
        self.assertEqual(self.runner.calls[0]["callback"], "http://127.0.0.1:9/cb")

    def test_wait_times_out_without_cancelling(self):
        class Slow(FakeRunner):
            def __call__(self, run, **kw):
                time.sleep(1.0)
                return super().__call__(run, **kw)
        self.svc.runner = Slow()
        started = self.start()
        result = self.svc.wait(started["run_id"], timeout_seconds=1)
        self.assertFalse(result["finished"])
        self.assertNotEqual(result["status"], "cancelled")

    def test_empty_requirement_or_repo_is_refused(self):
        with self.assertRaises(Fail):
            self.svc.start("", "/tmp/repo.git")
        with self.assertRaises(Fail):
            self.svc.start("# x", "")

    def test_failed_preflight_starts_nothing(self):
        from prforge.preflight import Check
        service.run_preflight = lambda cfg, repo, base=None, ping=True: [Check("gh 已登录", "fail", "未登录")]
        with self.assertRaises(Fail) as caught:
            self.start()
        self.assertIn("gh 已登录", str(caught.exception))
        self.assertEqual(self.runner.calls, [])

    def test_cancel_and_resume(self):
        class Hanging(FakeRunner):
            def __call__(self, run, **kw):
                for _ in range(200):
                    if (run.dir / "CANCEL").exists():
                        run.state.update({"status": "cancelled", "stage": "design", "reason": "取消"})
                        run.save()
                        return 130
                    time.sleep(0.02)
                return 1
        self.svc.runner = Hanging()
        run_id = self.start()["run_id"]
        self.assertEqual(json.loads((self.svc.run_dir(run_id) / "state.json").read_text(encoding="utf-8"))["status"], "running")
        with self.assertRaises(Fail):
            self.svc.resume(run_id)  # still running
        answer = self.svc.cancel(run_id)
        self.assertEqual(answer["status"], "cancelling")
        self.assertTrue(self.svc.wait(run_id, 10)["finished"])
        self.assertEqual(self.svc.cancel(run_id)["status"], "cancelled")
        # A cancelled run can be picked up again; the cancel marker must not stop it a second time.
        self.svc.runner = FakeRunner()
        self.assertEqual(self.svc.resume(run_id, from_stage="design")["status"], "resuming")
        self.assertEqual(self.svc.wait(run_id, 10)["status"], "done")
        self.assertEqual(self.svc.runner.calls[-1]["from"], "design")
        with_url = self.svc.start("# 标题", repo="https://github.com/a/b.git")
        self.assertTrue(with_url["run_id"].endswith("-b"))

    def test_feedback_needs_a_reason_when_rejecting(self):
        run_id = self.start()["run_id"]
        self.svc.wait(run_id, 10)
        with self.assertRaises(Fail):  # no ledger line yet: the stand-in runner writes none
            self.svc.feedback(run_id, False, "结果不对")
        ledger.append(record(run_id), self.ledger_path)
        with self.assertRaises(Fail):
            self.svc.feedback(run_id, False, "")
        self.assertTrue(self.svc.feedback(run_id, False, "结果不对")["recorded"])

    def test_unknown_run_tool_and_path_tricks_are_refused(self):
        with self.assertRaises(Fail):
            self.svc.call("get_run", {"run_id": "nope"})
        with self.assertRaises(Fail):
            self.svc.call("get_run", {"run_id": "../../etc"})
        with self.assertRaises(Fail):
            self.svc.call("explode", {})

    def test_several_runs_start_in_parallel_and_can_be_waited_for_together(self):
        class Slow(FakeRunner):
            def __call__(self, run, **kw):
                time.sleep(0.3)
                return super().__call__(run, **kw)
        self.svc.runner = Slow()
        started = [self.start() for _ in range(3)]
        self.assertEqual(len({s["run_id"] for s in started}), 3)
        self.assertTrue(all(self.svc.threads[s["run_id"]].is_alive() for s in started))  # really concurrent
        answer = self.svc.wait(run_ids=[s["run_id"] for s in started], timeout_seconds=10)
        self.assertTrue(answer["all_finished"])
        self.assertEqual([r["status"] for r in answer["runs"]], ["done"] * 3)
        self.assertEqual(len({r["run_dir"] for r in answer["runs"]}), 3)  # each run has its own directory

    def test_wait_needs_exactly_one_of_run_id_and_run_ids(self):
        with self.assertRaises(Fail):
            self.svc.call("wait_run", {})
        with self.assertRaises(Fail):
            self.svc.call("wait_run", {"run_id": "a", "run_ids": ["a"]})

    def test_list_runs(self):
        run_id = self.start()["run_id"]
        self.svc.wait(run_id, 10)
        rows = self.svc.listing()
        self.assertEqual(rows[0]["run_id"], run_id)
        self.assertEqual(rows[0]["status"], "done")


class ProtocolTests(unittest.TestCase):
    def talk(self, lines, svc):
        out = io.StringIO()
        original = sys.stdin
        sys.stdin = iter(lines)
        try:
            serve(svc, out=out)
        finally:
            sys.stdin = original
        return [json.loads(line) for line in out.getvalue().splitlines()]

    def test_handshake_tools_and_calls(self):
        saved = sys.stdout
        with TemporaryDirectory() as tmp:
            svc = Service(Config.load(Path("/nonexistent/x.toml")), runs_root=Path(tmp) / "runs",
                          ledger_path=Path(tmp) / "ledger.jsonl")
            replies = self.talk([
                json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-03-26"}}),
                json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}),
                json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list"}),
                json.dumps({"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "capability_report", "arguments": {}}}),
                json.dumps({"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "get_run", "arguments": {"run_id": "nope"}}}),
                json.dumps({"jsonrpc": "2.0", "id": 5, "method": "no/such_method"}),
                "not json",
                json.dumps({"jsonrpc": "2.0", "id": 6, "method": "ping"}),
            ], svc)
        self.assertIs(sys.stdout, saved)  # the loop gives stdout back when it ends
        by_id = {r.get("id"): r for r in replies}
        self.assertEqual(by_id[1]["result"]["protocolVersion"], "2025-03-26")
        self.assertEqual(by_id[1]["result"]["instructions"], INSTRUCTIONS)
        self.assertEqual([t["name"] for t in by_id[2]["result"]["tools"]], [t["name"] for t in TOOLS])
        self.assertTrue(by_id[3]["result"]["isError"] is False)
        self.assertTrue(by_id[4]["result"]["isError"])
        self.assertIn("没有这次运行", by_id[4]["result"]["content"][0]["text"])
        self.assertEqual(by_id[5]["error"]["code"], -32601)
        self.assertEqual(by_id[None]["error"]["code"], -32700)
        self.assertEqual(by_id[6]["result"], {})
        self.assertEqual(len(replies), 7)  # the notification got no reply

    def test_run_output_never_reaches_the_protocol_channel(self):
        from prforge.preflight import Check
        with TemporaryDirectory() as tmp:
            svc = Service(Config.load(Path("/nonexistent/x.toml")), runs_root=Path(tmp) / "runs", ledger_path=Path(tmp) / "l.jsonl")

            class Loud:
                def __call__(self, run, *a, **k):
                    print("▶ 这是一行流程日志")
                    print("还有一行没写明去向的输出")
                    run.state.update({"status": "done", "stage": "done"})
                    run.save()
                    return 0
            svc.runner = Loud()
            original_preflight = service.run_preflight
            service.run_preflight = lambda *a, **k: [Check("x", "pass", "ok")]
            saved = sys.stdout
            try:
                replies = self.talk([json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "start_run", "arguments": {"requirement": "# t", "repo": "/tmp/r.git"}}})], svc)
                run_id = json.loads(replies[0]["result"]["content"][0]["text"])["run_id"]
                svc.wait(run_id, 10)
            finally:
                service.run_preflight = original_preflight
            # Every line the server printed was a protocol message, and stdout is exactly what it was.
            self.assertEqual(len(replies), 1)
            self.assertEqual(replies[0]["id"], 1)
            self.assertIs(sys.stdout, saved)

    def test_every_tool_schema_names_its_required_fields(self):
        self.assertNotIn("不要并行", json.dumps(TOOLS, ensure_ascii=False))  # parallelism is the caller's call
        self.assertIn("斩杀线", INSTRUCTIONS)
        for tool in TOOLS:
            for name in tool["inputSchema"].get("required", []):
                self.assertIn(name, tool["inputSchema"]["properties"], tool["name"])


class CallbackTests(unittest.TestCase):
    def setUp(self):
        # Never touch the user's real ledger from a test.
        self.tmp = TemporaryDirectory()
        self.original, ledger.LEDGER = ledger.LEDGER, Path(self.tmp.name) / "ledger.jsonl"
        self.addCleanup(self.tmp.cleanup)

    def tearDown(self):
        ledger.LEDGER = self.original

    def test_a_finished_run_posts_its_summary_and_writes_the_ledger(self):
        received = []

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                received.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
                self.send_response(200)
                self.end_headers()

            def log_message(self, *args):
                pass

        server = HTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            with TemporaryDirectory() as tmp:
                run_dir = Path(tmp) / "20260101-0000-abcd-repo-requirement"
                run_dir.mkdir()
                (run_dir / "state.json").write_text(json.dumps({"stage": "done", "status": "running", "repo_spec": "a/b",
                                                                "base": "main", "task_kind": "feature"}), encoding="utf-8")
                run = Run(Config.load(Path("/nonexistent/x.toml")), run_dir)
                code = run_and_record(run, callback_url=f"http://127.0.0.1:{server.server_port}/done", quiet=True)
                self.assertEqual(code, 0)
                record = json.loads((run_dir / "reports" / "run-record.json").read_text(encoding="utf-8"))
        finally:
            server.shutdown()
            server.server_close()
        self.assertEqual(received[0]["event"], "run_finished")
        self.assertEqual(received[0]["status"], "done")
        self.assertEqual(record["outcome"], "done")
        self.assertEqual(record["task_kind"], "feature")

    def test_a_failed_run_is_classified_in_the_record(self):
        with TemporaryDirectory() as tmp:
            run_dir = Path(tmp) / "20260101-0000-abcd-repo-requirement"
            run_dir.mkdir()
            (run_dir / "state.json").write_text(json.dumps({"stage": "nope", "status": "running", "repo_spec": "a/b",
                                                            "base": "main"}), encoding="utf-8")
            run = Run(Config.load(Path("/nonexistent/x.toml")), run_dir)
            code = run_and_record(run, callback_url="http://127.0.0.1:9/unreachable", quiet=True)
            record = json.loads((run_dir / "reports" / "run-record.json").read_text(encoding="utf-8"))
        self.assertEqual(code, 1)
        self.assertEqual(record["outcome"], "failed")
        self.assertEqual(record["failure_class"], "tool_bug")


class ServeConfigTests(unittest.TestCase):
    def test_serve_honours_the_config_option(self):
        import argparse
        import contextlib
        import io
        from prforge import cli
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "prforge.toml"
            path.write_text('[agent]\npreset = "kimi"\nmodel = "k2"\n', encoding="utf-8")
            seen = {}

            def fake(service):
                seen["model"] = service.cfg.agent["model"]
                raise KeyboardInterrupt  # stop before reading stdin

            original = cli.serve if hasattr(cli, "serve") else None
            from prforge import service as service_module
            original_serve, service_module.serve = service_module.serve, fake
            try:
                with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(KeyboardInterrupt):
                    cli.cmd_serve(argparse.Namespace(config=str(path)))
            finally:
                service_module.serve = original_serve
            self.assertEqual(seen["model"], "k2")


class RealProcessTests(unittest.TestCase):
    """Start `prforge serve` for real and speak MCP to it over stdio."""

    def test_handshake_with_the_real_process(self):
        project = Path(__file__).resolve().parents[1]
        messages = [
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2024-11-05"}},
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "tools/call", "arguments": {}}},
        ]
        # The last one is replaced below by a real call; kept simple on purpose.
        messages[2] = {"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                       "params": {"name": "capability_report", "arguments": {}}}
        proc = subprocess.run([sys.executable, "-m", "prforge", "serve"], cwd=project, text=True, capture_output=True,
                              input="".join(json.dumps(m) + "\n" for m in messages), timeout=60,
                              env={**os.environ, "PYTHONPATH": str(project)})
        self.assertEqual(proc.returncode, 0, proc.stderr[-800:])
        replies = [json.loads(line) for line in proc.stdout.splitlines()]
        self.assertEqual(replies[0]["result"]["serverInfo"]["name"], "prforge")
        self.assertEqual(replies[0]["result"]["protocolVersion"], "2024-11-05")
        self.assertIn("能力报告", replies[1]["result"]["content"][0]["text"])


if __name__ == "__main__":
    unittest.main()
