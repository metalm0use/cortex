"""Memory set aside before something heavy starts, so two workers cannot both count on the same free memory.

Also the most one command may take, and that test suites and browsers start one at a time while little is free.

Kept for the whole machine, not for one run: all runs share one limit.
"""

from __future__ import annotations

import contextlib
import fcntl
import json
import os
import re
import shlex
import sqlite3
import time
from pathlib import Path

import capacity
import guard
import t3
from store import LIVE, Run, home, write_atomic

LONGEST = 2 * 3600
JUST_STARTED = 60       # a new pane has yet to take most of its memory
# The most one command of a worker's may take. A browser or a test suite takes 0.5 to 1 GB, so 1.5 GB leaves honest
# work alone on a 4 GB machine, and stops what would leave the lead and T3 too little. A larger machine allows 3/8 of it.
COMMAND_MB = 1500
ALONE_MB = 1200         # with less than this free, one test suite or browser starts at a time
TURN = 30               # seconds one that was let through has to show up among the processes

# -- what is heavy ----------------------------------------------------------
BROWSERS = {"chrome", "chromium", "chromium-browser", "chrome-headless-shell", "headless_shell", "google-chrome",
            "google-chrome-stable", "firefox", "playwright"}
ALWAYS = BROWSERS | {"gradle", "gradlew", "mvn", "webpack", "docker-compose", "full-suite.sh"}
RUNNERS = {"pytest", "py.test", "jest", "vitest", "tox", "nox", "unittest"}
SUITES = (RUNNERS - {"py.test"}) | {"go test", "make test", "make check", "npm test", "pnpm test", "yarn test", "cargo test", "full-suite.sh"}
# Options of a test runner whose next word is their value, not a file.
OPTION_VALUES = {"-k", "-m", "-p", "-c", "-o", "-n", "-W", "-t", "--maxfail", "--rootdir", "--deselect", "--ignore", "--config",
                 "--tb", "--durations", "--timeout", "--junitxml", "--color"}
NODE = {"build", "install", "i", "ci", "test"}
SOMETIMES = {"t3": {"serve"}, "docker": {"build", "run", "compose"}, "cargo": {"build", "test", "clippy", "install"}, "next": {"build"},
             "vite": {"build"}, "npm": NODE, "pnpm": NODE, "yarn": NODE}
MAYBE = "|".join([*sorted(ALWAYS | set(SOMETIMES) | RUNNERS - {"py.test"}), "py[.]test", "go +test", "make +(test|check)"])  # A quick look for grep: without any of these words nothing is heavy.
WRAPPERS = {"rtk", "proxy", "env", "exec", "nohup", "time", "sudo", "setsid", "npx", "command", "xvfb-run", "timeout", "nice", "ionice", "stdbuf"}
TAKES_VALUE = {"--prefix", "-C", "--dir", "--cwd", "-w", "--workspace", "--filter", "-H", "--context", "--manifest-path"}
SHELLS = {"sh", "bash", "zsh", "dash"}
HERE = re.compile(r"(<<-?\s*(['\"]?)(\w+)\2[^\n]*\n).*?^\s*\3[ \t]*$", re.S | re.M)


def heavy(command: str) -> str:
    """The heavy program this shell command starts, or ''. Only naming one, as in `grep chrome`, does not count.

    It reads the usual ways to start a program, not all of them. The brake is there for the rest.
    """
    lexer = shlex.shlex(HERE.sub(r"\1", command), posix=True, punctuation_chars=";&|()\n")
    lexer.whitespace, lexer.whitespace_split, lexer.commenters = " \t\r", True, ""
    words: list[str] = []
    try:
        for word in lexer:
            if word and not word.strip(";&|()\n"):
                if found := starts(words):
                    return found
                words = []
            else:
                words.append(word)
    except ValueError:  # An open quote. The shell will refuse it too; judge what was read.
        pass
    return starts(words)


def starts(words: list[str]) -> str:
    """The same for one simple command."""
    words, wrapped = list(words), False
    while words:
        word, name = words[0], os.path.basename(words[0])
        if match := re.fullmatch(r"\w+=(.*)", word, re.S):
            if "/" in match[1] and os.path.basename(match[1]) in ALWAYS:
                return os.path.basename(match[1])  # HS=/path/to/chrome, started later as "$HS".
        elif name in WRAPPERS:
            wrapped = True
        elif not (wrapped and (word.startswith("-") or re.fullmatch(r"[\d.]+[smhd]?", word))):
            break
        words.pop(0)
    if not words:
        return ""
    name, rest = os.path.basename(words[0]), words[1:]
    if name in SHELLS:
        code = next((index for index, word in enumerate(rest) if re.fullmatch(r"-[a-z]*c", word)), None)
        if code is None:
            script = next((os.path.basename(word) for word in rest if not word.startswith("-")), "")
            return script if script in ALWAYS else ""
        # sh -c 'exec "$1"' sh /path/to/chrome
        passed = (os.path.basename(word) for word in rest[code + 2:] if "/" in word)
        return heavy(" ".join(rest[code + 1:code + 2])) or next((word for word in passed if word in ALWAYS), "")
    if name in ALWAYS:
        return name
    if name in ("uv", "poetry", "pipenv") and rest[:1] == ["run"]:
        return starts(rest[1:])
    if suite := test_suite(name, rest):
        return suite
    plain = [word for before, word in zip(["", *rest], rest) if not word.startswith("-") and before not in TAKES_VALUE]
    plain = plain[1:] if plain[:1] == ["run"] and SOMETIMES.get(name) is NODE else plain
    return f"{name} {plain[0]}" if plain and plain[0] in SOMETIMES.get(name, ()) else ""


