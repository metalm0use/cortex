"""A run started and steered from one T3 thread: the thread's file, and the run's side of `start|say|stop --from t3`.

The thread file is the only link between a thread and its run, and this module alone knows its format, lock and atomic
write. The agent imports it for that, so nothing heavy is loaded at the top: what touches a run is loaded inside the
functions. `engine` is the `orch` module that calls: run as a program it is `__main__`, and a second import of it would
be another one.
"""

from __future__ import annotations

import contextlib
import fcntl
import io
import json
import os
import re
import sys
import time

import keys
import t3
import trust

try:
    from _sha2 import sha256  # Not `hashlib`: it loads OpenSSL, 3 MB in every agent T3 keeps.
except ImportError:
    from hashlib import sha256

SAID = 500          # ids kept of the messages a run was given, and of those a thread's agent has dealt with
WORDS = 60_000      # bytes of one message
GOAL = 200_000      # bytes of a goal, joined from every message taken as one
FILES = 20          # attached to one message
IDENT = 200         # characters of an id
REQUEST = 2000      # of T3's id of a card, which holds ours twice over: 312 in T3 0.1.18
STDIN = 1_500_000   # bytes, with JSON's escapes
# The words of each refusal the thread shows, here and nowhere else.
VIEW_OFF = ('The T3 view is switched off (`"t3": "off"` in cortex/orch.json), so this thread could not show a run. '
            "Not started.")
NOT_PASSED = "The T3 view is switched off. Nothing was passed on."
NOT_TRUSTED = ("{program} does not trust {folder} yet. On that machine, run `{command}` there once and accept, then "
               "write here again.")
# T3 gives each thread of "No project" a new folder, so trusting that one folder would never be enough.
NOT_TRUSTED_SCRATCH = ('{program} does not trust {folder} yet, and every "No project" thread gets a new folder. On that '
                       "machine, run `{command}` once in {parent} and accept, then write here again. That trusts every "
                       "folder under {parent} that is not a git repository, now and later: {program} starts there without "
                       "asking and takes the folder's own settings as allowed.")
NO_PROGRAM = "`{command}` was not found, so {lead} cannot lead. Pick another leader in a new thread, or install it."
NO_TMUX = "`tmux` was not found, so no run can start. Install it, then write here again."
NO_MEMORY = "Not enough memory: {free:,} MB free, a run needs about {need:,}.{rest}"
NOT_OURS = "`--from t3` is typed by T3's own agent for the user, never in a pane of a run or an agent's shell."
RESUMED = "Not stopped: the run was resumed since."
HAS_FINISHED = "Not stopped: the run has finished."
JUST_FINISHED = "the run has just finished. Send it again to be asked whether to take it up."
STARTED = ("Run {name} started in {folder}. {lead} leads, up to {cap} workers. T3's 'Full access' does not apply: "
           "workers follow your Claude and Codex settings.")
PROGRAMS = {"claude": "Claude Code", "codex": "Codex"}


class Wrong(ValueError):
    """What came on stdin, or lies in a thread file, is not what it should be."""


def step(_name: str) -> None:
    """Between the steps of a start, so a test can cut it off there."""


# -- the thread file -----------------------------------------------------------
def folder() -> str:
    return os.path.join(t3.home(), "t3-threads")


def file_of(thread: str, kind: str = "json") -> str:
    """A thread's record ("json"), the lock of its changes ("lock") or of its start ("start")."""
    return os.path.join(folder(), f"{sha256(thread.encode()).hexdigest()[:32]}.{kind}")


def blank(thread: str) -> dict:
    return {"thread": thread, "sessions": [], "project": None, "cwd": None, "heard": None, "seen": [], "goal": [],
            "run": None,
            "refused": None, "trust": None}


def read(thread: str) -> dict | None:
    """The thread's record, or None when it has none. One that cannot be read raises: it may name a run."""
    path = file_of(thread)
    try:
        with open(path, encoding="utf-8") as handle:
            found = json.load(handle)
    except FileNotFoundError:
        return None
    if not isinstance(found, dict) or found.get("thread") != thread:
        raise Wrong(f"{path} is not the file of this thread")
    return {**blank(thread), **found}


