"""Command line entry point."""
from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime
from pathlib import Path
from uuid import uuid4

from . import __version__
from .config import CONFIG_PATH, STATE_ROOT, TEMPLATE, Config
from .pipeline import Fail, Run, parse_issue, run_and_record
from . import ledger
from .preflight import blocking_failures, render, run_preflight
from .shell import CmdError


def cmd_init(_: argparse.Namespace) -> int:
    path = CONFIG_PATH.expanduser()
    if path.exists():
        print(f"配置已存在：{path}")
        return 0
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(TEMPLATE, encoding="utf-8")
    print(f"已写入配置模板：{path}\n按需修改 [agent] preset（codex / claude / kimi）后即可使用。")
    return 0


def cmd_run(args: argparse.Namespace) -> int:
    if args.issues_dir:
        return run_issue_folder(args)
    cfg = Config.load(Path(args.config).expanduser() if args.config else None)
    if args.agent:
        cfg.agent["preset"] = args.agent
    if args.no_push:
        cfg.delivery["push"] = False
    if args.no_merge_spec:
        cfg.delivery["merge_spec_pr"] = False
    if args.base:
        cfg.delivery["base_branch"] = args.base
    try:
        issue = parse_issue(args.issue, args.requirement, args.repo)
    except Fail as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 2
    name = Path(issue["repo_spec"].rstrip("/").replace(".git", "")).name
    tag = f"issue-{issue['issue_number']}" if issue["issue_number"] else Path(issue["requirement_file"]).stem
    run = new_run(cfg, issue, name, tag, task_kind=args.task_kind, estimated_size=args.estimated_size)
    print(f"运行目录：{run.dir}\n仓库：{issue['repo_spec']}；issue：{issue['issue_number'] or issue['requirement_file']}")
    if not preflight(run, ping=True):
        return 2
    return run_and_record(run, callback_url=args.callback_url)


def new_run(cfg: Config, issue: dict, name: str, tag: str, **labels) -> Run:
    run_dir = STATE_ROOT.expanduser() / "runs" / f"{datetime.now():%Y%m%d-%H%M%S}-{uuid4().hex[:4]}-{name}-{tag}"
    run_dir.mkdir(parents=True, exist_ok=True)
    run = Run(cfg, run_dir)
    run.state.update(issue)
    run.state["stage"] = "setup"
    run.state["task_kind"] = labels.get("task_kind")
    run.state["estimated_size"] = labels.get("estimated_size")
    run.save()
    return run


def run_issue_folder(args: argparse.Namespace) -> int:
    """Every .md file in the folder is one requirement; deliver them one after another."""
    folder = Path(args.issues_dir).expanduser()
    files = sorted(p for p in folder.glob("*.md") if p.is_file())
    if not args.repo:
        print("--issues-dir 需要同时用 --repo 指定代码仓库", file=sys.stderr)
        return 2
    if not files:
        print(f"文件夹里没有 .md 需求文件：{folder}", file=sys.stderr)
        return 2
    outcomes = []
    for path in files:
        print(f"\n======== {path.name} ========", flush=True)
        one = argparse.Namespace(**vars(args))
        one.issue, one.requirement, one.issues_dir = None, str(path), None
        outcomes.append((path.name, cmd_run(one)))
    print("\n======== 汇总 ========")
    for name, code in outcomes:
        print(f"{'完成' if code == 0 else '失败'}  {name}")
    return 1 if any(code for _, code in outcomes) else 0


def preflight(run: Run, ping: bool) -> bool:
    """Fail cheaply before any agent runs. The report is kept with the run either way."""
    base = run.cfg.delivery["base_branch"] or run.state.get("base") or None
    checks = run_preflight(run.cfg, run.state.get("repo_spec"), base, ping=ping)
    run.reports.mkdir(parents=True, exist_ok=True)
    (run.reports / "preflight.md").write_text(render(checks), encoding="utf-8")
    print(render(checks))
    bad = blocking_failures(checks)
    if not bad:
        return True
    print("入口预检未通过，没有启动任何 agent：\n" + "\n".join(f"- {c.name}：{c.evidence}" for c in bad), file=sys.stderr)
    return False


def cmd_wait(args: argparse.Namespace) -> int:
    """Block until the run has ended, then print its summary.

    Meant to be started in the background by a host that wakes a model when a command exits:
    that is the callback for a conversation, with no external API needed.
    """
    from .service import Service

    service = Service(Config.load(Path(args.config).expanduser() if args.config else None))
    target = args.run_dir
    summary = service.wait(Path(target).name if (Path(target).expanduser() / "state.json").is_file() else target,
                           timeout_seconds=args.timeout_seconds)
    print(json.dumps(summary, ensure_ascii=False, indent=1))
    if not summary["finished"]:
        print("等待超时，运行仍在进行；可以再次调用继续等", file=sys.stderr)
        return 124
    return 0 if summary["status"] == "done" else 1


def cmd_serve(args: argparse.Namespace) -> int:
    from .service import Service, serve

    serve(Service(Config.load(Path(args.config).expanduser() if args.config else None)))
    return 0


def cmd_feedback(args: argparse.Namespace) -> int:
    record = ledger.set_feedback(args.run_id, not args.rejected, args.note)
    if record is None:
        print(f"能力记录里没有这次运行：{args.run_id}", file=sys.stderr)
        return 2
    print(f"已记录：{'采纳' if not args.rejected else '退回'} {args.run_id}")
    return 0


def cmd_report(args: argparse.Namespace) -> int:
    print(ledger.report(args.model))
    return 0


