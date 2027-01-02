"""What the user allowed with a tap, until it is done: shown first to every lead, and run exactly as the card said.

A lead's own command may still be stopped by its program's safety check, which cannot see a tap in T3. So a card can name
the command. The engine then runs just that one, once, and only for an answer that T3's record shows was the user's tap.
"""

from __future__ import annotations

import hashlib
import os
import pwd
import re
import shlex
import shutil
import signal
import subprocess
import time
from pathlib import Path

import decisions
from store import Run

KINDS = ("permission", "publishing", "deleting", "access")  # The engine itself acts on trust and spending.
VALID = 24 * 3600      # seconds after the tap in which its command may run
LONGEST = 30 * 60      # seconds one command may take
REMIND = 30 * 60       # seconds after which a quiet lead is reminded, once
SHOWN = 20_000         # characters of the command's output that are printed
NUMBER = "{Q}"         # in a command, stands for the question's own number
WHOLE = 64 * 1024 * 1024  # bytes up to which a file is read to know it again
PLACES = ("~/.local/bin", "~/bin", "/opt/homebrew/bin", "/usr/local/sbin", "/usr/local/bin", "/usr/sbin", "/usr/bin", "/sbin", "/bin")


class No(Exception):
    """Why a command is not run."""


def waiting(run: Run) -> dict[str, dict]:
    """What was allowed and has no result yet. A question of an older run never said it would be followed."""
    return {key: item for key, item in decisions.every(run).items()
            if item.get("follow") and item["state"] == "settled" and item.get("by") == "user"
            and str(item.get("answer")).startswith("Allow") and not item.get("done")}


def state_of(item: dict) -> str:
    if item.get("blocked"):
        return f"blocked: {item['blocked']}"
    if item.get("ran"):
        return "its command was started, and how it ended is not known: look before anything is done again"
    return "not done yet"


def lines(run: Run) -> list[str]:
    return [f"{key} ({decisions.name_of(item)}): {decisions.scope(item)}. {state_of(item)[0].upper()}{state_of(item)[1:]}"
            for key, item in waiting(run).items()]


def how(key: str, item: dict) -> str:
    """What the lead does with it."""
    act = (f"`orch do {key}` runs its command once" if item.get("command") and not item.get("ran") and not item.get("blocked")
           else "do it")
    return f'{act}; `orch did {key} "result"` records it; `orch did {key} --blocked "why"` when it cannot be done'


def for_brief(run: Run) -> str:
    found = waiting(run)
    return "" if not found else "# Allowed by the user, not done yet\n\nThese come first.\n\n" + "\n".join(
        f"- {line}\n  {how(key, item)}" for line, (key, item) in zip(lines(run), found.items()))


def before_stop(run: Run, pane: dict) -> str:
    """Said once to each lead that ends its turn with something allowed and no word of it."""
    with run.tx():  # Read in here too: an answer changed meanwhile must not be written back.
        new = {key: item for key, item in waiting(run).items() if not item.get("blocked") and item.get("told") != pane["name"]}
        for key, item in new.items():
            decisions.save(run, key, {**item, "told": pane["name"]})
    if not new:
        return ""
    return ("The user allowed this, and no result is recorded:\n" + "\n".join(
        f"- {key} ({decisions.name_of(item)}): {decisions.scope(item)}. {how(key, item)}." for key, item in new.items())
        + "\nDo or record it now. If it has to wait, tell the user what for. You are not told again.")


def remind(watch) -> None:
    """A lead that forgot, or a new one that was never told."""
    run = watch.run
    if not waiting(run):  # Nearly every tick, and that needs no write lock.
        return
    with run.tx():
        late = {key: item for key, item in waiting(run).items()
                if not item.get("blocked") and not item.get("reminded") and watch.now - item["at"] >= REMIND}
        if not late or run.unread("orch"):
            return
        for key, item in late.items():
            decisions.save(run, key, {**item, "reminded": watch.now})
        watch.tell("Allowed by the user more than half an hour ago, with no result recorded:\n" + "\n".join(
            f"- {key} ({decisions.name_of(item)}): {decisions.scope(item)}. {how(key, item)}." for key, item in late.items()))


# -- the command of a card ------------------------------------------------------
def at_home(path: str) -> str:
    """`~` as the account has it: $HOME is the lead's to change."""
    return pwd.getpwuid(os.getuid()).pw_dir + path[1:] if path == "~" or path.startswith("~/") else path


def surroundings() -> dict[str, str]:
    """All a command gets. Nothing of the lead's own: a variable or a folder of programs there could turn it into something
    else than the card showed."""
    kept = {name: os.environ[name] for name in ("USER", "LOGNAME", "LANG", "LC_ALL", "TZ") if name in os.environ}
    return {**kept, "HOME": at_home("~"), "PATH": ":".join(map(at_home, PLACES))}


