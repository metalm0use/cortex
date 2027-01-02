"""Collect the choices and places that belong in a worker's brief."""

from __future__ import annotations

import json
import os
import re
import stat
from pathlib import Path

import claims
import decisions
import files
import places

PATH_WORD = re.compile(r"(?<![\w./-])(?:\./|/)?(?:[\w.-]+/)*[\w.-]+\.[\w-]+")
FOLDER_WORD = re.compile(r"(?<![\w./-])(?:\./|/)?(?:[\w.-]+/)+[\w.-]*")
REPORT_BYTES = 256 * 1024


def read(path: Path, limit: int = REPORT_BYTES) -> str:
    """Old reports and feedback can be missing, or too large to scan whole."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as stream:
            if stat.S_ISREG(os.fstat(fd).st_mode):
                return stream.read(limit).decode("utf-8", errors="replace")
    except OSError:
        pass
    return ""


def subject_of(run, task: dict) -> dict | None:
    """Only the defender benefits from navigation based on the author's brief."""
    if task["kind"] == "work" and not task["debate"]:
        return task
    if task["kind"] == "defend":
        row = run.row("SELECT task FROM debates WHERE id=?", task["debate"])
        return run.task(row["task"]) if row and row["task"] else None
    return None


def inside(word: str, bases: set[Path]) -> list[Path]:
    """Where a word of the brief would lie within the project. The project folder itself says nothing."""
    found = [(base, Path(os.path.normpath(base / word.rstrip(".")))) for base in bases]
    return [path for base, path in found if path != base and path.is_relative_to(base)]


def prepare(run, task: dict, cwd: str) -> dict | None:
    """Read the actual checkout outside the start transaction."""
    subject = subject_of(run, task) if run.config.get("brief_parts") == "on" else None
    if subject is None:
        return None
    num = subject["num"]
    root = Path(cwd).resolve()
    top = claims.top(root)
    base = run.get(f"base.{num}")
    origin = claims.top(base["repo"]) if base else top
    home = origin / root.relative_to(top)
    brief = run.brief_source(num).removesuffix(run.get(f"tail.{num}") or "")
    if subject["feedback"]:
        brief += "\n" + read(run.task_dir(num) / "feedback.md")
    deps = json.loads(subject["deps"])
    earlier, other_roots = earlier_reports(run, deps, home, origin)
    claimed = claims.rows(run, None, num)
    claim_paths = [Path(row["name"]) for row in claimed if row.get("path") != 0]
    cut: list = []
    named = places.named_in(brief, root, other_roots=(home,), cut=cut)
    for path in claim_paths:
        path = top / path
        if path.is_relative_to(root):
            named.append(path.relative_to(root).as_posix())
    locations = places.from_report(earlier, root, other_roots=other_roots, cut=cut) if earlier else []
    section = places.for_brief(root, named, locations, brief=brief, cut=bool(cut)) if named or locations or cut else ""
    path_words = PATH_WORD.findall(brief)
    paths = [folder / name for folder in {home, root} for name in (*named, *path_words)]
    paths.extend(folder / path for folder in {origin, top} for path in claim_paths)
    paths = [Path(os.path.normpath(path)) for path in paths]
    folders = [path for word in FOLDER_WORD.findall(brief) for path in inside(word, {home, root}) if os.path.isdir(path)]
    aliases = {*named, *path_words, *(path.name for path in paths)}
    aliases.update(str(path.relative_to(origin)) for path in paths if path.is_relative_to(origin))
    here = [root / path.relative_to(home) if path.is_relative_to(home) else path for path in folders]
    return {"paths": sorted(files.shown(path) for path in {*paths, *folders}), "names": sorted(files.shown(name) for name in aliases),
            "claims": [row["name"] for row in claimed], "places": section,
            "rules": places.rules(root, named, here)}


def earlier_reports(run, deps: list[int], home: Path, origin: Path) -> tuple[str, tuple[Path, ...]]:
    """Recognise absolute references left by reports from earlier checkouts."""
    reports, roots, left = [], [home], REPORT_BYTES
    for dep in deps:
        if left <= 0:
            break
        text = read(run.task_dir(dep) / "report.md", left)
        left -= len(text.encode("utf-8"))
        reports.append(text)
        kept = run.get(f"kept.{dep}")
        if kept and origin == claims.top(kept["checkout"]):
            roots.append(Path(kept["path"]) / home.relative_to(origin))
    return "\n".join(reports), tuple(roots)


def section(run, task: dict, context: dict) -> str:
    """Render choices under the start lock so a concurrent settlement cannot be missed."""
    link = run.dir / "map.md"
    choices = decisions.worker_section(run, task, context) if not task["debate"] else ""
    return f"\n\n## Added by the engine\n\n{context.get('rules', '')}[Run project map](<{link}>)\n\n" + choices + (
        "\n" if choices and context["places"] else "") + context["places"]


def file_edit(run, num: int) -> None:
    """Keep the current worker's context when only its test settings change."""
    with run.tx():
        task, context = run.task(num), run.get(f"brief_scope.{num}")
        if task["status"] == "running" and context is not None and run.get(f"brief_pending.{num}") is not None:
            run.file_brief(num, parts=section(run, task, context))
        else:
            run.file_brief(num)