def cmd_doctor(args: argparse.Namespace) -> int:
    cfg = Config.load(Path(args.config).expanduser() if args.config else None)
    checks = run_preflight(cfg, args.repo, args.base, ping=not args.no_ping)
    print(render(checks))
    return 1 if blocking_failures(checks) else 0


def cmd_resume(args: argparse.Namespace) -> int:
    cfg = Config.load(Path(args.config).expanduser() if args.config else None)
    if args.agent:
        cfg.agent["preset"] = args.agent
    run_dir = Path(args.run_dir).expanduser()
    if not (run_dir / "state.json").is_file():
        print(f"不是 prforge 的运行目录：{run_dir}", file=sys.stderr)
        return 2
    run = Run(cfg, run_dir)
    if run.state.get("status") == "done" and not args.from_stage:
        print("这个运行已经完成。")
        return 0
    if not preflight(run, ping=False):
        return 2
    return run_and_record(run, start_from=args.from_stage, callback_url=args.callback_url)


def cmd_list(_: argparse.Namespace) -> int:
    root = STATE_ROOT.expanduser() / "runs"
    if not root.is_dir():
        print("还没有运行记录。")
        return 0
    for run_dir in sorted(root.iterdir()):
        state_file = run_dir / "state.json"
        if not state_file.is_file():
            continue
        state = json.loads(state_file.read_text(encoding="utf-8"))
        result = state.get("result") or {}
        target = result.get("prUrl") or state.get("reason") or ""
        print(f"{run_dir.name:<48} {state.get('status', '?'):<7} {state.get('stage', '?'):<18} {target}")
    return 0


def cmd_logs(args: argparse.Namespace) -> int:
    events = Path(args.run_dir).expanduser() / "events.jsonl"
    if not events.is_file():
        print(f"没有事件记录：{events}", file=sys.stderr)
        return 2
    for line in events.read_text(encoding="utf-8").splitlines()[-args.tail:]:
        print(json.loads(line)["message"])
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="prforge", description="Issue in, mergeable PR out.")
    parser.add_argument("--config", help="配置文件路径（默认 ~/.config/prforge/config.toml）")
    parser.add_argument("--version", action="version", version=f"prforge {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("init", help="生成配置模板").set_defaults(func=cmd_init)

    sub.add_parser("serve", help="以 MCP 服务方式运行（标准输入输出），给大模型调用").set_defaults(func=cmd_serve)

    wait = sub.add_parser("wait", help="阻塞到一次运行结束。放到后台运行，结束时宿主会叫醒你：这就是回到对话的回调")
    wait.add_argument("run_dir", help="运行编号或运行目录")
    wait.add_argument("--timeout-seconds", type=int, default=3600)
    wait.set_defaults(func=cmd_wait)

    feedback = sub.add_parser("feedback", help="记录你对一次运行结果的裁决，服务靠这个学习能力边界")
    feedback.add_argument("run_id")
    group = feedback.add_mutually_exclusive_group(required=True)
    group.add_argument("--accepted", action="store_true", help="结果可以采纳")
    group.add_argument("--rejected", action="store_true", help="结果要退回")
    feedback.add_argument("--note", default="", help="原因，退回时必填")
    feedback.set_defaults(func=cmd_feedback)

    report = sub.add_parser("report", help="能力报告：实测的成功率、耗时、失败原因和反馈")
    report.add_argument("--model", help="只看某个模型")
    report.set_defaults(func=cmd_report)

    doctor = sub.add_parser("doctor", help="入口预检：不启动任何 agent，检查环境是否就绪")
    doctor.add_argument("--repo", help="要检查的代码仓库（owner/name 或 git 地址）")
    doctor.add_argument("--base", help="基线分支")
    doctor.add_argument("--no-ping", action="store_true", help="不向模型接口发探测请求")
    doctor.set_defaults(func=cmd_doctor)

    run = sub.add_parser("run", help="从一个 issue 或需求文件开始，跑到可合并的 PR")
    run.add_argument("issue", nargs="?", help="issue 链接、owner/repo#123 或 #123")
    run.add_argument("--requirement", help="改为从需求文件启动")
    run.add_argument("--issues-dir", help="改为处理一个文件夹里的每个 .md 需求文件，逐个交付")
    run.add_argument("--repo", help="代码仓库：owner/name 或 git 地址（issue 不含仓库时必填）")
    run.add_argument("--base", help="基线分支（默认仓库默认分支）")
    run.add_argument("--agent", help="本次运行使用的 agent preset")
    run.add_argument("--no-push", action="store_true", help="只在本地提交，不推送、不建 PR")
    run.add_argument("--no-merge-spec", action="store_true", help="创建规格 PR 但不合并它")
    run.add_argument("--callback-url", help="运行结束后把结果 POST 到这个地址")
    run.add_argument("--task-kind", help="任务类型标签，例如 bugfix / feature / refactor，用于能力统计")
    run.add_argument("--estimated-size", help="预估规模：small / medium / large，用于能力统计")
    run.set_defaults(func=cmd_run)

    resume = sub.add_parser("resume", help="从失败的阶段继续")
    resume.add_argument("run_dir")
    resume.add_argument("--from", dest="from_stage", help="强制从某个阶段重新开始")
    resume.add_argument("--agent")
    resume.add_argument("--callback-url", help="运行结束后把结果 POST 到这个地址")
    resume.set_defaults(func=cmd_resume)

    sub.add_parser("list", help="列出所有运行").set_defaults(func=cmd_list)

    logs = sub.add_parser("logs", help="查看某个运行的事件记录")
    logs.add_argument("run_dir")
    logs.add_argument("--tail", type=int, default=40)
    logs.set_defaults(func=cmd_logs)
    return parser


def main() -> None:
    args = build_parser().parse_args()
    sys.exit(args.func(args))
