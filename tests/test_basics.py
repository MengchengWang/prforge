import json
import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from prforge.agents import UnknownPreset, build_command
from prforge.pipeline import Fail, Run, parse_issue


class ParseIssueTests(unittest.TestCase):
    def test_url(self):
        self.assertEqual(parse_issue("https://github.com/a/b/issues/42", None, None),
                         {"repo_spec": "a/b", "issue_number": 42, "requirement_file": None})

    def test_short_form(self):
        self.assertEqual(parse_issue("a/b#7", None, None)["issue_number"], 7)

    def test_hash_needs_repo(self):
        with self.assertRaises(Fail):
            parse_issue("#7", None, None)
        self.assertEqual(parse_issue("#7", None, "a/b")["repo_spec"], "a/b")

    def test_requirement_file(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "req.md"
            path.write_text("# x\n", encoding="utf-8")
            parsed = parse_issue(None, str(path), "git@github.com:a/b.git")
            self.assertIsNone(parsed["issue_number"])
            self.assertEqual(parsed["repo_spec"], "git@github.com:a/b.git")

    def test_unknown(self):
        with self.assertRaises(Fail):
            parse_issue("not-an-issue", None, None)


class BuildCommandTests(unittest.TestCase):
    def test_codex_has_no_model_flag_by_default(self):
        command = build_command("codex", "", "", "danger-full-access")
        self.assertIn("codex exec", command)
        self.assertIn("danger-full-access", command)
        self.assertNotIn(" -m ", command)

    def test_model_flag_per_preset(self):
        self.assertIn("-m gpt", build_command("codex", "", "gpt", "workspace-write"))
        self.assertIn("--model sonnet", build_command("claude", "", "sonnet", "workspace-write"))

    def test_custom_requires_command(self):
        with self.assertRaises(UnknownPreset):
            build_command("custom", "  ", "", "x")
        self.assertEqual(build_command("custom", "agent {workdir}", "", "x"), "agent {workdir}")

    def test_unknown_preset(self):
        with self.assertRaises(UnknownPreset):
            build_command("nope", "", "", "x")


class RunHelpersTests(unittest.TestCase):
    def make_run(self, tmp, attempts=None):
        run_dir = Path(tmp)
        (run_dir / "state.json").write_text(json.dumps({"repo_spec": "a/b", "attempts": attempts or {}}), encoding="utf-8")
        run = Run(_config(), run_dir)
        return run

    def test_retry_raises_with_target_and_reason(self):
        with TemporaryDirectory() as tmp:
            run = self.make_run(tmp)
            with self.assertRaises(Exception) as caught:
                run.retry("design", "缺 Requirement")
            self.assertEqual((caught.exception.stage, caught.exception.reason), ("design", "缺 Requirement"))

    def test_limits_follow_config(self):
        with TemporaryDirectory() as tmp:
            run = self.make_run(tmp)
            self.assertEqual(run.limit("design"), 3)
            self.assertEqual(run.limit("implement"), 3)
            self.assertEqual(run.limit("sync_main"), 5)
            self.assertEqual(run.limit("clarify"), 3)

    def test_context_has_every_placeholder(self):
        with TemporaryDirectory() as tmp:
            run = self.make_run(tmp)
            context = run.ctx()
            for key in ("repo", "reports", "issue_url", "base", "change_id", "openspec_cmd", "phase_note", "extra"):
                self.assertIn(key, context)


class CheckCommandTests(unittest.TestCase):
    def test_global_command_is_the_default(self):
        cfg = _config()
        cfg.checks["command"] = "make test"
        self.assertEqual(cfg.check_command("any-repo"), "make test")

    def test_repo_entry_wins(self):
        cfg = _config()
        cfg.checks["command"] = "make test"
        cfg.checks["repos"] = {"web": {"command": "npm test"}}
        self.assertEqual(cfg.check_command("web"), "npm test")
        self.assertEqual(cfg.check_command("api"), "make test")

    def test_no_command_by_default(self):
        self.assertEqual(_config().check_command("web"), "")

    def test_template_parses(self):
        import tomllib
        from prforge.config import TEMPLATE
        parsed = tomllib.loads(TEMPLATE)
        self.assertIn("checks", parsed)
        self.assertTrue(parsed["checks"]["wait_for_pr"])


class FeedbackTests(unittest.TestCase):
    def test_retried_stage_is_told_why_once(self):
        import prforge.pipeline as pipeline
        prompts_seen = []

        def fake_agent(cfg, prompt, **kwargs):
            prompts_seen.append(prompt)
            return type("Result", (), {"code": 0, "log_path": Path(kwargs["run_dir"]) / "x.log"})()

        original = pipeline.run_agent
        pipeline.run_agent = fake_agent
        try:
            with TemporaryDirectory() as tmp:
                run_dir = Path(tmp)
                (run_dir / "state.json").write_text(json.dumps({"repo_spec": "a/b"}), encoding="utf-8")
                run = Run(_config(), run_dir)
                run.state["feedback"] = {"design": "specs/calculator 声明了 MODIFIED，应为 ADDED"}
                run.call("design", pipeline.prompts.DESIGN)
                run.call("design", pipeline.prompts.DESIGN)
                self.assertEqual(run.state["feedback"], {})
        finally:
            pipeline.run_agent = original
        self.assertIn("上一轮被打回的原因", prompts_seen[0])
        self.assertIn("应为 ADDED", prompts_seen[0])
        self.assertNotIn("上一轮被打回的原因", prompts_seen[1])


def _config():
    from prforge.config import Config

    return Config.load(Path("/nonexistent/prforge.toml"))



class FingerprintTests(unittest.TestCase):
    def test_changes_with_uncommitted_work(self):
        import subprocess
        with TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            repo.mkdir()
            def git(*a):
                return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *a], cwd=repo, check=True, capture_output=True, text=True)
            git("init", "-q", "-b", "main")
            (repo / "a.txt").write_text("1")
            git("add", "-A"); git("commit", "-qm", "init")
            run_dir = Path(tmp)
            (run_dir / "state.json").write_text("{}", encoding="utf-8")
            run = Run(_config(), run_dir)
            base = run.fingerprint()
            self.assertEqual(run.fingerprint(), base)
            (repo / "a.txt").write_text("2")
            self.assertNotEqual(run.fingerprint(), base)
            (repo / "new.txt").write_text("x")
            self.assertNotEqual(run.fingerprint(), base)


