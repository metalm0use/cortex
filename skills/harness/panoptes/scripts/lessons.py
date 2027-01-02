"""Lessons for later runs: what a report puts under `## Worth remembering`.

They are kept with the run's state, written in the report's own transaction, so a
report filed twice or cut off half way neither loses nor doubles one. `lessons.md`
in the run folder is written from here and never read back. The lead stores them,
or says why not, before the run ends.
"""

from __future__ import annotations

import hashlib
import re
import time

from store import Run, write_atomic

HEADING = re.compile(r"(#{1,6})[ \t]+worth remembering\b[ \t:#]*$", re.I)
FENCE = re.compile(r" {0,3}(`{3,}|~{3,})")
NOTHING = ("none", "nothing", "n/a")


def fenced(line: str, fence: str) -> str:
    """The code fence that is open after this line, or ''."""
    mark = FENCE.match(line)
    if not fence:
        return mark[1] if mark else ""
    closes = mark and mark[1].startswith(fence) and line.strip() == mark[1]
    return "" if closes else fence


def sections(text: str) -> str:
    """What stands under the heading, up to the next one of its level or higher. A heading inside code is just code."""
    kept, level, fence = [], 0, ""
    for line in text.splitlines():
        if not fence:
            heading = re.match(r"(#{1,6})[ \t]", line)
            if heading and level and len(heading[1]) <= level:
                level = 0
                kept.append("")
            if not level and (found := HEADING.match(line)):
                level = len(found[1])
                continue
        fence = fenced(line, fence)
        if level:
            kept.append(line)
    return "\n".join(kept)


def split(section: str) -> list[str]:
    """One lesson per list item or paragraph, so a later report that repeats some and adds one adds only that one."""
    parts: list[list[str]] = []
    fence, blank = "", True
    for line in section.splitlines():
        new = not fence and (re.match(r"([-*+]|\d+[.)])[ \t]", line)
                             or blank and line[:1].strip() and not FENCE.match(line))
        if new or not parts:
            parts.append([])
        parts[-1].append(line)
        fence = fenced(line, fence)
        blank = not fence and not line.strip()
    found = ["\n".join(part).strip() for part in parts]
    return [text for text in found if text and text.strip("-*+ .").lower() not in NOTHING]


def every(run: Run) -> list[dict]:
    return run.get("lessons", [])


def waiting(run: Run) -> list[dict]:
    """Those the lead has not dealt with."""
    done = {key for answer in run.get("remembered", []) for key in answer["keys"]}
    return [item for item in every(run) if item["key"] not in done]


def copy(run: Run, num: int, report: str) -> None:
    """Take a report's lessons over. Call it in the transaction that files the report."""
    with run.tx():
        known = every(run)
        have = {item["key"] for item in known}
        for text in split(sections(report)):
            key = f"T{num}:{hashlib.sha1(' '.join(text.split()).encode('utf-8', 'replace')).hexdigest()[:12]}"
            if key not in have:
                have.add(key)
                known.append({"key": key, "task": num, "at": time.time(), "text": text})
                run.keep()
        run.set("lessons", known)


def stamp(at: float) -> str:
    return time.strftime("%Y-%m-%d %H:%M", time.localtime(at))


def grouped(items: list[dict]) -> list[list[dict]]:
    """Group the same words, preserving the first spelling and all report keys."""
    groups = {}
    for item in items:
        text = re.sub(r"^(?:[-*+]|\d+[.)])[ \t]+", "", item["text"])
        groups.setdefault(" ".join(text.split()).casefold(), []).append(item)
    return list(groups.values())


def tasks(items: list[dict]) -> str:
    return ", ".join(f"T{num}" for num in sorted({item["task"] for item in items}))


def write(run: Run) -> None:
    """Bring `lessons.md` up to date. Safe to call at any time."""
    if not every(run):
        return
    lines = [f"# Lessons: {run.name}", ""]
    groups = grouped(every(run))
    for group in groups:
        first = group[0]
        titles = dict.fromkeys(task["title"] for num in sorted({item["task"] for item in group})
                               if (task := run.task(num)))
        lines += [f"## {tasks(group)}, {stamp(first['at'])}: {', '.join(titles)}", "", first["text"], ""]
    if run.get("remembered"):
        lines += ["# What the lead did with them", ""]
        for answer in run.get("remembered"):
            keys = set(answer["keys"])
            count = sum(any(item["key"] in keys for item in group) for group in groups)
            lines.append(f"- {stamp(answer['at'])}, {count} lessons: {answer['said']}")
    text = "\n".join(lines).rstrip() + "\n"
    path = run.dir / "lessons.md"
    if not path.is_file() or path.read_text(encoding="utf-8") != text:
        write_atomic(path, text)


def listed(run: Run, items: list[dict]) -> str:
    keys = {item["key"] for item in items}
    return "\n".join(f"[{tasks(group)}] {group[0]['text']}" for group in grouped(every(run))
                     if any(item["key"] in keys for item in group))


def before_finish(run: Run, said: str) -> tuple[str, str]:
    """Return a refusal or a notice. An answer closes all open lessons, even on the first call."""
    with run.tx(durable=True):
        open_, shown = waiting(run), set(run.get("lessons_shown", []))
        unseen = [item for item in open_ if item["key"] not in shown]
        if unseen:  # Recorded here, outside the refusal, which would undo it.
            run.set("lessons_shown", sorted(shown | {item["key"] for item in open_}))
        if said and open_:
            run.set("remembered", [*run.get("remembered", []),
                                   {"at": time.time(), "said": said, "keys": [item["key"] for item in open_]}])
    write(run)
    if not unseen:
        return "", ""
    if said:
        return "", f"Lessons shown by this finish, also in {run.dir / 'lessons.md'}:\n\n{listed(run, unseen)}"
    return (f"Lessons nobody has stored yet, also in {run.dir / 'lessons.md'}:\n\n{listed(run, open_)}\n\nStore what is worth keeping for "
            "later runs, then run `orch finish \"...\" --remembered \"what you stored, or why nothing\"`.", "")


def for_brief(run: Run, room: int = 2500) -> str:
    """The open ones, for a lead that has just taken over. Short enough to survive the cut after a compaction."""
    open_ = waiting(run)
    if not open_:
        return ""
    text = listed(run, open_)
    if len(text) > room:
        text = f"{text[:room]}\n... cut; read the rest in the file."
    return (f"# Lessons not dealt with\n\nAll of them are in {run.dir / 'lessons.md'}. Store them, then give "
            f"`orch finish` --remembered \"what you stored, or why nothing\".\n\n{text}")
