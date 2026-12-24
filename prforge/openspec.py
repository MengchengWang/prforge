"""OpenSpec CLI wrapper plus the document checks the pipeline relies on."""
from __future__ import annotations

import hashlib
import re
import shlex
from pathlib import Path

from .shell import run

PLACEHOLDER = re.compile(r"\b(?:TBD|TODO|PLACEHOLDER)\b|待补充|待完善", re.I)


class OpenSpec:
    def __init__(self, command: str, repo: Path):
        self.command = command
        self.repo = repo

    def __call__(self, *args: str, timeout: float = 180) -> str:
        script = f"{self.command} {shlex.join(args)}"
        result = run(["bash", "-c", script], cwd=self.repo, timeout=timeout)
        return result.out

    @property
    def config(self) -> Path:
        return self.repo / "openspec" / "config.yaml"


class Change:
    """Paths and content checks for one change's documents."""

    def __init__(self, repo: Path, change_id: str):
        self.repo = repo
        self.id = change_id
        self.dir = repo / "openspec" / "changes" / change_id
        self.design_candidates = [
            self.dir / "design.md",
            repo / "openspec" / "designs" / f"{change_id}.md",
            repo / "openspec" / "designs" / change_id / "design.md",
        ]

    @property
    def design(self) -> Path:
        return next((p for p in self.design_candidates if p.is_file()), self.design_candidates[0])

    @property
    def tasks(self) -> Path:
        return self.dir / "tasks.md"

    @property
    def spec_files(self) -> list[Path]:
        specs = self.dir / "specs"
        return sorted(specs.rglob("*.md")) if specs.is_dir() else []

    def documents(self) -> dict[str, str]:
        """Relative path -> content for every non-empty document; raises on a missing one."""
        docs: dict[str, str] = {}
        missing: list[str] = []
        for path in [self.dir / "proposal.md", self.design, self.tasks]:
            rel = path.relative_to(self.repo).as_posix()
            if path.is_file() and path.read_text(encoding="utf-8").strip():
                docs[rel] = path.read_text(encoding="utf-8")
            else:
                missing.append(rel)
        specs = [p for p in self.spec_files if p.read_text(encoding="utf-8").strip()]
        if not specs:
            missing.append(f"openspec/changes/{self.id}/specs/**/*.md")
        docs.update({p.relative_to(self.repo).as_posix(): p.read_text(encoding="utf-8") for p in specs})
        if missing:
            raise ValueError("OpenSpec 必需文档缺失或为空：\n- " + "\n- ".join(missing))
        return docs

    def spec_hash(self) -> str:
        """Hash of the spec documents, ignoring task checkbox state so ticking tasks is not a spec change."""
        digest = hashlib.sha256()
        for name, content in sorted(self.documents().items()):
            if name.endswith("tasks.md"):
                content = re.sub(r"\[[ xX]\]", "[ ]", content)
            digest.update(name.encode() + b"\0" + content.encode() + b"\0")
        return digest.hexdigest()

    def task_stats(self) -> dict:
        text = self.tasks.read_text(encoding="utf-8") if self.tasks.is_file() else ""
        marks = re.findall(r"(?im)^\s*(?:[-*+]|\d+\.)\s+\[([ xX])\]", text)
        return {
            "total": len(marks),
            "completed": sum(1 for m in marks if m.lower() == "x"),
            "pending": sum(1 for m in marks if m == " "),
        }

    def placeholders(self) -> list[str]:
        found = []
        for name, content in self.documents().items():
            match = PLACEHOLDER.search(content)
            if match:
                found.append(f"{name} 含占位内容「{match.group(0)}」")
        return found

    def allowed_prefixes(self, extra: list[str] | None = None) -> tuple[str, ...]:
        prefixes = [
            f"openspec/changes/{self.id}/",
            f"openspec/designs/{self.id}.md",
            f"openspec/designs/{self.id}/",
        ]
        return tuple(prefixes + list(extra or []))

    def archived_dirs(self) -> list[Path]:
        # Only a directory that actually holds the change counts; a move can leave empty shells behind.
        archive = self.repo / "openspec" / "changes" / "archive"
        return sorted(p for p in archive.glob(f"*{self.id}") if (p / "proposal.md").is_file()) if archive.is_dir() else []


def change_documents(change_dir: Path) -> dict[str, str]:
    """Every document of a change directory by name, with task checkbox state normalized away.

    Used to prove that archiving moved the documents rather than losing or altering them.
    """
    docs: dict[str, str] = {}
    for name in ("proposal.md", "design.md", "tasks.md"):
        path = change_dir / name
        if path.is_file():
            text = path.read_text(encoding="utf-8")
            docs[name] = re.sub(r"\[[ xX]\]", "[ ]", text) if name == "tasks.md" else text
    specs = change_dir / "specs"
    if specs.is_dir():
        for path in sorted(specs.rglob("*.md")):
            docs[path.relative_to(change_dir).as_posix()] = path.read_text(encoding="utf-8")
    return docs


def git_changed_paths(repo: Path) -> list[str]:
    result = run(["git", "status", "--porcelain", "--untracked-files=all"], cwd=repo)
    paths = []
    for line in result.stdout.splitlines():
        if not line:
            continue
        path = line[3:].strip().strip('"')
        if " -> " in path:
            path = path.split(" -> ", 1)[1]
        paths.append(path)
    return paths