class StageFlowTests(unittest.TestCase):
    def make_run(self, tmp, state):
        run_dir = Path(tmp)
        (run_dir / "repo").mkdir(exist_ok=True)
        (run_dir / "state.json").write_text(json.dumps(state), encoding="utf-8")
        return Run(_config(), run_dir)

    def test_ping_pong_between_script_stages_is_detected(self):
        from prforge import pipeline
        with TemporaryDirectory() as tmp:
            run = self.make_run(tmp, {"repo_spec": "a/b", "stage": "design"})
            run.st_design = lambda: "validate_spec"
            run.st_validate_spec = lambda: "design"
            with self.assertRaises(pipeline.Fail) as caught:
                pipeline.execute(run)
            self.assertIn("循环", str(caught.exception))

    def test_archived_change_with_checks_done_goes_straight_to_pr(self):
        from prforge import pipeline
        with TemporaryDirectory() as tmp:
            run = self.make_run(tmp, {"repo_spec": "a/b", "stage": "archive_check", "change_id": "c1"})
            self.archive(tmp, with_proposal=True)
            run.os_run = lambda *a, **k: "ok"
            run.fingerprint = lambda: "tree"
            run.cfg.quality["coverage_mode"] = "off"
            self.assertEqual(run.st_archive_check(), "code_pr")
            self.assertEqual(run.state["verified_tree"], "tree")
            # With the coverage gate on (the default) the approved content is the one it measured.
            run.cfg.quality["coverage_mode"] = "python"
            run.state.pop("verified_tree")
            self.assertEqual(run.st_archive_check(), "checks")
            run.state["coverage_passed_tree"] = "tree"
            self.assertEqual(run.st_archive_check(), "code_pr")
            self.assertEqual(run.verified_content(), "tree")

    @staticmethod
    def archive(tmp, with_proposal):
        archived = Path(tmp) / "repo" / "openspec" / "changes" / "archive" / "2026-01-01-c1"
        (archived / "specs").mkdir(parents=True)
        if with_proposal:
            (archived / "proposal.md").write_text("# p", encoding="utf-8")

    def test_empty_archive_shell_is_not_an_archive(self):
        from prforge import pipeline
        from prforge.openspec import Change
        with TemporaryDirectory() as tmp:
            self.archive(tmp, with_proposal=False)
            self.assertEqual(Change(Path(tmp) / "repo", "c1").archived_dirs(), [])
            run = self.make_run(tmp, {"repo_spec": "a/b", "stage": "archive_check", "change_id": "c1"})
            run.os_run = lambda *a, **k: "ok"
            with self.assertRaises(pipeline.Fail):
                run.st_archive_check()

    def test_archived_change_goes_back_to_checks_when_tree_changed(self):
        from prforge import pipeline
        with TemporaryDirectory() as tmp:
            run = self.make_run(tmp, {"repo_spec": "a/b", "stage": "archive_check", "change_id": "c1"})
            self.archive(tmp, with_proposal=True)
            run.os_run = lambda *a, **k: "ok"
            run.check_command = "make test"
            run.state["checks_passed_tree"] = "stale"
            run.fingerprint = lambda: "now-different"
            self.assertEqual(run.st_archive_check(), "checks")


