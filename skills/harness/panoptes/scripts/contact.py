"""The thread the user talks to (the contact) is part of the run: who it was, and what it used.

Noting it writes one row and may never fail a command. Counting it only reads, prints totals and fixed labels, and is
never held against a limit.
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import time
from collections import Counter, defaultdict
from contextlib import closing
from pathlib import Path

import limits
import spend
from panes import codex_sessions
from store import LIVE

SESSION = re.compile(r"[A-Za-z0-9-]{8,64}")  # It goes into a file pattern.
AFTER = 3600  # seconds after the finish in which a mere look still belongs to the run
# Commands that steer a run, or send it something. Whoever types one outside a pane is its contact.
SENDS = frozenset("start say decide stop resume add edit accept revise move cancel park wake merge finish scale pause "
                  "settle ask check debate trust keys pin release".split())
# Looking is not leading: these count only for a run of the folder typed in and left unnamed, or once already noted.
LOOKS = frozenset("status spend board brief show files tests look claims attach digest".split())
EITHER = {"limit": ("specs", "standing"), "pace": ("every", "use_up", "off")}  # Send with any of these, else a look.
SHARED = "One session may serve several runs at once: such calls are counted in each of them."


def session() -> tuple[str, str] | None:
    """(vendor, session ID) of the agent's shell that is typing outside every pane, or None."""
    if os.environ.get("CORTEX_ORCH_PANE"):
        return None
    for vendor, name in (("claude", "CLAUDE_CODE_SESSION_ID"), ("codex", "CODEX_THREAD_ID")):
        if SESSION.fullmatch(ident := os.environ.get(name, "")):
            return vendor, ident
    return None


def note(folder: Path, sends: bool, named: bool, starts: bool = False) -> None:
    """Remember the typing session as this run's contact. Quiet: whatever goes wrong, the command has been done."""
    try:
        found = session()
        if not found or not (folder / "state.db").is_file():
            return
        with closing(sqlite3.connect(folder / "state.db", timeout=2, isolation_level=None)) as db:
            key, now = ":".join(found), time.time()
            db.execute("BEGIN IMMEDIATE")
            get = lambda name: json.loads(next(iter(db.execute("SELECT value FROM kv WHERE key=?", (name,))), ["null"])[0])
            known = get("contacts") or {}
            own = db.execute("SELECT 1 FROM panes WHERE session=? UNION SELECT 1 FROM tasks WHERE session=?",
                             (found[1], found[1])).fetchone()
            here = not named and Path.cwd().resolve().is_relative_to(Path(spend.settings(folder)["cwd"]).resolve())
            status = get("status")  # finished_at stays set when the run is resumed.
            ended = (get("finished_at") if status == "finished" else
                     db.execute("SELECT max(at) FROM events").fetchone()[0] if status == "stopped" else None)
            late = ended and now > ended + AFTER  # Or a command next week counts the week.
            if own or late or not (sends or key in known or here):
                db.execute("ROLLBACK")
                return
            # Whoever started the run is noted only once it is up, so it counts from the run's start.
            known[key] = {"first": known.get(key, {}).get("first", 0 if starts else now), "last": now}
            db.execute("INSERT OR REPLACE INTO kv VALUES ('contacts',?)", (json.dumps(known),))
            db.execute("COMMIT")
    except Exception:  # noqa: BLE001 - never a reason for a command to fail.
        return


def sends(command: str, args) -> bool | None:
    """Whether this command acts on its run (True), only looks at it (False), or says nothing about who leads (None)."""
    if command in EITHER:
        return any(getattr(args, name, None) for name in EITHER[command])
    return True if command in SENDS else False if command in LOOKS else None


# -- counting --------------------------------------------------------------
def claude_projects() -> Path:
    return Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude") / "projects"


def logs_of(vendor: str, ident: str, codex: dict) -> tuple[list[Path], list[Path]]:
    """(the session's own logs, its helpers' logs)."""
    if vendor == "codex":
        return codex.get(ident, []), []
    own = sorted(claude_projects().glob(f"*/{ident}.jsonl"))
    return own, [path for log in own for path in sorted((log.with_suffix("") / "subagents").rglob("*.jsonl"))]


def span(folder: Path) -> tuple[float, float | None, float]:
    """(start, finish or None, when it last did anything) of the run."""
    with closing(spend.read_only(folder)) as db:
        first, last = db.execute("SELECT min(at), max(at) FROM events").fetchone()
        kv = {row["key"]: json.loads(row["value"]) for row in
              db.execute("SELECT * FROM kv WHERE key IN ('status', 'finished_at')")}
    start = first or (folder / "run.json").stat().st_mtime
    status, finished = kv.get("status"), kv.get("finished_at")
    if status == "active":
        return start, None, time.time()
    finished = finished if status == "finished" else None  # One resumed and stopped again is not at its old finish.
    return start, finished, finished or last or start