def plain(command: str, folder: str) -> None:
    """Raises `No` for a line whose files only the shell would know."""
    if found := re.search(r"[$`*?\[\]{}]", command):
        raise No(f"The command holds {found[0]}, so the card would not show what it comes to. Write it out, or put it in a script and name that.")
    words = words_of(command)
    if sum(word in ("cd", "pushd", "popd") for word in words) > 1:
        raise No("The command changes folder more than once. Use full paths, or put it in a script and name that.")
    first = shlex.split(command)[:1]
    if first and "=" not in first[0] and not re.match(r"[(!]", first[0]) and subprocess.run(
            ["bash", "-c", 'type -- "$1"', "_", at_home(first[0].rstrip(";&|"))], cwd=folder, env=surroundings(), capture_output=True).returncode:
        raise No(f"{first[0]} is not found. The engine looks only in {', '.join(PLACES)}: name it by its full path.")


def mark_of(path: Path) -> str:
    """What tells a file from any other. One too large to read is told by when it last changed, which nobody can set back."""
    about = path.stat()
    if about.st_size > WHOLE:
        return f"{about.st_size} {about.st_ino} {about.st_ctime_ns}"
    return hashlib.sha256(path.read_bytes()).hexdigest()


def words_of(command: str, depth: int = 3) -> list[str]:
    """Every word, also of a line inside quotes, as in `bash -c "sh a.sh"`."""
    reader = shlex.shlex(command, posix=True, punctuation_chars=True)
    reader.whitespace_split, reader.commenters = True, ""
    try:
        found = list(reader)
    except ValueError as exc:
        if depth == 3:
            raise No(f"The command cannot be read: {exc}.") from exc
        return []  # An apostrophe in a text inside quotes.
    return found + [inner for word in found if depth and re.search(r"[\s;|&]", word) and word != command for inner in words_of(word, depth - 1)]


def named_files(command: str, folder: str) -> dict[str, str]:
    """The files a command names, the programs it runs too, each with its mark: a script must not change after the yes."""
    parts = {at_home(part) for word in words_of(command) for part in (word, word.rpartition("=")[2]) if part}
    folders = [Path(folder), *(Path(folder, part) for part in parts if Path(folder, part).is_dir())]  # It may `cd` there first.
    found, programs = {}, surroundings()["PATH"]
    run = {Path(place) for part in parts if "/" not in part and (place := shutil.which(part, path=programs))}
    for path in {base / part for base in folders for part in parts} | run:
        try:
            if path.is_file():
                found[str(path)] = mark_of(path)
        except (OSError, ValueError):
            continue
    return found


def may_run(item: dict, now: float, files: dict | None = None) -> None:
    """Raises `No` unless this is a fresh tap for a command that is still the one on the card."""
    if not item.get("command"):
        raise No("Its card named no command. Do what was allowed yourself, or ask anew with --command.")
    if (item.get("state") != "settled" or item.get("by") != "user" or not item.get("proof")
            or item.get("answer") != f"Allow: {decisions.scope(item)}"):
        raise No("Only the user's own tap on its card in T3 lets the engine run the command.")
    if item.get("done") or item.get("ran"):
        raise No("Its command was started before, and one yes is for one time. Look how that ended, then ask anew if it is still needed.")
    if now - min([item["at"], *(one["at"] for one in item["proof"])]) > VALID:  # From the tap, not from when it was recorded.
        raise No("The yes is more than a day old. Ask anew.")
    if files is not None and files != item.get("files", {}):
        raise No("A file the command names has changed since the card was made, so this is not what the user saw. Ask anew.")


def do(run: Run, key: str) -> tuple[int | None, str]:
    """(exit code or None when it took too long, where the output is)."""
    first = decisions.every(run).get(key) or {}
    may_run(first, time.time())
    files = named_files(first["command"], first["folder_run"])  # Before the lock, as reading them can take a while.
    with run.tx(durable=True):  # On disk before it starts: after a crash it is never started twice.
        item = decisions.every(run).get(key) or {}
        started = time.time()
        may_run(item, started, files)
        decisions.save(run, key, {**item, "ran": started})
        run.log("allowed", f"{key}: started `{item['command']}`")
    out = run.dir / "allowed" / f"{key}.txt"
    out.parent.mkdir(mode=0o700, exist_ok=True)
    with open(os.open(out, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600), "wb") as file:
        try:
            at_work = subprocess.Popen(["bash", "-c", item["command"]], cwd=item["folder_run"], env=surroundings(), start_new_session=True,
                                       stdin=subprocess.DEVNULL, stdout=file, stderr=subprocess.STDOUT)
            try:
                code = at_work.wait(LONGEST)
            except BaseException as exc:  # All it started, not only the shell.
                os.killpg(at_work.pid, signal.SIGKILL)
                at_work.wait()
                if not isinstance(exc, subprocess.TimeoutExpired):
                    raise
                code = None
        except OSError as exc:
            file.write(f"could not start: {exc}\n".encode())
            code = 127
    if code is not None:
        with run.tx(durable=True):
            if decisions.every(run)[key].get("ran") == started:  # Else it was answered anew meanwhile.
                record(run, key, f"its command ended with exit code {code}")
    return code, str(out)


def record(run: Run, key: str, result: str = "", blocked: str = "") -> None:
    with run.tx(durable=True):
        item = decisions.every(run)[key]
        decisions.save(run, key, {**item, **({"blocked": blocked} if blocked else {"done": result, "done_at": time.time(), "blocked": ""})})
        run.log("allowed", f"{key}: {'blocked: ' + blocked if blocked else result}")
        if blocked:
            run.alert(f"{key} ({decisions.name_of(item)}), which you allowed, has not happened: {blocked}")
