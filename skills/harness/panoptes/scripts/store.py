"""Run state on disk. SQLite keeps it consistent across hooks, panes and the supervisor."""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import sqlite3
import time
import weakref
from pathlib import Path

import limits
import policy

SCHEMA = """
CREATE TABLE IF NOT EXISTS kv (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS tasks (
  num INTEGER PRIMARY KEY AUTOINCREMENT,
  title TEXT NOT NULL,
  pool TEXT NOT NULL,
  model TEXT, effort TEXT,
  work_kind TEXT, work_by TEXT, ran_model TEXT, ran_effort TEXT,
  status TEXT NOT NULL DEFAULT 'queued',
  kind TEXT NOT NULL DEFAULT 'work',
  debate INTEGER,
  deps TEXT NOT NULL DEFAULT '[]',
  cwd TEXT NOT NULL,
  worktree INTEGER NOT NULL DEFAULT 0,
  crashes INTEGER NOT NULL DEFAULT 0,
  revisions INTEGER NOT NULL DEFAULT 0,
  feedback TEXT,
  expect REAL, due REAL, overdue INTEGER NOT NULL DEFAULT 0,
  progress TEXT, progressed REAL, waiting TEXT,
  parking REAL, wake REAL, wake_on INTEGER, wake_room REAL,
  session TEXT, session_tokens INTEGER NOT NULL DEFAULT 0,
  pane TEXT, summary TEXT,
  created REAL NOT NULL, changed REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS panes (
  name TEXT PRIMARY KEY,
  pane_id TEXT NOT NULL,
  role TEXT NOT NULL,
  agent TEXT NOT NULL,
  model TEXT, effort TEXT,
  task INTEGER,
  status TEXT NOT NULL DEFAULT 'starting',
  detail TEXT NOT NULL DEFAULT '',
  session TEXT, transcript TEXT,
  tokens INTEGER NOT NULL DEFAULT 0,
  nags INTEGER NOT NULL DEFAULT 0,
  blocks INTEGER NOT NULL DEFAULT 0,
  failures INTEGER NOT NULL DEFAULT 0,
  retry_at REAL, rang REAL NOT NULL DEFAULT 0, warned REAL NOT NULL DEFAULT 0,
  exit_code INTEGER,
  started REAL NOT NULL, seen REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS messages (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  dest TEXT NOT NULL, sender TEXT NOT NULL, body TEXT NOT NULL,
  created REAL NOT NULL, delivered REAL, handled REAL
);
CREATE TABLE IF NOT EXISTS debates (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  task INTEGER, subject TEXT NOT NULL,
  round INTEGER NOT NULL DEFAULT 1, max_rounds INTEGER NOT NULL,
  stage TEXT NOT NULL DEFAULT 'attack',
  outcome TEXT, created REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS claims (
  task INTEGER NOT NULL, name TEXT NOT NULL, why TEXT NOT NULL DEFAULT '',
  asked REAL NOT NULL, held REAL, behind INTEGER, note TEXT,
  path INTEGER, scope TEXT, scope_before TEXT,
  PRIMARY KEY (task, name)
);
CREATE TABLE IF NOT EXISTS events (
  id INTEGER PRIMARY KEY AUTOINCREMENT, at REAL NOT NULL, kind TEXT NOT NULL, body TEXT NOT NULL
);
"""

# Pane states in which the process is still expected to be alive.
LIVE = ("starting", "busy", "idle", "attention", "stalled", "retiring")
SIGNED_OUT = "signed out"  # In a stalled pane's detail.
IDLE = "The orch is idle, with nothing queued and the goal still open."  # The one need of the orch that any answer ends.
SIGN_IN = {"claude": "Run `claude` in any terminal and type /login.", "codex": "Run `codex login` in any terminal."}
OWED = ("review", "blocked", "failed")  # Finished by the worker; the orch must act.


def home() -> Path:
    if os.environ.get("CORTEX_ORCH_HOME"):
        return Path(os.environ["CORTEX_ORCH_HOME"])
    state = os.environ.get("XDG_STATE_HOME") or Path.home() / ".local" / "state"
    return Path(state) / "cortex" / "orch"