def test_suite(name: str, rest: list[str]) -> str:
    """The test runner this starts for more than one test file, or ''. One named file is light and waits for nobody."""
    if name.rstrip("0123456789.") in ("python", "node"):
        if rest[:1] == ["-m"]:
            name, rest = "".join(rest[1:2]), rest[2:]
        elif rest and not rest[0].startswith("-"):  # python /venv/bin/pytest, node node_modules/.bin/jest
            name, rest = os.path.basename(rest[0]).removesuffix(".js"), rest[1:]
        if name not in RUNNERS:
            return ""
    plain = [word for before, word in zip(["", *rest], rest)  # Nor where the output goes: `2>&1` arrives as `2>` and `1`.
             if not word.startswith("-") and before not in OPTION_VALUES and not re.search(r"[<>]", word) and not re.fullmatch(r"\d*>>?|<", before)]
    if name == "go":
        return "go test" if plain[:1] == ["test"] and (len(plain) == 1 or any("..." in word for word in plain)) else ""
    if name == "make":
        return next((f"make {word}" for word in plain if word in ("test", "check")), "")
    if name not in RUNNERS:
        return ""
    if name == "vitest" and plain[:1] in (["run"], ["watch"]):
        plain = plain[1:]
    one = len(plain) == 1 and (plain[0] != "discover" if name == "unittest" else "." in os.path.basename(plain[0]) or "::" in plain[0])
    return "" if one and name not in ("tox", "nox") else "pytest" if name == "py.test" else name


def alone(command: str) -> str:
    """The test suite or browser this shell command starts, or ''."""
    program = heavy(command)
    return program if program in BROWSERS | SUITES else ""


def running(words: list[str]) -> str:
    """The same for a process that runs already, by its arguments."""
    if not words:
        return ""
    if (name := guard.name_of(words)) in BROWSERS:
        return name
    program = starts(words[0].split() if len(words) == 1 else words)  # npm writes its command over its first word.
    return program if program in BROWSERS | SUITES else ""


def busy_with(seen: dict) -> str:
    """Which pane, of any run here, has a test suite or browser running. Other programs of the user's do not count."""
    for folder in home().glob("*"):
        if (folder / "panes").is_dir():
            for pid in guard.started(folder, seen)[1]:
                if program := running(seen[pid][3]):
                    return f"{program} runs in {folder.name}"
    return ""


def turn(config: dict, key: str, program: str) -> str:
    """'' when `key` may start this suite or browser now, else why not. Only one does while little memory is free."""
    least, found = config.get("memory", {}).get("alone_mb", ALONE_MB), capacity.memory()
    if not found or found[0] >= least * capacity.MB:
        return ""
    with ledger():  # One at a time, so two cannot both be first.
        path = home().parent / "patrol" / "turn.json"
        try:
            last = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            last = {}
        if last and last["key"] != key and 0 <= time.time() - last["at"] < TURN:
            other = f"{os.path.basename(last['key'])} has just started {last['program']}"
        else:
            other = busy_with(guard.table())
        if not other:
            write_atomic(path, json.dumps({"key": key, "program": program, "at": time.time()}) + "\n", flush=False)
            return ""
    return (f"{other}, and with less than {least} MB free only one test suite or browser runs at a time. "
            "A single test file is not held back.")