def flush_dir(path: str) -> None:
    handle = os.open(path, os.O_RDONLY)
    try:
        os.fsync(handle)
    finally:
        os.close(handle)


def make_folder() -> str:
    path = folder()
    if not os.path.isdir(path):
        os.makedirs(path, mode=0o700, exist_ok=True)
        flush_dir(os.path.dirname(path))
    return path


def write(record: dict) -> None:
    """Replace a thread's file, on disk when this returns. Only inside `changing`."""
    where, path = make_folder(), file_of(record["thread"])
    temp = f"{path}.{os.getpid()}.tmp"
    with open(temp, "w", encoding="utf-8", opener=t3.private) as handle:
        json.dump(record, handle)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(temp, path)
    flush_dir(where)


@contextlib.contextmanager
def locked(thread: str, kind: str = "lock", wait: bool = True):
    """Whether the thread's lock of this kind was had. Without `wait`, somebody else holding it gives False."""
    make_folder()
    with open(file_of(thread, kind), "a", opener=t3.private) as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX if wait else fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            yield False
            return
        yield True


@contextlib.contextmanager
def changing(thread: str):
    """The thread's record, or a blank one, under its lock: written on the way out if changed, unless something raised.

    Every change goes through here, and none is held for long: `start` has a lock of its own for that."""
    with locked(thread):
        found = read(thread)
        record = json.loads(json.dumps(found)) if found else blank(thread)
        yield record
        if record != found:
            write(record)


def orphan(run) -> bool:
    """A start from T3 cut off before the thread was told of its run. It has no status and must never get one, or one
    thread would have two runs."""
    thread = (run.config.get("t3_thread") or {}).get("id")
    if not thread or run.get("status") is not None:
        return False
    try:
        record = read(thread)
    except (OSError, ValueError):
        return True
    return not record or record["run"] != run.name


# -- what comes on stdin -------------------------------------------------------
def ident(value, most: int = IDENT) -> bool:
    """An id of T3's. It is also given to the `t3` command, so it cannot look like an option."""
    return (isinstance(value, str) and 0 < len(value) <= most and value.isprintable() and not value.startswith("-")
            and " " not in value)


def text(value, most: int) -> bool:
    try:
        return isinstance(value, str) and "\0" not in value and len(value.encode()) <= most
    except UnicodeEncodeError:  # Half a pair, which JSON can write and no file can hold.
        return False


def attachment(value) -> bool:
    """A path in T3's own attachments folder, written without detours."""
    if not (isinstance(value, str) and value.isprintable() and len(value) <= 4096):
        return False
    home = os.path.join(os.path.dirname(t3.settings_path()), "attachments")
    return (os.path.isabs(value) and os.path.normpath(value) == value
            and os.path.realpath(os.path.dirname(value)) == os.path.realpath(home))


START = {"thread": ident, "project": lambda value: value is None or ident(value), "session": ident,
         "goal": lambda value: text(value, GOAL) and bool(value.strip()),
         "messages": lambda value: isinstance(value, list) and 0 < len(value) <= SAID and all(map(ident, value))}
# Only with a tap on the card that asks to trust the folder: what that card showed.
TAPPED = {"trust": lambda value: isinstance(value, dict) and set(value) == {"agent", "folder", "digest", "request"}
          and value["agent"] in PROGRAMS and text(value["folder"], 4096) and ident(value["digest"])
          and ident(value["request"], REQUEST)}
SAY = {"message": ident, "text": lambda value: text(value, WORDS),
       "files": lambda value: isinstance(value, list) and len(value) <= FILES and all(map(attachment, value)),
       "resume": lambda value: isinstance(value, bool)}
STOP = {"life": lambda value: type(value) is int and value >= 0, "request": lambda value: ident(value, REQUEST)}


def fields(data: bytes, shape: dict, more: dict) -> dict:
    """The JSON object on stdin, with exactly these fields and each what it should be. Those of `more` may be left out."""
    try:
        found = json.loads(data.decode())
    except (ValueError, RecursionError):
        raise Wrong("What came on stdin is not JSON.") from None
    if not isinstance(found, dict) or set(found) - set(more) != set(shape):
        raise Wrong(f"stdin takes exactly these fields: {', '.join(shape)}")
    for name, good in {**shape, **more}.items():
        if name in found and not good(found[name]):
            raise Wrong(f"stdin: `{name}` is not what it should be")
    return found