def quoted(body: str, sender: str = "") -> str:
    """Quote every continuation of T3 mail, and header-like lines in other mail."""
    first, *rest = body.splitlines() or [""]
    return "\n".join([first, *("> " + line if sender == "t3" or re.match(r"[^\w\[]*\[\s*from\b", line, re.I)
                              else line for line in rest)])


def flush_path(path: Path) -> None:
    """Make a file, or a folder's list of names, survive a power cut."""
    handle = os.open(path, os.O_RDONLY)
    try:
        os.fsync(handle)
    finally:
        os.close(handle)


def digest(path: Path) -> str | None:
    """A short name for what a file holds, or None when there is none."""
    return hashlib.sha1(path.read_bytes()).hexdigest()[:12] if path.is_file() else None


def make_dirs(path: Path) -> None:
    missing = []
    while not path.exists():
        missing.append(path)
        path = path.parent
    for folder in reversed(missing):
        folder.mkdir(exist_ok=True)
        flush_path(folder.parent)


def write_atomic(path: Path, text: str, flush: bool = True) -> None:
    """Replace a file in one step. `flush=False` is only for copies of the state that are rewritten all the time."""
    make_dirs(path.parent)
    temp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    with open(temp, "w", encoding="utf-8") as handle:
        handle.write(text)
        if flush:  # Before the rename, or a power cut can leave the new name on an empty file.
            handle.flush()
            os.fsync(handle.fileno())
    os.replace(temp, path)
    if flush:
        flush_path(path.parent)


def append(path: Path, text: str) -> None:
    """Add to a file and have it on disk before going on."""
    make_dirs(path.parent)
    new = not path.exists()
    with open(path, "a", encoding="utf-8") as handle:
        handle.write(text)
        handle.flush()
        os.fsync(handle.fileno())
    if new:
        flush_path(path.parent)


# Rewritten by nearly every pass. A change to one of these alone is not worth a flush.
VOLATILE = ("heartbeat", "synced", "capacity", "strain", "holds", "patrolled", "suspects", "work", "calm", "usage.claude",
            "usage.codex")


