import json
import os
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread

from prforge.agents import run_agent
from prforge.api_agent import ApiError, chat, decode, encode, execute_tool, run_api_agent


def tool_call(call_id, name, args):
    return {"id": call_id, "type": "function",
            "function": {"name": name, "arguments": json.dumps(args, ensure_ascii=False)}}


def cfg(**overrides):
    base = {"preset": "api", "api_base_url": "http://127.0.0.1:9/v4", "api_model": "m", "api_key_env": "TEST_KEY",
            "timeout_minutes": 5, "api_max_turns": 20}
    base.update(overrides)
    return base


class ScriptedCall:
    """Stands in for the network: returns canned responses in order and records what it was asked."""

    def __init__(self, responses):
        self.responses = list(responses)
        self.seen = []

    def __call__(self, base_url, api_key, model, messages, timeout, protocol="openai"):
        self.seen.append({"base": base_url, "key": api_key, "model": model, "messages": json.loads(json.dumps(messages))})
        return {"choices": [{"message": self.responses.pop(0)}]}


class ApiAgentLoopTests(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.run_dir = Path(self.tmp.name)
        self.workdir = self.run_dir / "repo"
        self.workdir.mkdir()
        self.env = {k: v for k, v in os.environ.items() if k != "TEST_KEY"}
        os.environ["TEST_KEY"] = "secret"

    def tearDown(self):
        self.tmp.cleanup()
        os.environ.clear()
        os.environ.update(self.env)

    def test_runs_tools_then_stops_when_model_is_done(self):
        call = ScriptedCall([
            {"role": "assistant", "content": None, "tool_calls": [tool_call("c1", "shell", {"command": "echo hi"})]},
            {"role": "assistant", "content": "做完了", "tool_calls": None},
        ])
        code = run_api_agent(cfg(), "任务", workdir=self.workdir, run_dir=self.run_dir,
                             log_path=self.run_dir / "logs" / "x.log", echo=lambda line: None, call=call)
        self.assertEqual(code, 0)
        first, second = call.seen[0]["messages"], call.seen[1]["messages"]
        self.assertEqual(second[-1], {"role": "tool", "tool_call_id": "c1", "content": "exit=0\nhi\n"})
        self.assertEqual(len(second), len(first) + 2)

    def test_key_comes_from_env_only(self):
        os.environ.pop("TEST_KEY")
        code = run_api_agent(cfg(), "任务", workdir=self.workdir, run_dir=self.run_dir,
                             log_path=self.run_dir / "logs" / "x.log", echo=lambda line: None, call=ScriptedCall([]))
        self.assertEqual(code, 2)
        self.assertIn("TEST_KEY", (self.run_dir / "logs" / "x.log").read_text(encoding="utf-8"))

    def test_missing_endpoint_fails_fast(self):
        code = run_api_agent(cfg(api_model=""), "任务", workdir=self.workdir, run_dir=self.run_dir,
                             log_path=self.run_dir / "logs" / "x.log", echo=lambda line: None, call=ScriptedCall([]))
        self.assertEqual(code, 2)

    def test_api_error_is_logged_and_fails(self):
        def boom(*args, **kwargs):
            raise ApiError("接口返回 401：bad key")

        log = self.run_dir / "logs" / "x.log"
        code = run_api_agent(cfg(), "任务", workdir=self.workdir, run_dir=self.run_dir, log_path=log,
                             echo=lambda line: None, call=boom)
        self.assertEqual(code, 1)
        self.assertIn("401", log.read_text(encoding="utf-8"))

    def test_turn_limit(self):
        looping = {"role": "assistant", "content": None,
                   "tool_calls": [tool_call("c", "shell", {"command": "true"})]}
        call = ScriptedCall([looping] * 50)
        code = run_api_agent(cfg(api_max_turns=5), "任务", workdir=self.workdir, run_dir=self.run_dir,
                             log_path=self.run_dir / "logs" / "x.log", echo=lambda line: None, call=call)
        self.assertEqual(code, 124)
        self.assertEqual(len(call.seen), 5)


class ToolTests(unittest.TestCase):
    def test_shell_runs_in_workdir(self):
        with TemporaryDirectory() as tmp:
            out = execute_tool("shell", {"command": "pwd"}, Path(tmp), Path(tmp) / "reports")
            self.assertEqual(out, f"exit=0\n{Path(tmp).resolve()}\n")

    def test_binary_output_does_not_crash(self):
        with TemporaryDirectory() as tmp:
            out = execute_tool("shell", {"command": "printf 'abc\\xe6\\x96\\x87xyz'"}, Path(tmp), Path(tmp) / "reports")
            self.assertTrue(out.startswith("exit=0"))
            self.assertIn("xyz", out)

    def test_a_crashing_tool_call_is_reported_to_the_model(self):
        import prforge.api_agent as api_agent
        os.environ["TEST_KEY"] = "k"
        self.addCleanup(os.environ.pop, "TEST_KEY", None)
        with TemporaryDirectory() as tmp:
            run_dir = Path(tmp)
            workdir = run_dir / "repo"
            workdir.mkdir()
            call = ScriptedCall([
                {"role": "assistant", "content": None, "tool_calls": [tool_call("c1", "shell", {"command": "x"})]},
                {"role": "assistant", "content": "看到错误了", "tool_calls": None},
            ])
            original = api_agent.execute_tool
            api_agent.execute_tool = lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom"))
            try:
                code = run_api_agent(cfg(), "任务", workdir=workdir, run_dir=run_dir, log_path=run_dir / "x.log",
                                     echo=lambda line: None, call=call)
            finally:
                api_agent.execute_tool = original
            self.assertEqual(code, 0)
            self.assertIn("工具执行出错", call.seen[1]["messages"][-1]["content"])

    def test_write_file_is_confined_to_workdir_and_reports(self):
        with TemporaryDirectory() as tmp:
            workdir, reports = Path(tmp) / "repo", Path(tmp) / "reports"
            workdir.mkdir()
            execute_tool("write_file", {"path": str(reports / "r.md"), "content": "# ok"}, workdir, reports)
            self.assertEqual((reports / "r.md").read_text(encoding="utf-8"), "# ok")
            outside = execute_tool("write_file", {"path": str(Path(tmp) / "escape.md"), "content": "x"}, workdir, reports)
            self.assertIn("拒绝写入", outside)
            self.assertFalse((Path(tmp) / "escape.md").exists())


class AnthropicFormatTests(unittest.TestCase):
    MESSAGES = [
        {"role": "system", "content": "S"},
        {"role": "user", "content": "U"},
        {"role": "assistant", "content": "想想", "tool_calls": [
            {"id": "c1", "name": "shell", "arguments": {"command": "ls"}},
            {"id": "c2", "name": "write_file", "arguments": {"path": "/x", "content": "y"}}]},
        {"role": "tool", "tool_call_id": "c1", "content": "a"},
        {"role": "tool", "tool_call_id": "c2", "content": "b"},
    ]

    def test_request_shape(self):
        path, headers, body = encode("anthropic", "GLM-5.4", self.MESSAGES)
        self.assertEqual(path, "/v1/messages")
        self.assertEqual(headers["anthropic-version"], "2023-06-01")
        self.assertEqual(body["system"], "S")
        self.assertEqual([m["role"] for m in body["messages"]], ["user", "assistant", "user"])
        assistant = body["messages"][1]["content"]
        self.assertEqual(assistant[0], {"type": "text", "text": "想想"})
        self.assertEqual(assistant[2], {"type": "tool_use", "id": "c2", "name": "write_file", "input": {"path": "/x", "content": "y"}})
        results = body["messages"][2]["content"]
        self.assertEqual([r["tool_call_id"] for r in results], ["c1", "c2"])
        self.assertEqual(body["tools"][0]["name"], "shell")
        self.assertIn("input_schema", body["tools"][0])

    def test_decode_merges_text_and_tool_uses(self):
        reply = decode("anthropic", {"content": [
            {"type": "text", "text": "先看看"},
            {"type": "tool_use", "id": "t9", "name": "shell", "input": {"command": "pwd"}},
        ]})
        self.assertEqual(reply["content"], "先看看")
        self.assertEqual(reply["tool_calls"], [{"id": "t9", "name": "shell", "arguments": {"command": "pwd"}}])

    def test_openai_round_trip_unchanged(self):
        path, headers, body = encode("openai", "m", self.MESSAGES)
        self.assertEqual(path, "/chat/completions")
        self.assertEqual(json.loads(body["messages"][2]["tool_calls"][0]["function"]["arguments"]), {"command": "ls"})


class HttpTests(unittest.TestCase):
    """Drives the real request path against a local stand-in for the endpoint."""

    def test_request_shape_and_error(self):
        seen = {}

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                seen["path"] = self.path
                seen["auth"] = self.headers.get("Authorization")
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                seen["keys"] = sorted(body)
                payload = json.dumps({"choices": [{"message": {"role": "assistant", "content": "ok"}}]}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, *args):
                pass

        server = HTTPServer(("127.0.0.1", 0), Handler)
        Thread(target=server.serve_forever, daemon=True).start()
        try:
            data = chat(f"http://127.0.0.1:{server.server_port}/v4", "k", "glm", [{"role": "user", "content": "hi"}], 10)
            self.assertEqual(data["choices"][0]["message"]["content"], "ok")
            self.assertEqual(seen["path"], "/v4/chat/completions")
            self.assertEqual(seen["auth"], "Bearer k")
            self.assertEqual(seen["keys"], ["messages", "model", "tools"])
        finally:
            server.shutdown()
            server.server_close()


class RunnerTests(unittest.TestCase):
    def test_api_preset_is_routed_to_the_builtin_agent(self):
        import prforge.api_agent as api_agent
        original = api_agent.run_api_agent
        calls = []
        api_agent.run_api_agent = lambda cfg, prompt, **kw: calls.append((prompt, kw["workdir"])) or 0
        try:
            with TemporaryDirectory() as tmp:
                result = run_agent(cfg(), "提示词", workdir=Path(tmp), run_dir=Path(tmp), stage="s", echo=lambda l: None)
                self.assertEqual((result.code, calls[0][0]), (0, "提示词"))
        finally:
            api_agent.run_api_agent = original


if __name__ == "__main__":
    unittest.main()