def ceiling(run_dir: Path, config: dict, pane: str) -> int:
    """The most bytes one command of this pane's may take, or 0 for any number.

    The setting, or what the pane set aside and a quarter and 100 MB more, as it is a guess, whichever is more.
    Read without the lock: the brake asks every second, and the file is replaced whole.
    """
    most = config.get("memory", {}).get("command_mb")
    if most is None:
        found = capacity.memory()
        most = max(COMMAND_MB, found[1] * 3 // 8 // capacity.MB) if found else COMMAND_MB
    if not most:
        return 0
    with contextlib.suppress(OSError, ValueError, KeyError):
        row = json.loads((home().parent / "patrol" / "rooms.json").read_text(encoding="utf-8")).get(str(run_dir / pane))
        if row and row["until"] > time.time():
            most = max(most, row["mb"] * 5 // 4 + 100)
    return most * capacity.MB


# -- the record -------------------------------------------------------------
@contextlib.contextmanager
def ledger():
    """Everything set aside on this machine, by run and pane, held for one reader at a time. Changes are written back."""
    folder = home().parent / "patrol"
    folder.mkdir(parents=True, exist_ok=True)
    with open(folder / "rooms.lock", "a+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        path = folder / "rooms.json"
        try:
            old = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            old = {}
        rows = {key: row for key, previous in old.items() if valid(key, row := previous.copy())}
        yield rows
        if rows != old:
            write_atomic(path, json.dumps(rows, indent=2) + "\n", flush=False)


def valid(key: str, row: dict) -> bool:
    """It ends with the time asked for, the task or the pane."""
    if scope := row.get("scope"):
        import runner

        folder = Path(key).parent
        if runner.scope_alive(folder / "tasks" / f"T{row['task']}" / scope):
            return True  # Keep counting the reservation until the command stops.
        if restore := row.get("restore"):
            row.clear()
            row.update(restore)
        else:
            return False
    if not 0 < row["until"] - time.time() <= LONGEST:  # Also when the clock was set back.
        return False
    folder, name = os.path.split(key)
    if not (Path(folder) / "state.db").is_file():
        return False
    try:
        with contextlib.closing(sqlite3.connect(f"{(Path(folder) / 'state.db').as_uri()}?mode=ro", uri=True, timeout=2)) as db:
            pane = db.execute("SELECT status, task FROM panes WHERE name=?", (name,)).fetchone()
            status = db.execute("SELECT value FROM kv WHERE key='status'").fetchone()
        return bool(pane and status) and pane[0] in LIVE and pane[1] == row["task"] and json.loads(status[0]) == "active"
    except (sqlite3.Error, ValueError):
        return True  # It cannot be read just now: better to keep the memory than to give it twice.


def holders() -> dict[str, dict]:
    with ledger() as rows:
        return dict(rows)


def has(run: Run, name: str) -> bool:
    return str(run.dir / name) in holders()


def unused(rows: dict[str, dict]) -> int:
    """Bytes set aside and not yet taken: the free memory does not show them."""
    if not rows:
        return 0
    seen, found = guard.table(), 0
    for folder in {os.path.dirname(key) for key in rows}:
        taken: dict[str, int] = {}
        for thing in guard.started(Path(folder), seen)[0]:
            taken[thing["pane"]] = taken.get(thing["pane"], 0) + thing["bytes"]
        found += sum(max(0, row["mb"] * capacity.MB - taken.get(os.path.basename(key), 0))
                     for key, row in rows.items() if os.path.dirname(key) == folder)
    return found


def ask(run: Run, pane: dict, mb: int, what: str, span: float, scope: str | None = None) -> str:
    """'' when the memory is set aside, else why not."""
    limits, mine = run.config["memory"], str(run.dir / pane["name"])
    with ledger() as rows:
        old = rows.get(mine)
        if old and old.get("scope"):
            return "A running command is already using the memory set aside for this pane."
        if old and scope and old["mb"] >= mb:
            rows[mine] = {**old, "scope": scope, "restore": old}
            return ""
        others = {key: row for key, row in rows.items() if key != mine}
        # Before the free memory is read: what is taken in between then counts twice, never not at all.
        promised = unused(others)
        fresh = sum(time.time() - row["started"] < JUST_STARTED for row in run.panes() if row["name"] != pane["name"])
        found = capacity.memory()
        if found:
            free, total = (number // capacity.MB for number in found)
            if mb > total - limits["reserve_mb"]:
                return f"{mb} MB never fits here: the machine has {total} MB and keeps {limits['reserve_mb']} MB back. Do it smaller."
            left = free - limits["reserve_mb"] - promised // capacity.MB - fresh * (limits["pane_mb"] + t3.extra_mb(run.dir, run.config))
            if mb > left:
                held = ", ".join(f"{os.path.basename(key)} holds {row['mb']} MB for {row['what']}" for key, row in others.items())
                return f"{max(0, left)} MB can be given now{f' ({held})' if held else ''}."
        row = {"mb": mb, "what": what[:80], "task": pane["task"], "until": time.time() + span}
        if scope:
            row["scope"] = scope
            if old:
                row["restore"] = old
        rows[mine] = row
    run.log("room", f"{pane['name']} has {mb} MB for {what[:80]}")
    return ""


def give_back(run: Run, name: str, scope: str | None = None) -> bool:
    with ledger() as rows:
        key = str(run.dir / name)
        row = rows.get(key)
        if not row or row.get("scope") != scope:
            return not row
        if restore := row.get("restore"):
            rows[key] = restore
        else:
            rows.pop(key)
        return True