class BlockerTests(unittest.TestCase):
    def test_declared_blocker_is_found(self):
        from prforge.pipeline import find_blockers
        self.assertEqual(find_blockers("## 目标文件\nsrc/a.py\n\nBLOCKER: src/b.py 不存在"), ["BLOCKER: src/b.py 不存在"])
        self.assertEqual(find_blockers("- BLOCKER：缺少接口地址"), ["- BLOCKER：缺少接口地址"])

    def test_saying_there_is_no_blocker_is_not_a_blocker(self):
        from prforge.pipeline import find_blockers
        self.assertEqual(find_blockers("BLOCKER 核查：两个文件均存在，无缺失文件，无 BLOCKER。"), [])
        self.assertEqual(find_blockers("以上路径均真实存在，没有 BLOCKER。"), [])


class TargetFilesTests(unittest.TestCase):
    DOC = """# 标题
## 背景
提到 src/old.py 作为历史参考。
## 目标文件
src/calc.py
- `tests/test_calc.py`
docs/new-guide.md 新建
src/missing.py 不存在
## 非目标
不新增 src/__init__.py、tests/__init__.py
"""

    def test_only_the_target_section_counts(self):
        from prforge.pipeline import target_files
        self.assertEqual(target_files(self.DOC), ["src/calc.py", "tests/test_calc.py"])

    def test_no_section_means_no_targets(self):
        from prforge.pipeline import target_files
        self.assertEqual(target_files("# x\n只提到 a/b.py"), [])


class StageHandlersTests(unittest.TestCase):
    STAGES = ["setup", "clarify", "prepare", "design", "validate_spec", "spec_review", "spec_pr", "code_branch",
              "implement", "verify", "review", "checks", "archive", "archive_fix", "archive_check", "code_pr",
              "sync_main", "conflict_resolve", "conflict_spec_review", "push_updated", "mergeable", "coverage", "ci_fix"]

    def test_every_stage_has_a_handler(self):
        for stage in self.STAGES:
            self.assertTrue(callable(getattr(Run, f"st_{stage}", None)), f"缺少 st_{stage}")

    def test_every_next_stage_in_the_source_exists(self):
        import inspect
        import re
        from prforge import pipeline
        known = set(self.STAGES) | {"done", "main"}  # "main" is the fallback branch name
        source = inspect.getsource(pipeline)
        referenced = set(re.findall(r'return "([a-z_]+)"', source)) | set(re.findall(r'retry\("([a-z_]+)"', source))
        referenced |= set(re.findall(r'"[a-z_]+" if .*? else "([a-z_]+)"', source))
        self.assertFalse(referenced - known, f"源码里指向了不存在的阶段：{referenced - known}")