def given(engine, shape: dict, more: dict | None = None) -> dict:
    try:
        return fields(engine.stdin_bytes(STDIN, "input"), shape, more or {})
    except Wrong as exc:
        raise engine.Refused(str(exc)) from exc


def only_t3(args, engine, stray: tuple[str, ...]) -> None:
    """Before anything is read: who types `--from t3`, and that nothing else was typed with it."""
    if args.source != "t3":
        raise engine.Refused("--stdin goes with --from t3.")
    if engine.speaker() != "user":
        raise engine.Refused(NOT_OURS)
    if not args.stdin:
        raise engine.Refused("--from t3 takes the rest on stdin: add --stdin")
    if found := [name for name in stray if getattr(args, name)]:
        raise engine.Refused(f"--from t3 does not take: {', '.join(found)}")


def as_the_run(run) -> None:
    """The PATH and tmux the run was started with: what T3's server passes down may not find them."""
    os.environ["PATH"] = run.config.get("path") or os.environ.get("PATH", "")
    saved = run.get("launch_env", run.config.get("launch_env"))
    if isinstance(saved, dict):
        for name in t3.LAUNCH_ENV:
            os.environ.pop(name, None)
            if name in saved:
                os.environ[name] = saved[name]


# -- start ---------------------------------------------------------------------
def start(args, engine) -> int | None:
    only_t3(args, engine, ("goal", "file", "compare", "one_vendor", "size", "use", "model", "effort", "long", "trust",
                           "attach", "limit"))
    data = given(engine, START, TAPPED)
    cwd = engine.Path(args.cwd or "")
    if not cwd.is_absolute() or not cwd.is_dir():
        raise engine.Refused("--from t3 starts in the thread's folder: --cwd takes the full path of one that exists.")
    cwd, thread = cwd.resolve(), data["thread"]
    with locked(thread, "start", wait=False) as mine:
        if not mine:
            print("A run is being started for this thread just now.", file=sys.stderr)
            return engine.NOT_YET
        try:
            record = read(thread)
        except (OSError, ValueError) as exc:  # It may name a run, so none is made beside it.
            said = f"This thread's file cannot be read, so nothing is started: {file_of(thread)}"
            raise engine.Refused(said) from exc
        if record and record["run"]:
            return already(record["run"], engine)
        notes = io.StringIO()
        try:
            with contextlib.redirect_stdout(notes):  # What it notes comes after the first lines.
                config = checked(args, engine, cwd, data["goal"], data.get("trust"))
        except engine.Refused as exc:
            said = t3.clean((str(exc).splitlines() or ["Not started."])[0])
            with changing(thread) as record:
                record.update(refused=said, trust=getattr(exc, "card", None))
            raise engine.Refused(said) from exc
        step("checked")
        with contextlib.redirect_stdout(notes):
            config = engine.run_config(args, config, data["goal"].strip(), cwd, [])
        config["t3_thread"] = {"id": thread, "project": data["project"]}
        run = engine.new_run(config, cwd)
        with contextlib.closing(run.db):
            step("made")
            run_side(run, data)
            engine.project_map.refresh(run)
            if config.get("lead_trust"):
                run.log("trust", f"the user said yes in T3 to {config['lead_trust']['folder']} ({data['trust']['request']})")
            with run.tx(durable=True):
                run.set("t3.said", data["messages"])
            step("files")
            # Before the run is live: patrol revives any active run, so the other order could give a thread two.
            with changing(thread) as record:
                record.update(run=run.name, refused=None, trust=None, project=data["project"], cwd=str(cwd))
                for one in record["goal"]:  # Only which messages it was made of is still asked.
                    one["text"] = keys.masked(one["text"])
            step("linked")
            engine.go_live(run)
            step("live")
        print(STARTED.format(name=run.name, folder=cwd, lead=config["orch"]["pool"].capitalize(), cap=config["cap"]))
        print(notes.getvalue(), end="")
    return None