class Run:
    def __init__(self, path: Path):
        self.dir = path
        self.name = path.name
        self.config = json.loads((path / "run.json").read_text(encoding="utf-8"))
        self.db = sqlite3.connect(path / "state.db", timeout=30, isolation_level=None)
        weakref.finalize(self, self.db.close)  # Short-lived Run objects own their connections too.
        self.db.row_factory = sqlite3.Row
        self._keep = False  # The open transaction has to be flushed once it commits.
        self._after: list = []  # What the open transaction does once it has committed.
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=NORMAL")
        self.db.executescript(SCHEMA)
        task_columns = {row["name"] for row in self.db.execute("PRAGMA table_info(tasks)")}
        for column, kind in (("wake_room", "REAL"), ("work_kind", "TEXT"), ("work_by", "TEXT"),
                             ("ran_model", "TEXT"), ("ran_effort", "TEXT")):
            if column not in task_columns:
                with contextlib.suppress(sqlite3.OperationalError):
                    self.db.execute(f"ALTER TABLE tasks ADD COLUMN {column} {kind}")
        claim_columns = {row["name"] for row in self.db.execute("PRAGMA table_info(claims)")}
        for column, kind in (("path", "INTEGER"), ("scope", "TEXT"), ("scope_before", "TEXT")):
            if column not in claim_columns:
                with contextlib.suppress(sqlite3.OperationalError):
                    self.db.execute(f"ALTER TABLE claims ADD COLUMN {column} {kind}")
        if "handled" not in {row["name"] for row in self.db.execute("PRAGMA table_info(messages)")}:
            # A run started by an older version. Another process may add the column first.
            with contextlib.suppress(sqlite3.OperationalError):
                self.db.execute("ALTER TABLE messages ADD COLUMN handled REAL")
                self.db.execute("UPDATE messages SET handled=delivered")
        if self.db.execute("PRAGMA user_version").fetchone()[0] < 1:
            # Older versions never marked task mail handled. What they delivered must not be replayed.
            with contextlib.suppress(sqlite3.OperationalError), self.tx():
                if self.db.execute("PRAGMA user_version").fetchone()[0] < 1:
                    self.db.execute("UPDATE messages SET handled=delivered WHERE dest<>'orch' AND handled IS NULL")
                    self.db.execute("PRAGMA user_version=1")

    @contextlib.contextmanager
    def tx(self, durable: bool = False):
        """One write transaction. Nested use joins the outer one.

        `durable` is for what nobody could reproduce: it is on disk when this returns, so a power cut keeps it.
        SQLite cannot raise the safety level inside a transaction, so a durable part of an ordinary one is
        flushed straight after the outer one commits.
        """
        if self.db.in_transaction:
            self._keep = self._keep or durable
            yield
            return
        self._keep, self._after = False, []
        try:
            if durable:
                self.db.execute("PRAGMA synchronous=FULL")
            self.db.execute("BEGIN IMMEDIATE")
            yield
            self.db.execute("COMMIT")
        except BaseException:
            self._after = []
            if self.db.in_transaction:
                self.db.execute("ROLLBACK")
            raise
        finally:
            if durable:
                self.db.execute("PRAGMA synchronous=NORMAL")
        after, self._after = self._after, []
        if self._keep and not durable:
            self.flush()
        for act in after:
            act()

    def after(self, act) -> None:
        """Do what cannot be taken back only once the open transaction has committed; now, if none is open."""
        if self.db.in_transaction:
            self._after.append(act)
        else:
            act()

    def keep(self) -> None:
        """What was just written has to survive a power cut."""
        if self.db.in_transaction:
            self._keep = True
        else:
            self.flush()

    def flush(self) -> None:
        """One FULL commit, which also saves every earlier one in the log. It writes, as an empty one flushes nothing."""
        with self.tx(durable=True):
            self.set("synced", self.get("synced", 0) + 1)

    def fingerprint(self) -> list:
        """Changes whenever something worth keeping does, so the minute's flush can be skipped when nothing has."""
        marks = ",".join("?" * len(VOLATILE))
        return [self.rows(sql, *args) for sql, args in (
            ("SELECT * FROM tasks", ()), ("SELECT * FROM debates", ()), ("SELECT * FROM claims", ()),
            ("SELECT name, status, task, session FROM panes", ()),
            ("SELECT count(*) AS n, max(id) AS last, count(delivered) AS read, count(handled) AS closed FROM messages", ()),
            ("SELECT max(id) AS last FROM events", ()),
            (f"SELECT * FROM kv WHERE key NOT IN ({marks})", VOLATILE))]

    # -- small helpers -------------------------------------------------
    def rows(self, sql: str, *args) -> list[dict]:
        return [dict(row) for row in self.db.execute(sql, args)]

    def row(self, sql: str, *args) -> dict | None:
        found = self.db.execute(sql, args).fetchone()
        return dict(found) if found else None

    def get(self, key: str, default=None):
        found = self.db.execute("SELECT value FROM kv WHERE key=?", (key,)).fetchone()
        return json.loads(found[0]) if found else default

    def set(self, key: str, value) -> None:
        self.db.execute("INSERT OR REPLACE INTO kv VALUES (?,?)", (key, json.dumps(value)))

    def update(self, table: str, key: str, ident, **values) -> None:
        columns = ", ".join(f"{name}=?" for name in values)
        self.db.execute(f"UPDATE {table} SET {columns} WHERE {key}=?", (*values.values(), ident))

    def log(self, kind: str, body: str) -> int:
        """Returns the row number, which orders events whatever the clock does."""
        seq = self.db.execute("INSERT INTO events (at,kind,body) VALUES (?,?,?)", (time.time(), kind, body)).lastrowid
        with contextlib.suppress(OSError), open(self.dir / "log.md", "a", encoding="utf-8") as handle:
            handle.write(f"- {time.strftime('%m-%d %H:%M:%S')} {kind}: {' '.join(body.split())[:300]}\n")
        return seq

    # -- things only the user can settle --------------------------------
    # Keys: "orch" for the orch's own trouble, "Q1" for a question, "D1" for a
    # split verdict, "claude" or "codex" to sign in, or a pane's name while it shows a dialog.
    def need(self, key: str, text: str) -> None:
        with self.tx():
            needs = self.get("needs", {})
            if needs.get(key) != text:
                self.set("needs", {**needs, key: text})
                self.log("needs you", f"{key}: {text}")
                self.alert(text)

    def met(self, *keys: str) -> None:
        with self.tx():
            needs = self.get("needs", {})
            left = {key: text for key, text in needs.items() if key not in keys}
            if left != needs:
                self.set("needs", left)

    def waiting_on_user(self) -> bool:
        """Whether the orch itself can do nothing until the user acts. An open question is no such thing."""
        return "orch" in self.get("needs", {})

    def undecided(self, num: int) -> list[str]:
        """The open decisions a task rests on."""
        known = self.get("decisions", {})
        # One that was withdrawn answered nothing, so it holds the task as an open one does.
        return [key for key in self.get(f"rests.{num}", []) if known.get(key, {}).get("state") in ("open", "withdrawn")]

    def alert(self, text: str) -> None:
        """Queue one notification. The supervisor sends it."""
        self.set("alerts", [*self.get("alerts", []), f"{self.name}: {text}"[:400]])

    # -- providers -----------------------------------------------------
    def usage(self, agent: str) -> dict:
        """What is known about a provider's limits, with what bears on them: the run's settings, the user's word to use
        the week up, and a refusal. A signed-out one reads 0% used, so it has to say so."""
        known = {**(self.get(f"usage.{agent}") or {}),
                 "reserve": self.config.get("week_reserve", {}).get(agent, policy.WEEK_RESERVE),
                 "free_hours": self.config.get("week_free_hours", policy.FREE_HOURS),
                 "task": policy.TASK.get(agent, policy.TASK["claude"])}
        if use := (self.get("use_up") or {}).get(agent):
            known["use_up"] = use["until"]
        if cut := self.get(f"cut_off.{agent}"):
            known["cut_off"] = cut
        return {**known, "signed_out": True} if self.get(f"signed_out.{agent}") else known

    def sign_out(self, pane: dict, renewed: float) -> None:
        """A pane could not sign in. `renewed` is when its provider's sign-in was last saved."""
        agent = pane["agent"]
        with self.tx():
            self.set_pane(pane["name"], status="stalled", detail=SIGNED_OUT, retry_at=None, seen=time.time())
            if self.get(f"signed_out.{agent}"):
                return
            if renewed > pane["started"]:  # It started with an older sign-in than the one on disk.
                if pane["started"] < self.get(f"excused_sign_in.{agent}", 0):
                    return  # That renewal is already being tried.
                if time.time() - self.get(f"stale_sign_in.{agent}", 0) > 600:  # A failing pane may rewrite the file too.
                    self.set(f"stale_sign_in.{agent}", time.time())
                    self.set(f"excused_sign_in.{agent}", min(renewed, time.time()))
                    return  # Try a fresh pane first.
            self.set(f"signed_out.{agent}", {"at": time.time(), "pane": pane["name"]})
            self.log("signed out", f"{agent}, seen by {pane['name']}")
            self.need(agent, f"{agent} is signed out, so its work waits. {SIGN_IN[agent]} The run notices by itself; "
                             "if it does not, tell the agent you talk to to resume it (last resort: `cortex orch resume`).")
            self.send("orch", "supervisor", f"{agent} is signed out and only the user can sign in; they were asked. Its workers' tasks "
                                            "are queued again. Do not wait for it: everyday builds move to the other provider by "
                                            "themselves, and you can give checks to it with `--pool`.")

    def signed_in(self, agent: str) -> None:
        with self.tx():
            if self.get(f"signed_out.{agent}"):
                self.set(f"signed_out.{agent}", None)
                self.met(agent)
                self.log("signed in", agent)
                self.send("orch", "supervisor", f"{agent} is signed in again. What waited for it starts by itself.")

    # -- tasks ---------------------------------------------------------
    def task(self, num: int) -> dict | None:
        return self.row("SELECT * FROM tasks WHERE num=?", num)

    def tasks(self, *statuses: str) -> list[dict]:
        if not statuses:
            return self.rows("SELECT * FROM tasks ORDER BY num")
        marks = ",".join("?" * len(statuses))
        return self.rows(f"SELECT * FROM tasks WHERE status IN ({marks}) ORDER BY num", *statuses)

    def add_task(self, title: str, brief: str, pool: str, cwd: str, *, work_kind: str | None = None,
                 after: bool = False, **extra) -> int:
        now = time.time()
        work_by = "lead" if work_kind is not None else "default"
        if work_kind is None:
            spec = self.config.get("pools", {}).get(pool, {})
            work_kind = policy.work_kind(spec, extra.get("kind", "work"), after)
        values = {"title": title, "pool": pool, "cwd": cwd, "created": now, "changed": now,
                  "work_kind": work_kind, "work_by": work_by, **extra}
        names = ",".join(values)
        with self.tx(durable=True):
            cursor = self.db.execute(
                f"INSERT INTO tasks ({names}) VALUES ({','.join('?' * len(values))})", tuple(values.values())
            )
            num = int(cursor.lastrowid)
            write_atomic(self.task_dir(num) / "brief.md", brief)
            self.log("task", f"T{num} queued in {pool}: {title}")
        return num

    def set_task(self, num: int, **values) -> None:
        with self.tx():
            if values.get("status") not in (None, "running"):
                task = self.task(num)
                if task and task["status"] != "queued":
                    claims.yield_labels(self, task)
                    if values["status"] == "queued" and not self.get(f"cancelled_wait.{num}"):
                        self.set(f"queued_since.{num}", time.time())
            if "wake_on" in values:
                # Whatever replaces a wait, its worktree may still lack what it waited for. Checked at every reuse.
                old = (self.task(num) or {}).get("wake_on")
                if old and old != values["wake_on"]:
                    self.set(f"waited.{num}", sorted({*self.get(f"waited.{num}", []), old}))
            self.update("tasks", "num", num, changed=time.time(), **values)
            if values.get("status") == "cancelled":
                self.check_cancelled_waits(num)

    def dependents(self, num: int) -> list[dict]:
        return [task for task in self.tasks("queued", "blocked") if num in json.loads(task["deps"])
                and (task["status"] == "queued" or self.get(f"cancelled_wait.{task['num']}"))]

    def cancelled_wait(self, num: int, waiting: list[dict], replacement: int | None = None) -> str:
        tasks = ", ".join(f"T{task['num']}" for task in waiting)
        command = f"orch cancel T{num} --for " + (f"T{replacement}" if replacement else "REPLACEMENT_TASK")
        detail = f" {tasks} {'waits' if len(waiting) == 1 else 'wait'} for it." if tasks else ""
        state = "is cancelled" if self.task(num)["status"] == "cancelled" else "still has dependents"
        return f"T{num} {state}.{detail} To replace it: {command}."

    def check_cancelled_waits(self, num: int | None = None) -> None:
        """A prerequisite cancelled by code (or an older version) leaves a repair for the lead."""
        closed = {num} if num is not None else {task["num"] for task in self.tasks("cancelled")}
        found = {}
        for task in self.tasks("queued") if closed else ():
            for old in closed.intersection(json.loads(task["deps"])):
                found.setdefault(old, []).append(task)
        for old, waiting in found.items():
            with self.tx():
                waiting = [task for task in waiting if self.task(task["num"]) == task]
                if not waiting:
                    continue
                said = self.cancelled_wait(old, waiting, self.get(f"replacement.{old}"))
                for task in waiting:
                    self.set(f"cancelled_wait.{task['num']}", True)
                    self.set_task(task["num"], status="blocked", summary=said)
                self.send("orch", "supervisor", said)

    def task_dir(self, num: int) -> Path:
        return self.dir / "tasks" / f"T{num}"

    def brief(self, num: int) -> str:
        pending = self.get(f"brief_pending.{num}")
        return pending if pending is not None else (self.task_dir(num) / "brief.md").read_bytes().decode("utf-8")

    def brief_source_path(self, num: int) -> Path:
        folder = self.task_dir(num)
        source = folder / "brief-original.md"
        return source if source.is_file() else folder / "brief.md"

    def brief_source(self, num: int) -> str:
        pending = self.get(f"brief_pending.{num}")
        return pending if pending is not None else self.brief_source_path(num).read_bytes().decode("utf-8")

    def file_brief(self, num: int, *, parts: str | None = None) -> None:
        """Publish a committed brief before a worker can read it. Safe to retry after a crash."""
        if parts is not None or self.get(f"brief_pending.{num}") is not None:
            with self.tx(durable=True):
                pending = self.get(f"brief_pending.{num}")
                if pending is None and parts is None:
                    return
                folder = self.task_dir(num)
                source = self.brief_source(num)
                if parts or (folder / "brief-original.md").is_file():
                    # Keep the source on disk before presenting the assembled brief, even if the start is interrupted.
                    original = folder / "brief-original.md"
                    if not original.is_file() or pending is not None:
                        write_atomic(original, source)
                write_atomic(folder / "brief.md", source + (parts or ""))
                if pending is not None:
                    self.set(f"brief_pending.{num}", None)

    def clear_brief_parts(self, num: int) -> None:
        """Put the original back when queued work changes hands."""
        if self.brief_source_path(num).name == "brief-original.md":
            self.set(f"brief_pending.{num}", self.brief_source(num))
            self.after(lambda: self.file_brief(num))

    def ready(self) -> list[dict]:
        """Queue order for tasks whose prerequisites were accepted and whose claims are free."""
        # Work still in a private worktree has not landed, so nothing may build on it yet.
        accepted = {task["num"] for task in self.tasks("accepted") if not task["worktree"]}
        ready = [task for task in self.tasks("queued") if set(json.loads(task["deps"])) <= accepted
                 and not claims.in_the_way(self, task["num"]) and not self.undecided(task["num"])]
        # Paused work comes back before new work starts: its session is still cheap to reopen.
        return sorted(ready, key=self.queue_order)

    def queue_order(self, task: dict) -> tuple:
        first = self.get(f"first.{task['num']}", 0)
        return (-first, task["parking"] is None, task["debate"] is None, task["num"])

    def queued_since(self, task: dict) -> float:
        return self.get(f"queued_since.{task['num']}", task["created"])

    def owner(self, task: dict) -> tuple[str, str, float | None]:
        """(who owes the next move on a task, what it is, by when). Exactly one party, always."""
        num, status = task["num"], task["status"]
        minutes = self.config["contract_minutes"]
        if status == "accepted" and task["worktree"]:
            return "orch", f"orch merge T{num}", task["changed"] + minutes["orch"] * 60
        if status in ("accepted", "cancelled"):
            return "nobody", "closed", None
        if status in OWED:
            if status == "blocked" and self.get(f"cancelled_wait.{num}"):
                return "orch", task["summary"], task["changed"]
            arguing = self.row("SELECT id FROM debates WHERE task=? AND outcome IS NULL", num)
            if arguing:
                return "reviewers", f"finish D{arguing['id']}", None
            if self.get(f"testing.{num}"):  # Code has the next move, so the lead is not chased for it.
                return "supervisor", "run its tests", None
            if task["debate"]:
                return "supervisor", "move the debate on", None
            if status == "blocked" and (self.get(f"declined.{num}") or self.get(f"refused.{num}")):
                return "orch", f"orch move T{num} --pool ... or orch cancel T{num}", task["changed"] + minutes["orch"] * 60
            return "orch", f"accept, revise, check or cancel T{num}", task["changed"] + minutes["orch"] * 60
        if status == "running":
            if task["parking"]:
                return task["pane"], "write a handoff and park", task["due"]
            return task["pane"], f"wait for {task['waiting']}" if task["waiting"] else "report, or post progress", task["due"]
        if status == "parked":
            if task["wake"]:
                return "supervisor", "wake it", task["wake"]
            if task["wake_room"]:
                return "supervisor", "wake it when the machine has room", None
            if task["wake_on"]:
                return "supervisor", f"wake it once T{task['wake_on']} is accepted", None
            return "orch", f"wake or cancel T{num}", task["changed"] + minutes["check_in"] * 60
        lost = [dep for dep in json.loads(task["deps"]) if self.task(dep)["status"] in ("cancelled", "failed")]
        if lost:
            return "orch", f"T{num} waits for T{lost[0]}, which will not finish: replace or cancel it", task["changed"]
        undecided = self.undecided(num)
        known = self.get("decisions", {})
        if gone := [key for key in undecided if known[key]["state"] == "withdrawn"]:
            return ("orch", f"T{num} rests on {gone[0]}, which was withdrawn: ask anew with --blocks T{num}, or cancel it",
                    task["changed"] + minutes["orch"] * 60)
        if undecided:
            return "user", f"decide {', '.join(undecided)}", None
        if stop := limits.waits(self, task):
            return ("orch", f"orch move T{num} --pool ...: {stop} is at its spending stop line",
                    task["changed"] + minutes["orch"] * 60)
        blocking = claims.in_the_way(self, num)
        if blocking:
            return "supervisor", f"start it when T{blocking[0]['task']} is done with {blocking[0]['name']}", None
        return "supervisor", "start it when its turn comes", None

    # -- panes ---------------------------------------------------------
    def pane(self, name: str | None) -> dict | None:
        return self.row("SELECT * FROM panes WHERE name=?", name) if name else None

    def panes(self, *roles: str) -> list[dict]:
        marks = ",".join("?" * len(LIVE))
        live = self.rows(f"SELECT * FROM panes WHERE status IN ({marks}) ORDER BY started", *LIVE)
        return [pane for pane in live if not roles or pane["role"] in roles]

    def set_pane(self, name: str, **values) -> None:
        self.update("panes", "name", name, **values)

    # -- messages ------------------------------------------------------
    def send(self, dest: str, sender: str, body: str) -> int:
        with self.tx(durable=True):
            cursor = self.db.execute(
                "INSERT INTO messages (dest,sender,body,created) VALUES (?,?,?,?)",
                (dest, sender, body.replace("\0", ""), time.time())  # SQLite's substr stops at a NUL.
            )
        return int(cursor.lastrowid)

    def mailbox(self, pane: str) -> str | None:
        """The address a pane reads. Only the current orch reads the 'orch' mailbox."""
        found = self.pane(pane)
        if not found:
            return None
        if found["role"] == "orch":
            # During a rotation mail waits for whoever ends up in charge.
            return "orch" if self.get("orch") == pane and not self.get("rotation") else None
        return pane

    def addresses(self, dest: str) -> tuple[str, str]:
        """A mailbox, plus the task mail ('T1') its pane may read while it is that task's worker.

        Settled at read time: a requeued task still names its old pane until the next one starts.
        """
        pane = self.pane(dest)
        task = self.task(pane["task"]) if pane and pane["task"] and pane["status"] in LIVE else None
        current = task and task["status"] == "running" and task["pane"] == dest
        return dest, f"T{task['num']}" if current else dest

    def unread(self, dest: str) -> int:
        return self.db.execute(
            "SELECT count(*) FROM messages WHERE dest IN (?,?) AND delivered IS NULL", self.addresses(dest)
        ).fetchone()[0]

    def take(self, dest: str, limit: int = 8, room: int = 7000) -> str:
        """Hand over the oldest unread messages, marking exactly those as delivered."""
        with self.tx():
            parts, ids = [], []
            for message in self.rows(
                "SELECT * FROM messages WHERE dest IN (?,?) AND delivered IS NULL ORDER BY id LIMIT ?",
                *self.addresses(dest), limit
            ):
                text = f"[from {message['sender']}] {quoted(message['body'], message['sender'])}"
                if ids and room < len(text):
                    break
                room -= len(text)
                parts.append(text)
                ids.append(message["id"])
            self.mark_delivered(ids)
        return "\n\n".join(parts)

    def mark_delivered(self, ids: list[int]) -> None:
        """Mark a known batch without changing mail already read through the inbox."""
        if ids:
            self.db.executemany("UPDATE messages SET delivered=? WHERE id=? AND delivered IS NULL",
                                [(time.time(), ident) for ident in ids])
            self.keep()

    def collect(self, pane: str) -> str | None:
        """A pane's unread mail, or None if it has no mailbox.

        Looked up in the transaction that takes it, or a lead replaced in between would read its successor's mail.
        """
        with self.tx():
            box = self.mailbox(pane)
            return self.take(box) if box else None

    def turn_done(self, pane: str) -> None:
        """The lead or a task's worker finished a turn, so what it had read counts as dealt with."""
        with self.tx():  # The lead must not change between looking and closing.
            if self.get("orch") == pane:
                self.mail_done("orch")
            found = self.pane(pane)
            task = self.task(found["task"]) if found and found["task"] else None
            if task and task["pane"] == pane:  # Whatever its status: an accept or a park may have come first.
                self.mail_done(f"T{task['num']}")
                self.took_over(task["num"], pane)

    def took_over(self, num: int, pane: str) -> None:
        """A turn of the pane that was given a handoff has ended.

        A reopened session has moved past it by now, so it is set aside, unless a newer one was written meanwhile.
        """
        given = self.get(f"passed.{num}")
        if not given or given["pane"] != pane:
            return
        self.set(f"passed.{num}", None)
        path = self.task_dir(num) / "handoff.md"
        if given["resumed"] and digest(path) == given["digest"]:
            path.replace(path.with_name("handoff-old.md"))

    def mail_done(self, dest: str) -> None:
        if self.db.execute("UPDATE messages SET handled=? WHERE dest=? AND delivered IS NOT NULL AND handled IS NULL",
                           (time.time(), dest)).rowcount:
            self.keep()

    def release_mail(self, dest: str = "orch", reader: str = "previous orch") -> None:
        """The reader changed. Whatever the old one read without finishing its turn goes to the new one."""
        if dest == "orch":
            self.set("news.offer", None)  # The old lead's receipt can no longer close its offer.
        note = f"(The {reader} read this but may not have acted on it.) "
        if self.db.execute("UPDATE messages SET delivered=NULL, body=CASE WHEN substr(body,1,?)=? THEN body ELSE ?||body END "
                           "WHERE dest=? AND delivered IS NOT NULL AND handled IS NULL", (len(note), note, note, dest)).rowcount:
            self.keep()