class StageNameTests(unittest.TestCase):
    def test_an_unknown_stage_is_rejected_before_anything_runs(self):
        from prforge import pipeline
        with TemporaryDirectory() as tmp:
            run_dir = Path(tmp)
            (run_dir / "state.json").write_text(json.dumps({"repo_spec": "a/b", "stage": "desgin"}), encoding="utf-8")
            run = Run(_config(), run_dir)
            run.hops = 0
            with self.assertRaises(pipeline.Fail) as caught:
                pipeline.execute(run)
            self.assertIn("未知的阶段", str(caught.exception))

    def test_a_retry_to_an_unknown_stage_is_a_tool_defect(self):
        from prforge import pipeline
        with TemporaryDirectory() as tmp:
            run_dir = Path(tmp)
            (run_dir / "state.json").write_text(json.dumps({"repo_spec": "a/b", "stage": "design"}), encoding="utf-8")
            run = Run(_config(), run_dir)
            run.st_design = lambda: (_ for _ in ()).throw(pipeline.Retry("desgin", "x"))
            with self.assertRaises(pipeline.Fail) as caught:
                pipeline.execute(run)
            self.assertIn("工具自身的缺陷", str(caught.exception))


class ContractTests(unittest.TestCase):
    """Pre/post conditions run in the loop, not inside the stage: a stage cannot skip them."""

    def make_run(self, tmp, stage):
        run_dir = Path(tmp)
        (run_dir / "repo").mkdir(exist_ok=True)
        (run_dir / "state.json").write_text(json.dumps({"repo_spec": "a/b", "stage": stage}), encoding="utf-8")
        return Run(_config(), run_dir)

    def test_post_condition_failure_blocks_the_downstream_stage(self):
        from prforge import pipeline
        with TemporaryDirectory() as tmp:
            run = self.make_run(tmp, "implement")
            ran = []
            run.st_implement = lambda: ran.append("stage") or "verify"
            run.post_implement = lambda: (_ for _ in ()).throw(pipeline.Fail("工作区不干净"))
            with self.assertRaises(pipeline.Fail):
                pipeline.execute(run)
            self.assertEqual(ran, ["stage"])
            self.assertEqual(run.state["stage"], "implement")

    def test_archive_post_condition_detects_lost_documents(self):
        from prforge import pipeline
        with TemporaryDirectory() as tmp:
            run = self.make_run(tmp, "archive")
            archived = Path(tmp) / "repo" / "openspec" / "changes" / "archive" / "2026-01-01-c1"
            (archived / "specs" / "calc").mkdir(parents=True)
            (archived / "proposal.md").write_text("# p", encoding="utf-8")
            (archived / "specs" / "calc" / "spec.md").write_text("## ADDED", encoding="utf-8")
            run.state["change_id"] = "c1"
            run.state["pre_archive_documents"] = {"proposal.md": "# p", "tasks.md": "1. [x] a",
                                                  "specs/calc/spec.md": "## ADDED"}
            with self.assertRaises(pipeline.Fail) as caught:
                run.post_archive()
            self.assertIn("丢失：['tasks.md']", str(caught.exception))
            run.state["pre_archive_documents"] = {"proposal.md": "# p", "tasks.md": "1. [ ] a",
                                                  "specs/calc/spec.md": "## ADDED"}
            (archived / "tasks.md").write_text("1. [x] a", encoding="utf-8")
            run.post_archive()  # checkbox state differences are not content changes

    def test_push_is_refused_when_content_changed_after_approval(self):
        from prforge import pipeline
        with TemporaryDirectory() as tmp:
            run = self.make_run(tmp, "code_pr")
            run.check_command = ""
            run.state["verified_tree"] = "approved"
            run.cfg.quality["coverage_mode"] = "off"
            run.scope_check = lambda: None
            run.fingerprint = lambda: "something-else"
            with self.assertRaises(pipeline.Fail) as caught:
                run.st_code_pr()
            self.assertIn("又被改动", str(caught.exception))

    def test_environment_errors_are_not_retried(self):
        from prforge import pipeline
        from prforge.agents import AgentResult
        with TemporaryDirectory() as tmp:
            log = Path(tmp) / "x.log"
            log.write_text("ERROR: unexpected status 404 Not Found: Model is not supported by any configured account", encoding="utf-8")
            result = AgentResult(1, log)
            with self.assertRaises(pipeline.Fail) as caught:
                run = self.make_run(tmp, "design")
                run.failure(result, "设计 agent 失败")
            self.assertIn("重试没有用", str(caught.exception))
            log.write_text("VERDICT: REJECT\n测试没通过", encoding="utf-8")
            self.assertIsNone(pipeline.infra_reason(AgentResult(1, log)))