def checked(args, engine, cwd, goal: str, tapped: dict | None = None) -> dict:
    """The run's settings, or why none can be started here. Nothing is made before this has passed."""
    if t3.switched_off():
        raise engine.Refused(VIEW_OFF)
    if not engine.shutil.which("tmux"):
        raise engine.Refused(NO_TMUX)
    mine = engine.merged_settings()
    lead = args.orch or mine["orch"]["pool"]
    agent = (mine["pools"].get(lead) or {}).get("agent")
    there = engine.programs_here()
    if args.orch and agent in PROGRAMS and agent not in there:
        raise engine.Refused(NO_PROGRAM.format(command=agent, lead=lead.capitalize()))
    yes = trusted(engine, agent, cwd, tapped) if agent in there else None
    # As `cmd_start`: a goal that names the other vendor is not started without it.
    config = engine.load_config(cwd, args.orch, both=bool(re.search(r"\b(codex|astra|gpt)\b", goal, re.I)), in_t3=True,
                                accepted=yes and agent)
    if config.get("t3") != "auto":
        raise engine.Refused(VIEW_OFF)
    used = config["pools"][config["orch"]["pool"]]["agent"]
    if used != agent:
        yes = trusted(engine, used, cwd, tapped)
    room(engine, config)
    if yes:
        config["lead_trust"] = yes
    return config


def card_for(engine, agent: str, cwd) -> dict | None:
    """What the thread's card shows of a folder to trust, or None when a card may not ask: too wide, or not all of its
    name can be shown."""
    folder = str(engine.panes.asked_about(cwd))
    digest = trust.state(folder, str(cwd))
    if not digest or any(trust.too_wide(engine.Path(one)) or not t3.shown_whole(one, 600) for one in (folder, str(cwd))):
        return None
    return {"agent": agent, "folder": folder, "cwd": str(cwd), "digest": digest, "brings": trust.brings(folder, str(cwd))}


def trusted(engine, agent: str, cwd, tapped: dict | None = None) -> dict | None:
    """Refused where the lead would stop at its trust question. The user's tap on the card about this very folder, as it
    still is, lets it start: the supervisor then answers the lead's question, and what it needs for that is returned."""
    if engine.panes.trusts(agent, cwd) is False:  # Unknown starts: a dialog then shows as "needs you".
        card = card_for(engine, agent, cwd)
        about = {name: card[name] for name in ("agent", "folder", "digest")} if card else None
        if about and tapped and all(tapped[name] == value for name, value in about.items()):
            return about
        parent = os.path.dirname(os.path.realpath(cwd))
        base = os.environ.get("T3CODE_HOME") or os.path.join(os.path.expanduser("~"), ".t3")
        # Only Claude lets a parent's trust cover a folder, and not a repository.
        scratch = agent == "claude" and parent == os.path.realpath(os.path.join(base, "scratch")) \
            and not os.path.exists(os.path.join(cwd, ".git"))
        said = NOT_TRUSTED_SCRATCH if scratch else NOT_TRUSTED
        refused = engine.Refused(said.format(program=PROGRAMS[agent], folder=cwd, command=agent, parent=parent))
        refused.card = card
        raise refused
    return None


