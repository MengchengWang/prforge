"""The run ledger: one line per finished run, the feedback on it, and what they add up to.

This is how the service learns what it is good at. Nothing here guesses: the
report counts what happened, quotes the real rejection reasons, and says
plainly when there is too little data to conclude anything.
"""
from __future__ import annotations

import json
import statistics
import threading
from datetime import datetime, timezone
from pathlib import Path

from .config import STATE_ROOT

LEDGER = STATE_ROOT.expanduser() / "ledger.jsonl"
MIN_SAMPLE = 5
_lock = threading.Lock()

# The prior, used only where the ledger is too thin. Written from a handful of toy-repository runs;
# the report labels it as a prior so it is never mistaken for measurement.
BASELINE = """擅长：单个仓库里一处自洽的改动；需求写明了目标、要改的文件、行为、验收示例和测试命令；
仓库的测试能直接跑起来；不需要人做产品取舍；一个 agent 一次能做完（几个文件、一两百行以内）。
做不好：需求含糊或要靠它做产品决定；和主干已有行为矛盾；架构调整、跨仓库、数据库迁移、界面设计、
性能优化、安全敏感改动；仓库没有可用的测试。
拆分规则：一个子任务对应一份需求，写全目标、目标文件、行为、验收示例、测试命令；
是否并行由调用方判断；同一仓库的并行运行各产出独立分支，后合入的要重新同步主干。
拆到每个子任务都不需要再做决定为止。"""

# Ordered: the first match wins, so put the specific reasons before the general ones.
FAILURE_CLASSES = [
    ("cancelled", ("调用方取消",)),
    ("rework_exhausted", ("反复打回",)),
    ("scope_or_secret", ("疑似密钥", "受保护的路径", "超出了需求和配置允许的范围")),
    ("coverage", ("低于要求的",)),
    ("conflict", ("冲突", "规格含义",)),
    ("checks", ("检查命令",)),
    ("requirement_blocker", ("阻塞项", "现有文件在仓库中不存在")),
    ("preflight", ("入口预检",)),
    ("environment", ("运行环境有问题", "退出码 127", "检查命令本身",)),
    ("tool_bug", ("工具自身出错", "工具自身的缺陷", "未知的阶段")),
]


def failure_class(reason: str) -> str:
    for name, markers in FAILURE_CLASSES:
        if any(marker in reason for marker in markers):
            return name
    return "other"


def append(record: dict, path: Path | None = None) -> None:
    path = path or LEDGER
    path.parent.mkdir(parents=True, exist_ok=True)
    with _lock, path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(record, ensure_ascii=False) + "\n")


def load(path: Path | None = None) -> list[dict]:
    path = path or LEDGER
    if not path.is_file():
        return []
    records = []
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            records.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return records


def set_feedback(run_id: str, accepted: bool, note: str, path: Path | None = None) -> dict | None:
    """Record the caller's verdict on a delivered result and rewrite that ledger line."""
    path = path or LEDGER
    with _lock:
        records = load(path)
        for record in reversed(records):
            if record.get("run_id") == run_id:
                record["feedback"] = {"accepted": accepted, "note": note, "at": datetime.now(timezone.utc).isoformat()}
                path.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in records), encoding="utf-8")
                return record
    return None


def _median(values: list[float]) -> float | None:
    return round(statistics.median(values), 1) if values else None


def stats(records: list[dict], model: str | None = None) -> dict:
    rows = [r for r in records if model is None or r.get("model") == model]
    buckets: dict[str, dict] = {}
    for r in rows:
        key = f"{r.get('model') or '?'} / {r.get('estimated_size') or '未标注'}"
        bucket = buckets.setdefault(key, {"runs": 0, "done": 0, "minutes": [], "failures": {}})
        bucket["runs"] += 1
        if r.get("outcome") == "done":
            bucket["done"] += 1
        elif r.get("outcome") == "cancelled":
            bucket["cancelled"] = bucket.get("cancelled", 0) + 1
        else:
            name = r.get("failure_class") or "other"
            bucket["failures"][name] = bucket["failures"].get(name, 0) + 1
        if r.get("minutes") is not None:
            bucket["minutes"].append(r["minutes"])
    failures: dict[str, list[str]] = {}
    for r in rows:
        if r.get("outcome") not in ("done", "cancelled"):
            failures.setdefault(r.get("failure_class") or "other", []).append(r.get("reason") or "")
    feedback = [r["feedback"] for r in rows if r.get("feedback")]
    return {
        "runs": len(rows), "models": sorted({r.get("model") or "?" for r in rows}),
        "buckets": {k: {"runs": v["runs"], "done_rate": round(v["done"] / v["runs"], 2),
                        "median_minutes": _median(v["minutes"]), "cancelled": v.get("cancelled", 0), "failures": v["failures"]}
                    for k, v in sorted(buckets.items())},
        "failure_examples": {k: [x[:200] for x in v[:3]] for k, v in sorted(failures.items())},
        "feedback": {"accepted": sum(1 for f in feedback if f["accepted"]),
                     "rejected": sum(1 for f in feedback if not f["accepted"]),
                     "notes": [f["note"][:200] for f in feedback if f["note"]][:10]},
    }


def report(model: str | None = None, records: list[dict] | None = None) -> str:
    s = stats(records if records is not None else load(), model)
    lines = ["# prforge 能力报告", "", f"数据：{s['runs']} 次已结束的运行；模型：{', '.join(s['models']) or '无'}", ""]
    if not s["buckets"]:
        lines += ["还没有任何运行记录。下面只有先验，不是实测："]
    else:
        lines += ["## 按模型和任务规模", "", "| 模型 / 规模 | 次数 | 完成率 | 中位耗时（分钟） | 失败原因 |", "|---|---|---|---|---|"]
        for key, b in s["buckets"].items():
            note = "" if b["runs"] >= MIN_SAMPLE else "（样本少，仅供参考）"
            failures = "、".join(f"{k} {v}" for k, v in b["failures"].items()) or "无"
            if b["cancelled"]:
                failures += f"；调用方取消 {b['cancelled']} 次（不计入失败）"
            lines.append(f"| {key} | {b['runs']}{note} | {b['done_rate']:.0%} | {b['median_minutes']} | {failures} |")
        if s["failure_examples"]:
            lines += ["", "## 失败原因（原文摘录）", ""]
            for name, examples in s["failure_examples"].items():
                lines.append(f"- **{name}**")
                lines += [f"  - {example}" for example in examples if example]
        f = s["feedback"]
        lines += ["", "## 调用方的反馈", "", f"采纳 {f['accepted']} 次，退回 {f['rejected']} 次。"
                  + ("".join(f"\n- {n}" for n in f["notes"]) if f["notes"] else "")]
    thin = not s["runs"] or any(b["runs"] < MIN_SAMPLE for b in s["buckets"].values())
    if thin:
        lines += ["", "## 先验（数据不足，以此为准，并用实测替换）", "", BASELINE]
    return "\n".join(lines) + "\n"