class PreflightTests(unittest.TestCase):
    def setUp(self):
        import prforge.preflight as preflight
        self.preflight = preflight
        self.answers = {}
        self.original = preflight.run
        preflight.run = self.fake_run
        self.original_which = preflight._which
        preflight._which = lambda name: self.answers.get("which", {}).get(name)
        self.env = {k: v for k, v in os.environ.items() if k != "TEST_PREFLIGHT_KEY"}
        os.environ.pop("TEST_PREFLIGHT_KEY", None)

    def tearDown(self):
        self.preflight.run = self.original
        self.preflight._which = self.original_which
        os.environ.clear()
        os.environ.update(self.env)

    def fake_run(self, args, check=True, timeout=None):
        key = " ".join(args)
        code, out = self.answers.get(key, (0, "ok"))
        from prforge.shell import Result
        return Result(key, code, out, "" if code == 0 else "boom")

    def by_name(self, checks, name):
        return next(c for c in checks if c.name == name)

    def test_direct_api_backend_without_key_fails_before_any_agent_runs(self):
        cfg = _config()
        cfg.agent.update({"preset": "api", "api_base_url": "http://x/v4", "api_model": "m", "api_key_env": "TEST_PREFLIGHT_KEY"})
        checks = self.preflight.run_preflight(cfg, None, ping=False)
        self.assertEqual(self.by_name(checks, "环境变量 TEST_PREFLIGHT_KEY 已设置").status, self.preflight.FAIL)
        self.assertTrue(self.by_name(checks, "环境变量 TEST_PREFLIGHT_KEY 已设置").blocking)

    def test_unconfigured_api_backend_is_reported_not_crashed(self):
        cfg = _config()
        cfg.agent["preset"] = "api"
        checks = self.preflight.run_preflight(cfg, None, ping=False)
        self.assertEqual(self.by_name(checks, "模型接口地址和模型名已配置").status, self.preflight.FAIL)

    def test_cli_model_reachability_is_unknown_not_pass(self):
        cfg = _config()
        cfg.agent["preset"] = "codex"
        self.answers["which"] = {"codex": "/bin/codex"}
        self.answers["git config --get user.email"] = (0, "a@b")
        self.answers["bash -c npx -y @fission-ai/openspec@2.4.2 --version"] = (0, "2.4.2")
        checks = self.preflight.run_preflight(cfg, None, ping=False)
        model = self.by_name(checks, "模型能否调通")
        self.assertEqual((model.status, model.blocking), (self.preflight.UNKNOWN, False))
        self.assertEqual(self.by_name(checks, "命令行 codex 可用").status, self.preflight.PASS)
        self.assertEqual(self.by_name(checks, "检查命令").status, self.preflight.SKIP)

    def test_check_command_program_must_exist(self):
        cfg = _config()
        cfg.checks["command"] = "make test"
        checks = self.preflight.run_preflight(cfg, "/tmp/repo.git", ping=False)
        self.assertEqual(self.by_name(checks, "检查命令里的程序存在").status, self.preflight.FAIL)

    def test_report_names_all_four_outcomes_and_blocks_only_on_fail(self):
        from prforge.preflight import Check, render
        checks = [Check("a", "pass", "1"), Check("b", "unknown", "2", blocking=False), Check("c", "not_applicable", "3"),
                  Check("d", "fail", "4")]
        text = render(checks)
        for label in ("通过", "不确定", "不适用", "不满足"):
            self.assertIn(label, text)
        self.assertIn("不是通过", text)
        self.assertEqual([c.name for c in self.preflight.blocking_failures(checks)], ["d"])