import claims  # noqa: E402  (it needs `Run`'s module to exist)


class Unclear(ValueError):
    """No single run can be meant. `runs` are the ones the caller could name."""

    def __init__(self, why: str, runs: list[Run]):
        super().__init__(why)
        self.runs = runs


def project(run: Run) -> Path:
    return Path(run.config["cwd"]).resolve()  # The folder may have moved and left a symlink behind.


def find_run(name: str | None = None, *, reading: bool = False, can=None, own: bool = False) -> Run | None:
    """The named run, the pane's own run, or the one that belongs to this folder.

    This folder's runs are those of the closest project around it. Anything that
    may change a run must find exactly one of them: guessing could stop or
    instruct the wrong job. `reading` may also look at a run elsewhere.
    `can` says which runs the command works on, so only those are offered.
    `own` commands act on this folder's one such run, whatever runs elsewhere.
    """
    if name:
        path = home() / name
        return Run(path) if (path / "run.json").is_file() else None
    if os.environ.get("CORTEX_ORCH_RUN"):
        return Run(Path(os.environ["CORTEX_ORCH_RUN"]))
    here = Path.cwd().resolve()
    runs = all_runs()
    around = [run for run in runs if here.is_relative_to(project(run))]
    closest = max((project(run) for run in around), key=lambda path: len(path.parts), default=None)
    local = [run for run in around if project(run) == closest]
    others = [run for run in runs if run not in local]
    active = [run for run in local if run.get("status") == "active"]
    elsewhere = [run for run in others if run.get("status") == "active"]
    if not runs:
        return None
    if reading:
        open_ = active if local else elsewhere
        if len(open_) > 1:
            raise Unclear("Several runs are open.", open_)
        return (open_ or local or runs)[0]
    fits = [run for run in local if can is None or can(run)]
    if own and len(fits) == 1:
        return fits[0]
    if len(active) == 1 and not (own and fits):
        return active[0]
    if len(local) == 1 and not active and (own or not elsewhere):
        return local[0]
    offer = fits if len(active) > 1 or (own and fits) else fits + [run for run in others if can is None or can(run)]
    why = ("Several runs are open." if len(active) > 1
           else f"No run belongs to {here}." if not local
           else "The run for this folder is not active, but one elsewhere is." if elsewhere
           else "Several runs belong to this folder.")
    raise Unclear(why, sorted(offer, key=lambda run: run.get("status") != "active"))


def all_runs(broken: list | None = None) -> list[Run]:
    """Every run, newest first.

    One that cannot be read raises, so a command never picks another run for lack of it. Give `broken` to go on
    without such runs, for what must look after all the others: each one's (name, why) is added to it.
    """
    if not home().is_dir():
        return []
    paths = [path for path in home().iterdir() if not path.is_symlink() and (path / "run.json").is_file()]
    runs = []
    for path in sorted(paths, key=lambda path: (path / "run.json").stat().st_mtime, reverse=True):
        try:
            run = Run(path)
            run.get("status"), run.config["cwd"], run.config["goal"]  # What every listing reads.
            runs.append(run)
        except (OSError, ValueError, KeyError, TypeError, sqlite3.DatabaseError) as exc:
            if broken is None or "locked" in str(exc):  # Locked is only busy.
                raise
            broken.append((path.name, repr(exc)))
    return runs