def recorded(folder: Path) -> dict:
    with closing(spend.read_only(folder)) as db:
        row = db.execute("SELECT value FROM kv WHERE key='contacts'").fetchone()
    return (json.loads(row[0]) if row else None) or {}


def pane_sessions(folder: Path) -> set[str]:
    with closing(spend.read_only(folder)) as db:
        return {row[0] for row in db.execute("SELECT session FROM panes WHERE session IS NOT NULL")}


def count(folder: Path, extra: str | None = None, counted: set | None = None) -> dict | None:
    """What the contact and its helpers used during this run, or None when nobody is known.

    `extra` is a session named by hand, for a run from before contacts were noted. Nothing is written.
    """
    if extra is not None and not SESSION.fullmatch(extra):
        raise spend.Problem("That is not a session ID.")
    known = {tuple(key.split(":", 1)): times for key, times in recorded(folder).items()}
    notes, codex = [], spend.codex_logs() if codex_sessions().is_dir() else {}
    if extra is not None:
        if extra in pane_sessions(folder):
            notes.append("The session named is one of this run's own panes, so it is counted above and not as its contact.")
        elif not any(ident == extra for _, ident in known):
            vendor = "codex" if extra in codex else "claude"
            if not logs_of(vendor, extra, codex)[0]:
                raise spend.Problem("No session log with that ID is on this machine.")
            known[vendor, extra] = {}
    if not known and not notes:
        return None
    start, finish, latest = span(folder)
    weights = spend.settings(folder).get("spend_weights") or spend.WEIGHTS
    counted, missed, unread = set() if counted is None else counted, Counter(), 0
    totals = defaultdict(lambda: [0, 0, 0, 0, 0])
    found = [(key, times, logs_of(*key, codex)) for key, times in sorted(known.items())]
    # Every session's own log first: a call that a helper's log copied belongs to the contact.
    for part, who in enumerate(("contact", "contact's helpers")):
        for (vendor, _), times, logs in found:
            begin, end = max(start, times.get("first", 0)), max(latest if finish is None else finish, times.get("last", 0))
            if part == 0 and not logs[0]:
                unread += 1
            for path in logs[part]:
                try:
                    calls = (spend.codex_calls(path, missed) if vendor == "codex"
                             else spend.claude_calls(path, missed, sidechain=bool(part)))
                    for at, model, _, counts, *ident in calls:
                        if not begin <= at <= end or ident and ident[0] in counted:
                            continue
                        counted.update(ident)
                        key = (who, vendor, model)
                        totals[key] = [a + b for a, b in zip(totals[key], (1, *counts))]
                except OSError:
                    unread += 1
    rows = []
    for (who, vendor, model), (calls, *counts) in sorted(totals.items()):
        weight = spend.weight_of(weights, model)
        rows.append({"who": who, "vendor": vendor, "model": model, "calls": calls, **dict(zip(spend.FIELDS, counts)),
                     "weighted": sum(w * n for w, n in zip(weight, counts)) if weight else None})
    if unread:
        notes.append(f"{unread} of the contact's logs could not be read here, so this is at least what it used.")
    notes += [f"{number} {what} in the contact's logs" for what, number in sorted(missed.items())]
    if any(vendor == "codex" for vendor, _ in known):
        notes.append("Helpers of a Codex contact are not counted.")
    if not rows and not unread:
        notes.append("No call of the contact fell inside this run's time.")
    return {"sessions": len(known), "rows": rows, "notes": [*notes, SHARED]}


def amount(row: dict) -> str:
    if row["weighted"] is None:
        return "tokens counted, but no weights for this model"
    return limits.amount(row["vendor"], limits.units(row["vendor"], row["weighted"]))


def text(data: dict) -> list[str]:
    """The lines under `orch spend`, apart from the run's total."""
    out = ["", "Outside the run's total, never counted against a limit:"]
    out.append(f"  {'who / model':<40}{'calls':>7}" + "".join(f"{name.replace('_', ' '):>14}" for name in spend.FIELDS)
               + "  weighted")
    for row in data["rows"]:
        out.append(f"  {row['who'] + ' ' + row['model']:<40}{row['calls']:>7,}"
                   + "".join(f"{row[name]:>14,}" for name in spend.FIELDS) + f"  {amount(row)}")
    return out + [f"- {note}" for note in data["notes"]]


def lines(folder: Path) -> list[str]:
    """The same in short, for `orch limit`."""
    try:
        data = count(folder)
    except (spend.Problem, OSError, sqlite3.Error, ValueError, KeyError, TypeError):
        return ["contact: its use could not be read"]
    if not data:
        return []
    return [*(f"{row['who']}: {amount(row)} on {row['model']}, {row['calls']:,} calls; not counted against any limit"
              for row in data["rows"]), *data["notes"]]