class CancelDuringCommandTests(unittest.TestCase):
    def test_cancel_stops_a_running_command_and_its_children(self):
        import os
        import time
        from prforge.shell import CANCELLED, stream
        with TemporaryDirectory() as tmp:
            pid_file = Path(tmp) / "pid"
            script = f"sleep 120 & echo $! > '{pid_file}'; wait"
            started = time.monotonic()
            code = stream(script, cwd=Path(tmp), log_path=Path(tmp) / "x.log", echo=lambda line: None,
                          timeout=300, cancel_check=lambda: time.monotonic() - started > 2)
            elapsed = time.monotonic() - started
            self.assertEqual(code, CANCELLED)
            self.assertLess(elapsed, 8)  # not the two minutes the command wanted to run
            child = int(pid_file.read_text().strip())
            time.sleep(0.3)
            with self.assertRaises(ProcessLookupError):
                os.kill(child, 0)  # the child went down with the group
            self.assertIn("被取消", (Path(tmp) / "x.log").read_text(encoding="utf-8"))

    def test_without_a_cancel_the_command_runs_to_its_end(self):
        from prforge.shell import stream
        with TemporaryDirectory() as tmp:
            code = stream("echo done", cwd=Path(tmp), log_path=Path(tmp) / "x.log", echo=lambda line: None,
                          timeout=30, cancel_check=lambda: False)
            self.assertEqual(code, 0)


class CommandLineTests(unittest.TestCase):
    """The command line is an entry point too; a crash here means nothing runs at all."""

    def test_run_from_a_requirement_file_starts_a_run(self):
        import contextlib
        import io
        import sys
        from unittest import mock
        from prforge import cli
        recorded = []
        with TemporaryDirectory() as tmp:
            (Path(tmp) / "req.md").write_text("# 做一件事\n", encoding="utf-8")
            out = io.StringIO()
            argv = ["prforge", "--config", str(Path(tmp) / "none.toml"), "run", "--requirement", str(Path(tmp) / "req.md"),
                    "--repo", "/nowhere/repo.git", "--task-kind", "feature", "--estimated-size", "small"]
            with mock.patch.object(cli, "STATE_ROOT", Path(tmp) / "state"), \
                 mock.patch.object(cli, "run_and_record", side_effect=lambda run, **kw: recorded.append(run) or 0), \
                 mock.patch.object(cli, "preflight", return_value=True), \
                 mock.patch.object(sys, "argv", argv), contextlib.redirect_stdout(out):
                with self.assertRaises(SystemExit) as stopped:
                    cli.main()
            code = stopped.exception.code
            self.assertEqual(code, 0)
            self.assertIn(f"运行目录：{recorded[0].dir}", out.getvalue())
            self.assertEqual((recorded[0].state["task_kind"], recorded[0].state["estimated_size"]), ("feature", "small"))
            self.assertEqual(json.loads((recorded[0].dir / "state.json").read_text(encoding="utf-8"))["stage"], "setup")


if __name__ == "__main__":
    unittest.main()


class CancelledRunTests(unittest.TestCase):
    def test_a_cancelled_run_is_not_counted_as_a_failure(self):
        from prforge import ledger
        rows = [{"outcome": "cancelled", "reason": "调用方取消了这次运行", "estimated_size": "small", "model": "m"},
                {"outcome": "cancelled", "reason": "调用方取消了这次运行", "estimated_size": "small", "model": "m"},
                {"outcome": "done", "estimated_size": "small", "model": "m"}]
        for r in rows:
            r["failure_class"] = None if r["outcome"] == "done" else ledger.failure_class(r["reason"])
        b = ledger.stats(rows)["buckets"]["m / small"]
        self.assertEqual(ledger.failure_class(rows[0]["reason"]), "cancelled")
        self.assertEqual((b["cancelled"], b["failures"]), (2, {}))
        self.assertEqual(ledger.stats(rows)["failure_examples"], {})

    def test_the_clarify_prompt_does_not_point_at_an_empty_change_path(self):
        from prforge.pipeline import change_doc
        self.assertIn("尚未创建", change_doc(""))
        self.assertIn("openspec/changes/abc/", change_doc("abc"))