def room(engine, config: dict) -> None:
    """Memory is what limits how many runs there can be: there must be some for a lead and one worker."""
    found = engine.capacity.memory()
    limits = config.get("memory", {})
    need = limits.get("reserve_mb", 0) + 2 * limits.get("pane_mb", 0)
    if not found or found[0] >= need * engine.capacity.MB:
        return
    running = [run.name for run in engine.all_runs([])
               if run.get("status") == "active" and engine.panes.session_exists(run)]
    rest = f" Open now: {', '.join(running)}. Stop one, or try later." if running else " Try later."
    raise engine.Refused(NO_MEMORY.format(free=found[0] // engine.capacity.MB, need=-(-need // 100) * 100, rest=rest))


def run_side(run, data: dict) -> None:
    """The thread is the run's lead thread before the run is live, so the keeper finds it there and makes no other."""
    lead = {"id": data["thread"], "key": os.urandom(16).hex(), "sent": time.time(), "own": True, "title": ""}
    from store import write_atomic
    threads = {"project": data["project"], "lanes": {"lead": lead}}
    write_atomic(run.dir / "t3" / "threads.json", json.dumps(threads, indent=1))
    write_atomic(run.dir / "t3" / "lead.json", json.dumps({"sessions": [data["session"]], "session": data["session"]}))


def already(name: str, engine) -> None:
    """The thread has its run. One that a killed start left short of live, or without its session, is brought up."""
    if not (engine.home() / name / "run.json").is_file():
        raise engine.Refused(f"The run of this thread, {name}, is no longer on disk. Open a new thread.")
    run = engine.Run(engine.home() / name)
    with contextlib.closing(run.db):
        revive(run, engine)
    print(f"Run {name} is already there for this thread.")


def revive(run, engine) -> None:
    status = run.get("status")
    if status is not None and not (status == "active" and engine.panes.session_gone(run)):
        return
    as_the_run(run)
    with contextlib.redirect_stdout(io.StringIO()):
        if status is None:
            engine.resume(run, by_user=False)
        else:
            engine.rebuild(run)  # Which stops a run that keeps being cut off.


# -- say, stop -------------------------------------------------------------------
def say(args, engine) -> None:
    """The user's words from the thread to the lead, once however often the same message comes."""
    only_t3(args, engine, ("text", "now"))
    if args.to != "orch" or not args.run:
        raise engine.Refused("From T3 it is: orch say orch --from t3 --run RUN --stdin")
    data = given(engine, SAY)
    if not data["text"].strip() and not data["files"]:
        raise engine.Refused("stdin: there are no words and no files to pass on")
    if t3.switched_off():
        raise engine.Refused(NOT_PASSED)
    run = engine.pick(args.run)
    if orphan(run):
        raise engine.Refused(f"{run.name} is a start that did not finish, and no thread's run.")
    decisions, handover = engine.decisions, engine.handover
    message = data["message"]
    with run.tx(durable=True):
        said = run.get("t3.said", [])
        new = message not in said
        if new:
            # It may have finished since the agent looked: nobody would be left to read the words.
            if run.get("status") == "finished" and not data["resume"]:
                raise engine.Refused(JUST_FINISHED)
            words, _ = keys.put_away(run.dir, "message", data["text"])
            body = "\n".join([words, *(f"(Attached in T3: {path})" for path in data["files"])])
            sent = run.send("orch", "user", body + decisions.reminder(run, from_t3=True))
            # `relayed` keeps them from being quoted for a held question, also by the engine a run started with.
            run.set("relayed", [*run.get("relayed", []), sent])
            run.set("t3.typed", [*run.get("t3.typed", []), sent])
            run.set("t3.said", [*said, message][-SAID:])
            if data["resume"]:
                run.set("t3.resume", message)
            run.met("orch")
            handover.call(run, words=True)
    step("delivered")
    as_the_run(run)
    if run.get("t3.resume") == message:
        with open(run.dir / "rebuild.lock", "a+") as lock:  # Not beside a patrol's rebuild, or a second agent's.
            fcntl.flock(lock, fcntl.LOCK_EX)
            if run.get("t3.resume") == message:
                # Not one that is up again: resuming it would restart its lead and void a /stop card for nothing.
                if run.get("status") != "active":
                    with contextlib.redirect_stdout(io.StringIO()):
                        engine.resume(run)
                step("resumed")
                run.set("t3.resume", None)
    revive(run, engine)
    engine.ensure_supervisor(run)
    print(f"sent to orch in {run.name}" if new else "already delivered")
    if later := handover.read_at(run, time.time()):
        print(later)


def stop(args, engine) -> None:
    """The stop behind a proved tap: only of the run as it was when its card was shown."""
    only_t3(args, engine, ())
    if not args.run:
        raise engine.Refused("From T3 it is: orch stop RUN --from t3 --stdin")
    data = given(engine, STOP)
    run = engine.pick(args.run)
    as_the_run(run)
    with run.tx(durable=True):  # A resume meanwhile is seen here, not stopped.
        done = run.get("t3.stops", [])
        again = data["request"] in done
        if data["life"] != run.get("life", 0) or again and run.get("status") == "active":
            raise engine.Refused(RESUMED)
        if not again and run.get("status") == "finished":
            raise engine.Refused(HAS_FINISHED)
        if not again:
            engine.mark_stopped(run)
            run.set("t3.stops", [*done, data["request"]][-50:])
    step("stopped")
    engine.shut_down(run)  # Again for a tap that was seen: a kill may have cut it off, and twice changes nothing.
    print(f"stopped {run.name}")
