#!/usr/bin/env python3
"""Run long jobs unattended: an orch pane plans, worker panes do, a supervisor watches."""

from __future__ import annotations

import argparse
import contextlib
import fcntl
import io
import json
import os
import re
import select
import shlex
import shutil
import signal
import subprocess
import sys
import time
import unicodedata
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

if __name__ == "__main__" and sys.argv[1:2] in (["t3-agent"], ["_t3"]):  # Both stay running and small: none of what follows is loaded.
    import t3
    os.execv(sys.executable, t3.command(*(["keep", *sys.argv[2:]] if sys.argv[1] == "_t3" else [])))

import allowed  # noqa: E402
import briefing  # noqa: E402
import capacity  # noqa: E402
import claims  # noqa: E402
import contact  # noqa: E402
import debate  # noqa: E402
import decisions  # noqa: E402
import digest as news_digest  # noqa: E402
import files  # noqa: E402
import keys  # noqa: E402
import from_t3  # noqa: E402
import handover  # noqa: E402
import held  # noqa: E402
import ledger  # noqa: E402
import lessons  # noqa: E402
import limits  # noqa: E402
import load  # noqa: E402
import news  # noqa: E402
import outside  # noqa: E402
import panes  # noqa: E402
import patrol  # noqa: E402
import policy  # noqa: E402
import project_map  # noqa: E402
import refusal  # noqa: E402
import room  # noqa: E402
import runner  # noqa: E402
import spend  # noqa: E402
import supervisor  # noqa: E402
import t3  # noqa: E402
import testrun  # noqa: E402
import trust  # noqa: E402
from store import IDLE, LIVE, Run, Unclear, all_runs, append, digest, find_run, flush_path, home, make_dirs, project, write_atomic  # noqa: E402

SKILL = Path(__file__).resolve().parents[1]
START_WAIT = 20  # seconds to watch a new run come up before saying it has not
MERGE_WAIT = 60
MAX_BLOCKS = 6  # The CLI stops honouring a Stop hook after 8 in a row.
NEEDS_PERSON = ("billing", "invalid", "model", "permission")


class Refused(Exception):
    """A request that cannot be carried out, with a message that says what to do instead."""


NOT_YET = 75  # The request can be retried. argparse uses 2 for bad syntax.


# -- who is calling --------------------------------------------------------
def caller(run: Run) -> dict | None:
    return run.pane(os.environ.get("CORTEX_ORCH_PANE"))


# An agent's shell carries one of these. Outside a run's panes it speaks for the user, not as them.
AGENT_MARKS = t3.AGENT_MARKS


def speaker(contact: bool = False) -> str:
    """Who is typing: the "user" in their own terminal, their "contact", or the "lead" (any pane of a run)."""
    if os.environ.get("CORTEX_ORCH_PANE") or os.environ.get("CORTEX_ORCH_RUN"):
        return "lead"
    return unpaned(contact)


def unpaned(contact: bool = False) -> str:
    """"contact" or "user", for who is in no pane."""
    return "contact" if contact or any(os.environ.get(mark) for mark in AGENT_MARKS) else "user"


def need_orch(run: Run) -> None:
    """The user may do anything. A pane may only steer the run if it is the current orch."""
    pane = caller(run)
    if not pane:
        return
    if pane["role"] != "orch":
        raise Refused("Workers may only use: orch report, orch say, orch inbox.")
    if run.get("orch") != pane["name"]:
        rotation = run.get("rotation") or {}
        raise Refused("Run `orch ack` first to take over." if rotation.get("to") == pane["name"]
                      else "You have been replaced by a newer orch. Stop here.")


def task_arg(run: Run, text: str) -> dict:
    match = re.fullmatch(r"[Tt]?(\d+)", text)
    task = run.task(int(match[1])) if match else None
    if not task:
        raise Refused(f"No task {text}. See: orch board")
    return task


def read_text(value: str | None) -> str | None:
    if value is None:
        return None
    if value == "-":
        return sys.stdin.read()
    path = Path(value).expanduser()
    if not path.is_file():
        raise Refused(f"No such file: {value}")
    return path.read_text(encoding="utf-8")


# -- run lifecycle ---------------------------------------------------------
def merged_settings() -> dict:
    """The pools and settings Cortex comes with, with the user's own over them."""
    config = json.loads((SKILL / "assets" / "pools.json").read_text(encoding="utf-8"))
    base = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
    path = base / "cortex" / "orch.json"
    if path.is_file():
        try:
            mine = json.loads(path.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            raise Refused(f"{path} is not valid JSON: {exc}") from exc
        for name, pool in mine.pop("pools", {}).items():
            if pool is None:
                config["pools"].pop(name, None)
            else:
                config["pools"][name] = {**config["pools"].get(name, {}), **pool}
        for key, value in mine.items():
            config[key] = {**config[key], **value} if isinstance(config.get(key), dict) else value
    return config


def programs_here() -> dict[str, str]:
    return {"claude": "fake", "codex": "fake"} if os.environ.get("CORTEX_ORCH_AGENT_CMD") else panes.find_programs()


def load_config(cwd: Path, orch: str | None = None, extra: tuple[str, ...] = (), both: bool = False,
                compare: bool = False, in_t3: bool = False, accepted: str | None = None) -> dict:
    """`accepted` is the provider whose trust question the user said yes to beforehand."""
    config, programs = merged_settings(), programs_here()
    if not programs:
        raise Refused("Install Claude Code or Codex first: neither `claude` nor `codex` is on your PATH.")
    uses_codex = any(pool and pool.get("agent") == "codex" for pool in config["pools"].values())
    untrusted = uses_codex and programs.get("codex") not in (None, "fake") and accepted != "codex" \
        and not panes.codex_trusts(cwd)
    # The orch can answer a Codex worker's trust question, but not its own. With --compare there is no orch yet.
    if untrusted and (compare or "claude" not in programs or trust.why_not({"cwd": str(cwd)}, str(cwd))):
        programs.pop("codex")
        untrusted = False
        if both:
            raise Refused(f"This job wants both vendors, but Codex does not trust {cwd} yet.\nFix it once: run `codex` "
                          "there and accept. Or go ahead with Claude alone: --one-vendor")
        print(f"note: running without Codex workers, because Codex does not trust {cwd} yet. "
              "To use them, run `codex` there once and accept.")
    elif untrusted:
        if not in_t3:  # A thread has its own words, below.
            print(f"note: Codex does not trust {cwd} yet, so the orch is asked to answer for its Codex workers. "
                  "A Codex orch needs you to run `codex` there once and accept.")
        config["codex_untrusted"] = True
    wanted = {*extra, *([orch] if orch else [])}
    unknown = wanted - set(config["pools"])
    if unknown:
        raise Refused(f"No pool {', '.join(sorted(unknown))}. Choose from: {', '.join(config['pools'])}")
    # A pool marked "off" can cost extra money, so it takes a clear yes from the user.
    config["pools"] = {name: pool for name, pool in config["pools"].items()
                       if pool.get("agent") in programs and (not pool.get("off") or name in wanted)}
    for name, pool in config["pools"].items():
        pool.setdefault("max", 2)
        pool.setdefault("use", "")
    if in_t3 and untrusted and any(pool["agent"] == "codex" for pool in config["pools"].values()):
        print("Codex does not trust this folder yet, so the lead is asked to answer that for its Codex workers.")
    # Without the other vendor, reviews still happen, just not across vendors.
    config["judges"] = [name for name in config["judges"] if name in config["pools"]]
    if not config["judges"]:
        raise Refused(f"None of the `judges` pools is available. Choose from: {', '.join(config['pools'])}")
    config["review"] = {agent: name if name in config["pools"] else config["judges"][0]
                        for agent, name in config["review"].items()}
    leads = [name for name in config["pools"] if not (untrusted and config["pools"][name]["agent"] == "codex")]
    if orch:
        if orch not in leads:
            raise Refused(f"`{orch}` cannot run the job here, because its CLI is missing or does not trust this folder.")
        config["orch"] = {"pool": orch}
    elif config["orch"]["pool"] not in leads:
        able = [name for name in (*config["judges"], *leads) if name in leads]
        if not able:
            raise Refused(f"No pool can run the orch: a Codex orch needs Codex to trust {cwd}. Run `codex` there once.")
        config["orch"] = {"pool": able[0]}
        print(f"note: the orch will run on `{able[0]}`.")
    settings = [("claude_tools", config.get("claude_tools", "short")),
                *((f"pools.{name}.tools", pool["tools"]) for name, pool in config["pools"].items() if "tools" in pool)]
    for name, value in settings:
        if not panes.tool_setting(value):
            raise Refused(f'`{name}` is "short", "full" or a list of tool names like ["Bash", "Read"], not {json.dumps(value)}.')
    config["programs"] = programs
    return config


def open_session(run: Run) -> None:
    """Start tmux with the supervisor in it. The supervisor then starts the orch."""
    with run.tx(durable=True):
        done, message = panes.tmux(
            "new-session", "-d", "-s", run.config["session"], "-n", "board", "-x", "240", "-y", "70",
            "-c", run.config["cwd"], supervise_command(run),
        )
        if not done:
            raise Refused(f"tmux could not start: {message}")
        run.set("launch_env", {key: os.environ[key] for key in t3.LAUNCH_ENV if key in os.environ})


def supervise_command(run: Run) -> str:
    # The PATH of the shell that started the run: a revival from cron has almost none.
    keep = [f"PATH={run.config.get('path') or os.environ.get('PATH', '')}"]
    keep += [f"{key}={os.environ[key]}" for key in (
        "CORTEX_ORCH_HOME", "CORTEX_ORCH_TMUX_SOCKET", "CORTEX_ORCH_AGENT_CMD", "T3CODE_HOME") if os.environ.get(key)]
    return shlex.join(["env", "-u", "CORTEX_ORCH_PANE", *keep, str(run.dir / "bin" / "orch"), "_supervise"])


STALE = 30              # seconds without a completed pass before the supervisor is looked into
HUNG_SUPERVISOR = 120   # and before one that still holds the lock is killed
MAX_REVIVALS = 5        # in an hour


def lock_holder(run: Run) -> int | None:
    """The process that holds this run's supervisor lock: its id, 0 if unknown, None if nobody does."""
    try:
        with open(run.dir / "supervisor.lock", "r+") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return None
            except OSError:
                text = lock.read().strip()
                return int(text) if text.isdigit() else 0
    except OSError:
        return None


def stop_hung(pid: int, run: Run) -> bool:
    """Kill a supervisor that no longer does anything, after making sure the process is that one."""
    found = subprocess.run(["ps", "-ww", "-o", "command=", "-p", str(pid)], text=True, capture_output=True).stdout
    if "_supervise" not in found or str(run.dir) not in found:
        return False
    with contextlib.suppress(OSError):
        os.kill(pid, signal.SIGKILL)
        time.sleep(0.3)
    return lock_holder(run) is None


def ensure_supervisor(run: Run) -> str:
    """Bring the supervisor back if it died or hung. Safe to call from anywhere, as often as you like."""
    age = supervisor.heartbeat_age(run)
    if run.get("status") != "active" or age < STALE or not panes.session_exists(run):
        return ""
    holder = lock_holder(run)
    if holder is not None and age < HUNG_SUPERVISOR:
        return ""
    with run.tx():
        now = time.time()
        recent = [at for at in run.get("revivals", []) if now - at < 3600]
        if recent and now - recent[-1] < STALE:
            return ""  # Somebody else is doing it.
        run.set("revivals", [*recent, now])
    if len(recent) >= MAX_REVIVALS:
        run.need("engine", "The run's engine keeps dying, so nothing moves. Tell the agent you talk to to resume the run; "
                           "log.md in the run folder says why. Last resort: cortex orch resume")
        return "keeps dying; the user was asked"
    if holder is not None and not stop_hung(holder, run):
        run.need("engine", "The run's engine hangs and could not be stopped. Tell the agent you talk to to stop the run and "
                           "resume it. Last resort: cortex orch stop, then cortex orch resume")
        return "hangs and could not be stopped"
    panes.tmux("new-window", "-d", "-t", f"={run.config['session']}:", "-n", "board", supervise_command(run))
    run.log("engine", f"supervisor restarted after {int(age)}s without a pass")
    return "supervisor restarted"


def run_config(args, config: dict, goal: str, cwd: Path, trusted: list[Path]) -> dict:
    """What a new run keeps as its run.json, but for the session's name."""
    size = args.size or ("small" if args.compare else "medium")
    config.update(goal=goal, cwd=str(cwd), cap=args.max or policy.SIZES[size])
    config.update(path=os.environ.get("PATH", ""), one_vendor=args.one_vendor, trust=[str(path) for path in trusted])
    # Taken before any worker starts: a repository that is not on this list is not one the user started the run with.
    config["repos"], whole = trust.record([str(cwd), *config["trust"]])
    if not whole:
        print("note: too many folders to look through. The user is asked to trust any repository not reached.")
    for key in ("model", "effort"):
        if getattr(args, key):
            config["orch"][key] = getattr(args, key)
    return config


def new_run(config: dict, cwd: Path, compare: bool = False) -> Run:
    """A run's folder, up to its charter. It has no status yet, so nothing brings it up."""
    slug = re.sub(r"[^a-z0-9]+", "-", cwd.name.lower()).strip("-")[:24] or "run"
    name = stamp = f"{slug}-{time.strftime('%m%d-%H%M%S')}"
    extra = 1
    while (home() / name).exists():  # Two runs can start in the same second.
        extra += 1
        name = f"{stamp}-{extra}"
    config["session"] = f"orch-{name}"
    path = home() / name
    make_dirs(path.parent)
    path.mkdir(mode=0o700)
    flush_path(path.parent)
    config["goal"], _ = keys.put_away(path, "goal", config["goal"])  # It goes into every brief.
    write_atomic(path / "run.json", json.dumps(config, indent=2))
    # The run keeps its own copy, so updating Cortex cannot change a job midway.
    shutil.copytree(Path(__file__).resolve().parent, path / "engine", ignore=shutil.ignore_patterns("__pycache__"))
    shutil.copytree(SKILL / "references" / "guide", path / "guide")
    shim = path / "bin" / "orch"
    write_atomic(shim, f'#!/bin/sh\nexport CORTEX_ORCH_RUN={shlex.quote(str(path))}\n'
                       f'exec {shlex.quote(sys.executable)} {shlex.quote(str(path / "engine" / "orch.py"))} "$@"\n')
    shim.chmod(0o755)
    route = COMPARE_ROUTE.format(answer=path / "out" / "answer.md") if compare else ""
    write_atomic(path / "charter.md",
                 f"# Goal\n\n{config['goal']}\n\n{route}# Where\n\n{cwd}\n\n# Pools\n\n{pool_text(config)}\n")
    run = Run(path)
    latest = home() / "latest"  # An easy place to browse to.
    if latest.is_symlink() or not latest.exists():
        latest.unlink(missing_ok=True)
        latest.symlink_to(name)
    return run


def go_live(run: Run) -> None:
    """A run started from T3, once its thread names it. Cut off from here on, patrol brings it back like any other."""
    with run.tx(durable=True):
        run.set("status", "active")
        run.set("life", 1)  # Goes up with each resume, so an older card of T3's cannot stop a newer life.
        run.set("want_orch", {"why": "start"})
    from_t3.step("active")
    open_session(run)


def cmd_start(args) -> int | None:
    if args.source or args.stdin:
        return from_t3.start(args, sys.modules[__name__])
    if not shutil.which("tmux"):
        raise Refused(panes.NO_TMUX)
    goal = (read_text(args.file) if args.file else " ".join(args.goal)).strip()
    if not goal:
        raise Refused('Say what you want done: cortex orch start "goal"')
    cwd = Path(args.cwd or os.getcwd()).resolve()
    # Better to stop here than to find out from the verdict that one vendor checked itself.
    both = not args.one_vendor and (args.compare or bool(re.search(r"\b(codex|astra|gpt)\b", goal, re.I)))
    trusted = [Path(text).expanduser().resolve() for text in args.trust]
    if wrong := [str(path) for path in trusted if not path.is_dir()]:
        raise Refused(f"--trust takes a folder that exists, not {', '.join(wrong)}")
    config = load_config(cwd, args.orch, tuple(args.use), both, args.compare)
    try:
        spending = limits.parse(args.limit, config["pools"])
    except ValueError as exc:
        raise Refused(str(exc)) from exc
    rivals = rival_pools(config) if args.compare else []
    if both and args.compare and len({config["pools"][name]["agent"] for name in rivals}) < 2:
        raise Refused("--compare needs both Claude Code and Codex installed. With one of them: --one-vendor")
    config = run_config(args, config, goal, cwd, trusted)
    run = new_run(config, cwd, args.compare)
    path, name = run.dir, run.name
    with contextlib.closing(run.db):
        run.set("status", "active")
        project_map.refresh(run)
        if spending:
            who = "contact" if speaker() == "contact" else "user"  # Given at the start, so the user's.
            limits.change(run, spending, who, start=True)
        if args.compare:
            # The engine runs the whole exchange. The orch starts only once there are verdicts to weigh.
            (path / "out").mkdir()
            with run.tx():
                numbers = [ask(run, f"Answer {index}", COMPARE_BRIEF.format(goal=config["goal"]), name, str(cwd))
                           for index, name in enumerate(rivals, 1)]
                run.set("compare", numbers)
                run.set("comparison", {"answers": numbers, "debates": []})
            asked = f"Two separate {rivals[0]} sessions" if rivals[0] == rivals[1] else " and ".join(rivals)
            print(f"{asked} are asked to answer separately, then each answer is challenged against the other.")
        else:
            run.set("want_orch", {"why": "start"})
        if args.long:
            run.set("pin", "started with --long")
        open_session(run)
        contact.note(path, True, False, starts=True)  # Whoever started it from an agent's shell leads it.
        print(f"started {name}\n\n  watch   cortex orch attach\n  status  cortex orch status\n  talk    cortex orch say \"...\" --run {name}\n  stop    cortex orch stop {name}")
        if args.attach:
            attach(run)
        end = time.time() + START_WAIT
        while time.time() < end:
            if any(pane["status"] != "starting" for pane in run.panes()):
                return
            time.sleep(0.5)
        print("\nNothing has come up yet. It is probably showing a dialog only you can answer, such as "
              "trusting this folder. Look with: cortex orch attach")


COMPARE_BRIEF = """{goal}

Answer this yourself, from the sources. Change nothing in the project. Support every claim with evidence the reader can
check: a file and line, a document and page, or a command and its output. Say what is uncertain. Put the full answer in the
report."""

COMPARE_ROUTE = """# Route

This is a comparison. The engine asks for two separate answers, then has each one challenged against the other. This was
written before any of that happened. Run `orch brief` first: its COMPARISON section says who answered and reviewed, how
far each review got and how it ended. Claim nothing it does not show. Do not queue finished answers again or send them
back for polish.

If it says incomplete, recover what is missing or give a partial answer. To recover, `orch wake` parked work or
`orch revise` a failed answer; the engine opens the paired debates itself once both answers are in. After an abandoned
debate, `orch debate T1 T2` starts new ones. The section's header describes the engine's first pair of debates, so it
stays incomplete then; judge the later ones listed under it by their own verdicts.

Write the final answer to {answer}: first the answer itself, corrected for every point that was upheld, then what
both agree on, what was settled and why, and what is still open. Agreement alone is not proof. A partial answer starts by
saying what is missing. Read the reports with `orch show T1` and `orch show T2`. Accept the answers you used, cancel
work you give up on, then run `orch finish` with the answer in a few sentences.

"""


def rival_pools(config: dict) -> list[str]:
    """Two pools to answer the same question: one from each vendor if possible."""
    first, *rest = config["judges"]
    agent = config["pools"][first]["agent"]
    return [first, next((name for name in rest if config["pools"][name]["agent"] != agent), first)]


def pool_text(config: dict) -> str:
    return "\n".join(
        f"- `{name}` ({'thinking' if pool.get('class') == 'think' else 'doing'}, {'/'.join(filter(None, [pool['agent'], pool.get('model'), pool.get('effort')]))}, "
        f"up to {pool['max']}): {pool['use']}" for name, pool in config["pools"].items()
    )


def live(run: Run) -> bool:
    return run.get("status") == "active" and panes.session_exists(run)


def not_live(run: Run) -> str:
    """Why there is nothing to attach to, and what there is instead."""
    if run.get("status") == "finished":
        result = run.dir / "result.md"
        return f"{run.name} ({project(run)}) has finished. Its result: {result if result.is_file() else run.dir}"
    return f"{run.name} ({project(run)}) stopped before finishing. Tell the agent you talk to to resume it. Last resort: cortex orch resume {run.name}"


def attach(run: Run) -> None:
    if not live(run):
        raise Refused(not_live(run))
    verb = "switch-client" if os.environ.get("TMUX") else "attach-session"
    command = [*panes.tmux_command(), verb, "-t", f"={run.config['session']}"]
    os.execvp(command[0], command)


def cmd_attach(args) -> None:
    """Only a live run can be attached to, so this has its own choice; other commands keep find_run's."""
    if args.run or os.environ.get("CORTEX_ORCH_RUN"):  # A run's own pane means that run.
        return attach(pick(args.run, reading=True))
    runs, here = all_runs(), Path.cwd().resolve()
    around = [run for run in runs if here.is_relative_to(project(run))]
    closest = max((project(run) for run in around), key=lambda path: len(path.parts), default=None)
    local = [run for run in around if project(run) == closest]
    open_ = [run for run in runs if live(run)]
    mine = [run for run in open_ if run.name in {run.name for run in local}]
    if len(mine) == 1:
        return attach(mine[0])
    if not mine and len(open_) == 1:
        # Flushed, because tmux takes this process over.
        print(f"No run of this folder is live. Attaching to the only live one: {open_[0].name} ({project(open_[0])})", flush=True)
        return attach(open_[0])
    if open_:
        raise Refused("\n".join(["Several runs are live. Name one:",
                                 *(f"  cortex orch attach {run.name}  # {project(run)}" for run in mine or open_)]))
    if local:
        raise Refused(f"No run is live. The last one here: {not_live(local[0])}")
    raise Refused("No run is live, and none belongs to this folder. See: cortex orch list" if runs
                  else 'No runs yet. Start one: cortex orch start "goal"')


def cmd_spend(args) -> None:
    try:
        print(spend.report(args.run, args.json, args.contact_session))
        if not args.contact_session:  # That one is asked to write nothing.
            contact.note(spend.locate(args.run), False, bool(args.run))
    except spend.Problem as exc:
        raise Refused(str(exc)) from exc


def cmd_ledger(args) -> None:
    try:
        print(ledger.report(args.run, args.json, args.moments, args.seed, tuple(args.exclude)))
    except spend.Problem as exc:
        raise Refused(str(exc)) from exc


LISTED = 5  # Runs a refusal names before it says how many it left out.
NEEDS_ACTIVE = ("check", "debate", "stop")
TASK_COMMANDS = ("accept", "merge", "revise", "cancel", "park", "wake", "say", "edit", "move")


def takes(run: Run) -> bool:
    """Whether the command being typed could do anything to this run."""
    command, first = [*sys.argv[1:3], "", ""][:2]
    if command in TASK_COMMANDS and (task := re.fullmatch(r"[Tt](\d+)", first)) and not run.task(int(task[1])):
        return False
    status = run.get("status")
    if from_t3.orphan(run):
        return False
    if command in NEEDS_ACTIVE:
        return status == "active"
    return command == "merge" or status != "finished"  # Finished work may still need merging.


def pick(name: str | None, **how) -> Run:
    try:
        run = find_run(name, **{"can": takes, **how})
    except Unclear as exc:
        raise Refused(choices(exc)) from exc
    except ValueError as exc:
        raise Refused(str(exc)) from exc
    if not run:
        raise Refused(f"No run named {name}." if name else 'No runs yet. Start one: cortex orch start "goal"')
    PICKED[:] = [(run.dir, bool(name))]
    return run


PICKED: list = []  # (folder, named) of the run this command chose, for noting who leads it.


def note_contact(args) -> None:
    """After a command that was carried out: whoever typed it may be the run's contact."""
    sends = None if getattr(args, "source", None) else contact.sends(args.command, args)  # T3's server types for the user.
    if PICKED and sends is not None:
        contact.note(PICKED[0][0], sends, PICKED[0][1])


def choices(unclear: Unclear) -> str:
    """Why nothing was done, and each run's own command, which works where a command takes no --run."""
    if not unclear.runs:
        command = sys.argv[1]
        advice = f"\n{START_ONE}" if command in ("check", "debate") else " See: cortex orch list"
        what = f"is waiting on {sys.argv[2]}" if command == "decide" and sys.argv[2:] else f"can take `{command}`"
        return f"{unclear} No run {what}.{advice}"
    lines = [f"{unclear} Name the one you mean, checking the project beside it:"]
    lines += [f"  {shlex.join([str(run.dir / 'bin' / 'orch'), *sys.argv[1:]])}  # {project(run)} ({run.get('status')})"
              for run in unclear.runs[:LISTED]]
    if len(unclear.runs) > LISTED:
        lines.append(f"  and {len(unclear.runs) - LISTED} more, not shown. See: cortex orch list")
    return "\n".join(lines)


def cmd_list(_args) -> None:
    broken: list = []
    runs = all_runs(broken)
    for name, why in broken:
        print(f"{name}: left out, it cannot be read: {why}")
    for run in runs:
        state = run.get("status") or "not started"
        if state == "active" and not panes.session_exists(run):
            state = "interrupted"
        elif state == "active" and supervisor.unwatched(run):
            state = "not watched"
        elif state == "active" and run.get("asleep"):
            state = "asleep"
        left = len(lessons.grouped(lessons.waiting(run))) if state != "active" else 0
        note = f"  [{left} lessons not stored: {run.dir / 'lessons.md'}]" if left else ""
        print(f"{run.name:<36} {state:<12} {run.config['goal'].splitlines()[0][:70]}{note}")
    if not runs:
        print("No runs yet.")


def cmd_status(args) -> None:
    run = pick(args.run, reading=True)
    did = ""
    # Looking from somewhere else must not restart anything there.
    if args.run or os.environ.get("CORTEX_ORCH_RUN") or Path.cwd().resolve().is_relative_to(project(run)):
        did = ensure_supervisor(run)
    print(supervisor.board(run, restarted=did == "supervisor restarted"))
    if run.get("status") == "active" and not panes.session_exists(run):
        print("\nInterrupted: its tmux session is gone. Tell the agent you talk to to resume the run. "
              f"Last resort: cortex orch resume {run.name}")


def cmd_digest(args) -> None:
    run = pick(args.run, reading=True)
    wait = seconds(args.wait) if args.wait else 0
    contact.note(run.dir, False, bool(args.run))  # Now: a wait may be cut off before it ends.
    folder = run.dir
    run.db.close()  # Nothing of the run is held while it waits.
    news_digest.run(folder, wait)


def shelve(run: Run) -> None:
    """Put running work back in the queue, remembering each session."""
    with run.tx():
        for task in run.tasks("running"):  # Its pane may already be dead, if settling its loss was interrupted.
            supervisor.lost_worker(run, task["num"], task["pane"], "stopped")
        for pane in run.panes():
            run.set_pane(pane["name"], status="dead")


def mark_stopped(run: Run) -> None:
    with run.tx(durable=True):
        if run.get("status") == "active":
            run.set("status", "stopped")
            run.log("run", "stopped")  # The contact's count runs until the last event.
        run.set("asleep", None)  # A run the user stopped never wakes by itself.
        run.set("called", None)
        run.set("t3.resume", None)  # Nor for words from T3 whose resume was cut off before this.
        run.met("engine", "asleep")


def shut_down(run: Run) -> None:
    shelve(run)
    panes.tmux("kill-session", "-t", f"={run.config['session']}")


def cmd_stop(args) -> None:
    if args.source or args.stdin:
        return from_t3.stop(args, sys.modules[__name__])
    run = pick(args.run)
    need_orch(run)
    mark_stopped(run)
    shut_down(run)
    print(f"stopped {run.name}. Continue later with: cortex orch resume {run.name}")


def cmd_resume(args) -> None:
    run = pick(args.run, own=True)
    need_orch(run)
    resume(run)


def lead_stays(run: Run, pane: dict | None) -> str | None:
    """What the lead of a run that just finished is doing, if it can go on with the chat it has: "busy" or "idle".

    None where it is gone, out of usage or shows anything but its prompt: then a new one is opened.
    """
    if run.get("status") != "finished" or not pane or not pane["pane_id"] or pane["status"] not in ("busy", "idle"):
        return None
    if (panes.pane_states(run) or {}).get(pane["pane_id"]) is not False or handover.shut(run, pane):
        return None
    if panes.working(pane["pane_id"]):
        return "busy"
    return None if panes.composer(panes.capture(pane["pane_id"])) is None else "idle"


def resume(run: Run, by_user: bool = True) -> None:
    """Bring a run back. Not `by_user`, it is the engine rebuilding one that was cut off: a sleep goes on, and nobody
    is taken to be signed in."""
    if not shutil.which("tmux"):
        raise Refused(panes.NO_TMUX)
    if run.config.get("t3_thread") and run.get("status") is None:  # A start from T3 that was cut off.
        if from_t3.orphan(run):
            raise Refused(f"{run.name} is a start from T3 that did not finish, and no thread's run. Writing in the "
                          "thread again starts one.")
        go_live(run)
        print(f"resumed {run.name}")
        return
    decisions.write(run)
    for agent in ("claude", "codex") if by_user else ():  # The user says go: try again, whatever the sign-in looked like.
        run.signed_in(agent)
    alive = panes.session_exists(run)
    current = run.pane(run.get("orch"))
    if alive and run.get("status") == "active" and current and current["status"] in ("starting", "busy", "idle", "attention"):
        run.met("orch")
        ensure_supervisor(run)
        print(f"{run.name} is already running.")
        return
    kept = lead_stays(run, current) if alive and by_user else None
    if not alive:
        shelve(run)
    for pane in run.panes("orch"):  # Never two orchs in one run.
        if kept and pane["name"] == current["name"]:
            continue
        panes.kill(pane["pane_id"])
        run.set_pane(pane["name"], status="dead")
    run.set("rotation", None)
    run.set("proving", None)
    with run.tx(durable=True):
        if by_user:
            run.set("life", run.get("life", 0) + 1)
        if kept:  # Its hooks were not heard since the finish.
            run.set_pane(current["name"], status=kept, seen=time.time(), blocks=0, warned=0, nags=0, rang=0, failures=0)
            run.send("orch", "supervisor", "The user took the finished run up again, and you still lead it. It is open: do what "
                                           "they ask, put questions with `orch ask`, and run `orch finish` again when it is done.")
            run.log("lead", f"{current['name']} stays: the run was resumed")
        run.set("status", "active")
    run.met("orch", "engine")
    run.set("orch_crashes", [])
    run.set("revivals", [])
    if not kept and not run.get("compare") and not run.get("asleep"):
        run.set("want_orch", {"why": "the run was resumed"})
    if by_user:
        handover.call(run)
    if alive:
        ensure_supervisor(run)
    else:
        open_session(run)
    print("\n".join(filter(None, [f"resumed {run.name}", by_user and handover.read_at(run, time.time())])))


# -- the orch's commands ---------------------------------------------------
def need_pool(run: Run, pool: str, why: str | None, worktree: bool, hard: bool, task: dict | None = None) -> None:
    """Enforce the same pool rules when adding, editing or moving work."""
    pools = run.config["pools"]
    if pool not in pools:
        raise Refused(f"No pool '{pool}'. Choose from: {', '.join(pools)}")
    if task and pool in refusal.barred(run, task["num"]):
        num = task["num"]
        raise Refused(f"{pool} already declined or was refused T{num}. Choose another pool, or: orch cancel T{num}.")
    if pools[pool].get("class") != "think":
        return
    if not why or not why.strip():
        raise Refused(f"{pool} is a thinking pool. If the brief already says what to do, a doing model can take it (orch add without "
                      "--pool). If the task is to decide, design or judge something, say why with --why.")
    if worktree and not hard and has_builder(run):
        raise Refused(f"{pool} is a thinking pool and does not write code. Use a doing pool, or add --hard when a doing model "
                      "already failed at it or the user asked for this model.")


def alternatives(run: Run, args, pool: str, worktree: bool, task: dict | None = None) -> list[str] | None:
    if args.alternates is None:
        return None
    names = [] if args.alternates == "none" else list(dict.fromkeys(split_list(args.alternates)))
    for name in names:
        need_pool(run, name, args.why, worktree, args.hard, task)
    return [name for name in names if name != pool]


def split_list(text: str) -> list[str]:
    return [part.strip() for part in text.split(",") if part.strip()]


def prerequisites(run: Run, text: str, num: int | None = None) -> tuple[list[int], list[str]]:
    parts = list(dict.fromkeys(part.upper() for part in split_list(text)))
    if not parts or parts == ["NONE"]:
        return [], []
    rests = [part for part in parts if part.startswith("Q")]
    known = decisions.every(run) if rests else {}
    unknown = [key for key in rests if key not in known]
    if unknown:
        raise Refused(f"No decision {', '.join(unknown)}. See: orch brief")
    if gone := [key for key in rests if known[key]["state"] == "withdrawn"]:
        raise Refused(f"{', '.join(gone)} was withdrawn and allows nothing. Rest the task on the question that was asked anew.")
    deps = []
    for part in parts:
        if part not in rests:
            task = task_arg(run, part)
            check_dependency(run, task)
            deps.append(task["num"])
    if num is not None and claims.circle(run, num, set(deps)):
        raise Refused(f"Those dependencies would make a circle for T{num}.")
    return list(dict.fromkeys(deps)), rests


def check_dependency(run: Run, task: dict) -> None:
    num = task["num"]
    if task["status"] == "cancelled":
        replacement = run.get(f"replacement.{num}")
        use = f" Use T{replacement} as the prerequisite." if replacement else ""
        raise Refused(run.cancelled_wait(num, run.dependents(num), replacement) + use)
    if task["status"] == "failed":
        raise Refused(f"T{num} failed. Revise it or choose another prerequisite.")


def builds_on(run: Run, deps: list[int], rests: list[str]) -> str:
    lines = [f"- T{dep}, {run.task(dep)['title']}: {run.task_dir(dep) / 'report.md'}"
             + (f" (its tests are run by code: `orch tests T{dep}` says how they went)" if testrun.wanted(run, dep) else "")
             for dep in deps]
    if rests:
        page = f": {run.dir / 'decisions.md'}" if run.config.get("brief_parts") != "on" else ""
        lines.append(f"- Decisions {', '.join(rests)}{page}")
    return "\n\n## Builds on\n\nRead these first:\n" + "\n".join(lines) + "\n" if lines else ""


def tools_asked(value: str | None) -> str | list[str] | None:
    try:
        return None if value is None else panes.parse_tools(value)
    except ValueError as exc:
        raise Refused(str(exc)) from exc


def more_tools(run: Run, num: int, asked: str | list[str] | None) -> None:
    """Add to what a task already has on top of the usual tools."""
    if asked is None:
        return
    had = run.get(f"tools.{num}") or []
    run.set(f"tools.{num}", "full" if "full" in (had, asked) else list(dict.fromkeys([*had, *asked])))


def cmd_add(args) -> None:
    run = pick(args.run)
    need_orch(run)
    pools = run.config["pools"]
    named = args.pool
    if not args.pool:
        args.pool = policy.doing_pool(pools, {agent: run.usage(agent) for agent in ("claude", "codex")}, time.time())
        if not args.pool:
            raise Refused(f"Say which pool: {', '.join(pools)}")
    need_pool(run, args.pool, args.why, args.worktree, args.hard)
    others = alternatives(run, args, args.pool, args.worktree)
    if args.check and args.check not in (*pools, "auto"):
        raise Refused(f"No pool '{args.check}' to check with. Choose from: {', '.join(pools)}")
    brief = read_brief(args.brief)
    test = test_command(args)
    tools = tools_asked(args.tools)
    cwd = str(Path(args.cwd or run.config["cwd"]).resolve())
    if args.base is not None and not args.worktree:
        raise Refused("--base needs --worktree.")
    if args.worktree and not files.git(cwd, "rev-parse", "--git-dir")[0]:
        raise Refused(f"{cwd} is outside a Git repository. Add --cwd with the repository's folder.")
    missing = files.uncommitted(cwd) if args.worktree and not args.from_commit else []
    if missing:
        raise Refused("A worktree starts from the last commit, so the worker would not see these uncommitted changes:\n  "
                      + "\n  ".join(missing[:12]) + "\nIf the task does not need them, add --from-commit. Otherwise leave out "
                      "--worktree, or ask the user to commit.")
    try:
        base = files.pick_base(cwd, args.base) if args.base is not None else None
    except RuntimeError as exc:
        raise Refused(str(exc)) from exc
    out = str((Path(cwd) / args.out).resolve()) if args.out else None
    claim = claims.names_at(split_list(args.claim or ""), cwd, cwd)
    with run.tx(durable=True):  # Neither a start nor a prerequisite's cancellation can split this change.
        need_orch(run)
        deps, rests = prerequisites(run, args.after or "")
        after = bool(deps or rests)
        kind = args.work or policy.work_kind(pools[args.pool], "work", after)
        warning = limits.before_queue(run, args.pool, args.model, kind)
        num = ask(run, args.title, brief, args.pool, cwd, args.worktree, out, deps=json.dumps(deps), model=args.model,
                  effort=args.effort, expect=seconds(args.next) if args.next else None, claim=claim, check=args.check,
                  builds=builds_on(run, deps, rests), test=test, work_kind=args.work, after=after)
        more_tools(run, num, tools)
        if named or others is not None:
            run.set(f"routed.{num}", args.pool)
            run.set(f"alternates.{num}", others or [])
        if base:
            run.set(f"start_base.{num}", base)
        if args.from_commit:
            run.set(f"from_commit.{num}", True)
        if rests:
            decisions.hold(run, num, rests)
        before, contested = claims.ahead(run, num)  # Here, so nothing starts between queueing and looking.
    if warning:
        print(warning)
    if rests:
        decisions.write(run)
    if args.why:
        run.log("route", f"T{num} to {args.pool}: {args.why}")
    after_them = f". It starts after {', '.join(f'T{one}' for one in before)} ({', '.join(contested)})" if before else ""
    print(f"T{num} queued in {args.pool}{after_them}")
    if INVENTED.search(brief):
        print("The brief asks for invented replies. If this reads or changes a real system, save a few real replies first (no keys in "
              "them) and name those files in the brief with `orch edit`: tests on invented ones pass while the real system disagrees.")
    note = batch_note(run, num)
    if note:
        print(note)
    try:
        note = trust_note(run, num, pools[args.pool]["agent"], cwd)
    except Exception as exc:  # The task is queued by now, and an `add` that seems to fail gets it queued twice.
        note = ""
        run.log("task", f"T{num}: could not look into folder trust: {exc}")
    if note:
        print(note)


INVENTED = re.compile(r"(?i)\bmock|\b(?:made-up|invented|fake)\s+(?:[\w-]+\s+){0,2}(?:repl|respons|output|answer|log)")


def test_command(args) -> dict | None:
    if args.test is None:
        if args.test_time:
            raise Refused("--test-time goes with --test.")
        return None
    limit = seconds(args.test_time or "10m")
    if not args.test.strip() or limit <= 0:
        raise Refused('Give the command and a time above nothing: --test "python -m unittest" --test-time 10m')
    return {"command": args.test, "limit": limit}


def cmd_tests(args) -> None:
    run = pick(args.run, reading=True)
    print(testrun.show(run, task_arg(run, args.task)))


def read_brief(value: str) -> str:
    brief = read_text(value) or ""
    if len(brief.split()) < 12:
        raise Refused("The brief is too thin for a worker who knows nothing else. Say what, where, limits, and what done means.")
    return brief


def has_builder(run: Run) -> bool:
    """Whether some doing model could be given a build now, by the limit that dispatch puts on its provider."""
    now, cap = time.time(), run.get("cap", run.config["cap"])
    return any(pool.get("class") == "do" and pool.get("max", 1) > 0
               and policy.worker_limit(cap, run.usage(pool["agent"]), now)[0] > 0 for pool in supervisor.pools_now(run).values())


def thinking_check(run: Run, task: dict) -> str | None:
    """The thinking pool that will check this task, or None."""
    pools, check = run.config["pools"], run.get(f"check.{task['num']}")
    if check == "auto":
        check = run.config["review"][pools[task["pool"]]["agent"]]
    return check if check and pools.get(check, {}).get("class") == "think" else None


def batch_note(run: Run, num: int) -> str:
    """Said when a second task gets its own thinking check, since one review of both costs less."""
    pool = thinking_check(run, run.task(num))
    # A check that has already run cannot be saved any more, so only work not yet reported counts.
    others = [task["num"] for task in run.tasks("queued", "running", "parked", "blocked", "failed", "review")
              if task["num"] != num and thinking_check(run, task)
              and (task["status"] != "review" or run.get(f"checking.{task['num']}"))]
    if not pool or not others:
        return ""
    batch = ",".join(f"T{one}" for one in [*others, num])
    return (f"One review of the batch is cheaper than a check for each. Queue further builds without --check, then:\n"
            f"  orch add \"Review the batch\" --brief FILE --pool {pool} --why \"...\" --after {batch}\n"
            "Checks already set still run; to save one, cancel that task and add it again without --check.")


def trust_note(run: Run, num: int, agent: str, cwd: str) -> str:
    """Ask the user now about a folder that would stop the worker at its trust question later."""
    folder = str(panes.asked_about(cwd))
    if not trust.why_not(run.config, cwd, folder) or panes.trusts(agent, cwd) is not False:
        return ""  # The orch can answer this one, and unknown is no reason to ask.
    with run.tx():
        waiting = supervisor.trust_asked(run)
        asked = waiting.get(folder, {})
        asked = {**asked, agent: sorted({cwd, *asked.get(agent, [])})}  # One need for the repository, each folder kept.
        run.set("trust", {**waiting, folder: asked})
        programs = " and ".join(f"`{one}`" for one in sorted(asked))
        # The same words for every task, so queueing more work there does not alert the user again.
        said = (f"Work is queued for {folder}, which {programs} does not trust yet, so a worker would stop at that question. "
                f"Only the user can accept it, by running {programs} there once.")
        run.need(f"trust {folder}", said)
    return said


def ask(run: Run, title: str, brief: str, pool: str, cwd: str, worktree: bool = False, out: str | None = None,
        claim: dict[str, bool] | None = None, check: str | None = None, builds: str = "", test: dict | None = None, **extra) -> int:
    """Queue one task, with a brief that also says where its output goes."""
    with run.tx():
        num = run.add_task(title, brief, pool, cwd, worktree=int(worktree), **extra)
        claims.wish(run, num, list(claim or {}), paths=claim)
        run.set(f"check.{num}", check)
        if test:
            run.set(f"test.{num}", test)
        tail = builds + files.where(run, num, cwd, worktree, out) + testrun.in_brief(test)
        run.set(f"tail.{num}", tail)  # What the engine added, so `edit` can keep it.
        write_atomic(run.task_dir(num) / "brief.md", brief.rstrip() + tail)
        (run.task_dir(num) / "out").mkdir(exist_ok=True)
    return num


def outside_agent(run: Run) -> bool:
    """An agent's shell outside the run's panes. A made-up pane name does not make it one of them."""
    return not caller(run) and (agent_shell() or bool(os.environ.get("CORTEX_ORCH_PANE")))


def cmd_edit(args) -> None:
    """Change the brief of unstarted work or the tests of open work."""
    run = pick(args.run)
    need_orch(run)
    test = test_command(args)
    edit_test = args.no_test or test is not None
    queued_edit = args.first or any(value is not None for value in
                                    (args.brief, args.after, args.pool, args.title, args.claim, args.why, args.alternates,
                                     args.tools))
    if not queued_edit and not edit_test:
        raise Refused("Give --brief, --test, --no-test, --after, --pool, --title, --claim, --why, --or, --tools or --first.")
    tools = tools_asked(args.tools or None)  # Empty takes the added ones away.
    brief = read_brief(args.brief) if args.brief is not None else None
    num = task_arg(run, args.task)["num"]
    with run.tx(durable=True):  # A start, report or test result can come in at any moment.
        need_orch(run)
        task = run.task(num)
        tail = run.get(f"tail.{num}")
        repair = task["status"] == "blocked" and run.get(f"cancelled_wait.{num}") and args.after is not None
        if queued_edit and (task["kind"] != "work" or task["status"] != "queued" and not repair
                            or task["session"] or limits.has_run(run, num) or tail is None):
            raise Refused(f"T{num} is {task['status']}; only queued work that never started can be edited. For a running "
                          f"worker: orch say T{num} \"...\". For reported work: orch revise T{num} \"...\"")
        if edit_test:
            try:  # Or whoever handed work in could choose what counts as passing.
                outside.may_take(run, num, caller(run), agent_shell())
            except outside.Refused as exc:
                raise Refused(str(exc)) from exc
        if edit_test and (task["kind"] != "work" or task["status"] in ("accepted", "cancelled", "failed")):
            raise Refused(f"T{num} is {task['status']}; only open work can have its test command changed.")
        changes = {}
        rests = run.get(f"rests.{num}", [])
        deps = json.loads(task["deps"])
        had = [*(f"T{dep}" for dep in deps), *rests]
        pool = args.pool if args.pool is not None else task["pool"]
        if args.pool is not None:
            need_pool(run, pool, args.why, task["worktree"], args.hard, task)
            changes.update(pool=pool, model=None, effort=None)
        others = alternatives(run, args, pool, task["worktree"], task)
        if args.title is not None:
            if not args.title.strip():
                raise Refused("Give the task a title with --title.")
            changes["title"] = args.title
        if args.after is not None:
            deps, rests = prerequisites(run, args.after, num)
            changes["deps"] = json.dumps(deps)
        if outside_agent(run):
            was = {}
            if edit_test and test != testrun.wanted(run, num):
                was["test"] = (testrun.wanted(run, num) or {}).get("command")
            if args.after is not None and sorted(had) != sorted([*(f"T{dep}" for dep in deps), *rests]):
                was["after"] = had
            if brief is not None:
                was["brief"] = True
            outside.remember_edit(run, num, was)
        else:  # What the lead or the user has set since is theirs.
            outside.forget_edit(run, num, [name for name, given in (
                ("test", edit_test), ("after", args.after is not None), ("brief", brief is not None)) if given])
        if repair:
            changes.update(status="queued", summary=None)
        if task["work_by"] == "default" and (args.after is not None or args.pool is not None):
            changes["work_kind"] = policy.work_kind(run.config["pools"][pool], task["kind"], bool(deps or rests))
        if args.claim is not None:
            names = claims.names_at(split_list(args.claim), task["cwd"], task["cwd"])
            run.db.execute("DELETE FROM claims WHERE task=?", (num,))
            claims.wish(run, num, list(names), paths=names)
        if args.tools is not None:
            run.set(f"tools.{num}", tools)
        if args.first:
            run.set(f"first.{num}", time.time())
        if args.pool is not None or others is not None:
            run.set(f"routed.{num}", pool)
            run.set(f"alternates.{num}", others or [])
        if args.why:
            run.log("route", f"T{num} to {pool}: {args.why}")
        warning = limits.before_queue(run, pool, changes.get("model"), changes.get("work_kind", task["work_kind"]), num) if args.pool else None
        if args.after is not None:
            run.set(f"rests.{num}", rests)
        replace_brief(run, task, brief=brief, after=(deps, rests) if args.after is not None else None,
                      test=testrun.in_brief(test) if edit_test else None)
        if edit_test:
            section = testrun.in_brief(test)
            testrun.replace(run, task, test)
            if task["status"] == "running":
                message = ("Your test command has changed. See the updated brief." + section if test else
                           "Your test command was removed from the brief.")
                run.send(f"T{num}", "orch", message)
        if queued_edit:
            run.set_task(num, **changes)
        if repair:
            run.set(f"cancelled_wait.{num}", None)
        said = ("has the new brief and test settings" if args.brief is not None and edit_test else
                "has the new brief" if args.brief is not None else "was updated" if queued_edit else
                "has a new test command" if test else "has no test command")
        run.log("task", f"T{num} {said}")
    if args.after is not None:
        decisions.write(run)
    if warning:
        print(warning)
    print(f"T{num} {said}.")


def replace_brief(run: Run, task: dict, *, brief: str | None = None, after: tuple | None = None,
                  test: str | None = None) -> None:
    """Replace the selected parts, retaining the existing deliverable path and test settings."""
    num = task["num"]
    tail = run.get(f"tail.{num}") or ""
    if brief is None:
        brief = run.brief_source(num).removesuffix(tail)
    if after is not None and tail:
        where = "\n\n## Where things go\n"
        tail = builds_on(run, *after) + where + tail.partition(where)[2]
    if test is not None:
        tail = tail.removesuffix(testrun.in_brief(testrun.wanted(run, num))) + test
    run.set(f"tail.{num}", tail)
    run.set(f"brief_pending.{num}", brief.rstrip() + tail)
    run.after(lambda: briefing.file_edit(run, num) if run.config.get("brief_parts") == "on" else run.file_brief(num))


def seconds(text: str) -> float:
    match = re.fullmatch(r"(\d+)([mh])", text)
    if not match:
        raise Refused(f"'{text}' is not a time. Use minutes or hours, like 20m or 2h.")
    return int(match[1]) * (60 if match[2] == "m" else 3600)


def wake_rule(run: Run, task: dict, until: str | None) -> dict:
    """When a parked task comes back by itself. There is always an answer, so nothing parked is forgotten."""
    if until == "room":
        return {"wake": None, "wake_on": None, "wake_room": time.time()}
    if until and re.fullmatch(r"[Tt]\d+", until):
        needed = task_arg(run, until)
        if needed["status"] == "cancelled":
            check_dependency(run, needed)
        other = needed["num"]
        if claims.circle(run, task["num"], {other}):
            raise Refused(f"T{other} waits for T{task['num']}, so neither would go on.")
        return {"wake": None, "wake_on": other, "wake_room": None}
    if until:
        return {"wake": time.time() + seconds(until), "wake_on": None, "wake_room": None}
    # Nobody said: just before the provider's cache of its session runs out.
    life = supervisor.cache_life(run, run.config["pools"][task["pool"]]["agent"])
    return {"wake": time.time() + (max(300, life - 300) if task["status"] == "running" else 7200), "wake_on": None, "wake_room": None}


def wake_words(run: Run, rule: dict) -> str:
    if rule["wake_room"]:
        return "It comes back when the machine has room."
    if rule["wake_on"]:
        return f"It comes back once T{rule['wake_on']} is accepted."
    return f"It comes back at {supervisor.clock(rule['wake'])[-5:]}."


def cmd_park(args) -> None:
    run = pick(args.run)
    need_orch(run)
    why = " ".join(args.why).strip() or "it is not needed yet"
    num = task_arg(run, args.task)["num"]
    old = digest(run.task_dir(num) / "handoff.md")
    with run.tx(durable=True):
        task = task_arg(run, args.task)
        rule = wake_rule(run, task, args.until)
        if task["status"] == "queued":
            run.set_task(task["num"], status="parked", summary=why, **rule)
        elif task["status"] == "running":
            supervisor.park(run, task, why, rule)
        else:
            raise Refused(f"T{task['num']} is {task['status']}; only queued or running work can be parked.")
    if task["status"] == "running":
        supervisor.set_aside(run, task["num"], old)
    print((f"T{task['num']} parks as soon as its handoff is written, and its pane closes. "
           if task["status"] == "running" else f"T{task['num']} is parked. ") + wake_words(run, rule))


def cmd_wake(args) -> None:
    run = pick(args.run)
    need_orch(run)
    with run.tx(durable=True):
        task = task_arg(run, args.task)
        if task["status"] != "parked":
            raise Refused(f"T{task['num']} is {task['status']}, not parked.")
        supervisor.wake(run, task, " ".join(args.note).strip())
    print(f"T{task['num']} is queued again.")


def type_into(run: Run, pane: str, text: str) -> None:
    """Have the supervisor type a line: a sandboxed caller may not reach tmux."""
    with run.tx(durable=True):
        run.set("typing", [*run.get("typing", []), [pane, " ".join(text.split())]])


def worker_pane(run: Run, text: str) -> dict:
    name = task_arg(run, text)["pane"] if re.fullmatch(r"[Tt]\d+", text) else text
    pane = next((live for live in run.panes("worker") if live["name"] == name), None)
    if not pane:
        raise Refused(f"{text} has no open pane. See: orch board")
    return pane


def queue_keys(run: Run, pane: dict, keys: list[str] | None, expect: str = "") -> None:
    with run.tx():
        run.set("keys", [*run.get("keys", []), [pane["name"], keys, expect]])
    ensure_supervisor(run)


def cmd_trust(args) -> None:
    """The orch judges; the engine checks the folder and presses the keys."""
    run = pick(args.run)
    need_orch(run)
    pane = worker_pane(run, args.pane)
    queue_keys(run, pane, None, "" if caller(run) else "user")  # The user's own yes is not the lead's.
    print(f"Answering {pane['name']}'s trust question within seconds. You are told if it cannot be done.")


def cmd_keys(args) -> None:
    run = pick(args.run)
    need_orch(run)
    pane = worker_pane(run, args.pane)
    bad = [key for key in args.keys if not panes.KEY.fullmatch(key)]
    if bad:
        raise Refused(f"Not a key: {', '.join(bad)}. Use names such as Up, Down, Enter, Escape, Tab, C-c, or one character. "
                      "To type words, use: orch say ... --now")
    if len(args.expect.strip()) < 4:
        raise Refused("--expect needs a few words copied from the screen, so nothing is pressed if it has changed.")
    queue_keys(run, pane, args.keys, args.expect.strip())
    print(f"Sending {' '.join(args.keys)} to {pane['name']} within seconds. Check with: orch look {args.pane}")


def own_task(run: Run) -> dict:
    pane = caller(run)
    task = run.task(pane["task"]) if pane and pane["task"] else None
    if not task or task["pane"] != pane["name"] or task["status"] != "running":
        raise Refused("You have no running task.")
    return task


def cmd_progress(args) -> None:
    """A worker's note. It costs nobody a turn: the orch reads it at its next check-in."""
    run = pick(args.run)
    task, text = own_task(run), " ".join(args.text).strip()
    found = "\n\n".join(part.strip() for part in args.found if part.strip())
    if not text and not found:
        raise Refused("Say where the task stands.")
    now = time.time()
    due = now + min(seconds(args.next) if args.next else run.config["contract_minutes"]["worker"] * 60, 4 * 3600)
    if found:  # Whole, and apart: it is not where the task stands.
        append(run.task_dir(task["num"]) / "findings.md", f"## {time.strftime('%Y-%m-%d %H:%M')}\n\n{found}\n\n")
    if not text:
        if args.next:
            with run.tx(durable=True):
                run.set_task(task["num"], due=due, overdue=0)
        print(f"Kept in {run.task_dir(task['num']) / 'findings.md'}.")
        return
    append(run.task_dir(task["num"]) / "progress.md", f"- {time.strftime('%Y-%m-%d %H:%M')} {text}\n")
    with run.tx(durable=True):
        run.set_task(task["num"], progress=text[:300], progressed=now, due=due, overdue=0,
                     waiting=held.waiting_on(run, task["num"]))  # A held command goes on, and still wakes.
    print(f"Noted. Next word due by {time.strftime('%H:%M', time.localtime(due))}.")


def cmd_wait(args) -> None:
    run = pick(args.run)
    task, text = own_task(run), " ".join(args.what).strip()
    span = seconds(args.time)
    if not text or span > supervisor.LONGEST_WAIT:
        raise Refused(f"Say what you wait for. For more than {supervisor.LONGEST_WAIT // 60} minutes, park instead: "
                      "orch report parked --until 2h --file handoff.md")
    if args.held is not None:
        return hold(run, task, args.held.strip(), text[:200], span)
    run.set_task(task["num"], waiting=text[:200], progress=f"waiting for {text}"[:300], progressed=time.time(),
                 due=time.time() + span, overdue=0)
    print("End your turn now. You are woken when the time is up.")


def need_room(run: Run, pane: str, command: str) -> None:
    """For a command the engine runs itself: the Bash hook only sees `orch`, and Codex has no hook."""
    program = room.heavy(command)
    if program and not room.has(run, pane):
        raise Refused(f"Not started, by rule: {program} can take enough memory to freeze this machine. Set memory aside first, with your "
                      f"own estimate in MB: orch room 700 \"{program}\" --time 20m. Then run this again, and give it back with: orch room --done")


def not_turn(run: Run, pane: str, command: str) -> str:
    """'' when this pane may start the command's suite or browser now, else why not."""
    suite = room.alone(command)
    return room.turn(run.config, str(run.dir / pane), suite) if suite else ""


def hold(run: Run, task: dict, command: str, text: str, span: float) -> None:
    """`orch wait --run`: the engine watches the command, so the worker need not sit through it."""
    pane = run.pane(task["pane"])
    if not command or span <= 0:
        raise Refused('Give the command and its time limit: orch wait "the tests" --time 10m --run "python -m unittest"')
    need_room(run, pane["name"], command)
    if why := not_turn(run, pane["name"], command):
        raise Refused(f'Not started yet, by rule: {why} Do something else, then run this again, or: orch wait "my turn" --time 5m')
    try:
        base, handle = held.start(run, task, pane["name"], command, text, span, run.config["contract_minutes"]["worker"] * 60)
    except held.Busy as exc:
        raise Refused(f"You already hold a command that still runs, and only one can be held: {exc}") from exc
    woken = (f"You are woken with its exit status and last lines when it ends, or after {span / 60:.0f}m. "
             f"All output: {runner.file(base, 'log')}")
    if pane["agent"] != "codex":
        held.detach(base, handle)
        print(f"The command is running. End your turn now. {woken}")
        return
    # A Codex sandbox ends what detaches from a tool call, but keeps a command left in the foreground.
    print(f"The command is running here. Leave this running, do not poll it, end your turn. {woken}", flush=True)
    try:
        runner.serve(base)
    finally:
        os.close(handle)
    print("The command is over; its result comes to you as a message.")


def scope_stop(run: Run, task: dict, asked: list[int]) -> int:
    if asked:
        return 128 + asked[0]
    now, pane = run.task(task["num"]), run.pane(task["pane"])
    if run.get("status") != "active" or not now or now["status"] != "running" or now["pane"] != task["pane"] or not pane or pane["status"] not in LIVE:
        return 128 + signal.SIGTERM
    return 0


def cmd_room(args) -> int | None:
    run = pick(args.run)
    task = own_task(run)
    pane = run.pane(task["pane"])
    if args.done:
        if args.run_command is not None:
            raise Refused("Use --done by itself to give memory back.")
        if not room.give_back(run, pane["name"]):
            raise Refused("A running command is using that memory. Stop the command to give it back.")
        print("Given back.")
        return
    what, span = " ".join(args.what).strip(), seconds(args.time)
    if not args.mb or args.mb < 1 or not what or not 0 < span <= room.LONGEST:
        raise Refused('Say how many MB, for what, and for how long (2h at most): orch room 700 "headless browser" --time 20m')
    command = args.run_command
    if command is not None and (why := not_turn(run, pane["name"], command)):
        return turn_refused(why)
    context = runner.scope(run.task_dir(task["num"])) if command is not None else contextlib.nullcontext((None, []))
    with context as (base, asked):
        try:
            why = room.ask(run, pane, args.mb, what, span, scope=base.name if base else None)
            if why:
                message = (f"Not now. {why}\nDo something else first and ask again, do it smaller, or: orch wait \"room for {what}\" --time 5m. "
                           "If nothing else is left: orch report parked --until 30m --file handoff.md")
                if base:
                    print(message, file=sys.stderr)
                    return NOT_YET
                raise Refused(message)
            if not base:
                print(f"{args.mb} MB is set aside for {args.time}. Start one heavy thing at a time, stop it when done, then: orch room --done")
                return None
            print(f"{args.mb} MB is set aside while the command runs.", flush=True)
            return runner.foreground(command, base, lambda: scope_stop(run, task, asked))
        finally:
            if base:
                room.give_back(run, pane["name"], scope=base.name)


def turn_refused(why: str) -> int:
    print(f'Not now. {why}\nDo something else first and ask again, or: orch wait "my turn" --time 5m', file=sys.stderr)
    return NOT_YET


def cmd_load(args) -> None:
    folders = [pick(args.run, reading=True).dir] if args.run else [folder for folder in home().glob("*") if folder.is_dir() and not folder.is_symlink()]
    print(load.report(folders, args.hours))


def cmd_claim(args) -> int:
    run = pick(args.run)
    task = own_task(run)
    names = claims.names_at(args.names, Path.cwd(), task["cwd"])
    command = args.run_command
    if args.wait is not None and command is None:
        raise Refused("--wait is for a claim with --run.")
    deadline = time.monotonic() + (seconds(args.wait) if args.wait is not None else 0)
    if command is not None:  # Before claiming, so a refusal takes nothing.
        need_room(run, task["pane"], command)
        if why := not_turn(run, task["pane"], command):
            return turn_refused(why)
    context = runner.scope(run.task_dir(task["num"])) if command is not None else contextlib.nullcontext((None, []))
    with context as (base, asked):
        token = base.name if base else None
        try:
            while True:
                with run.tx():
                    if base and (code := scope_stop(run, task, asked)):
                        return code
                    own_task(run)
                    blocking = claims.ask(run, task["num"], list(names), args.why or "", paths=names, scope=token)
                    left = deadline - time.monotonic()
                    if blocking and left <= 0 and token:
                        claims.finish_scope(run, task["num"], token, keep_wish=True)
                if not blocking or left <= 0:
                    break
                time.sleep(min(runner.LOOK, left))
            if not blocking:
                print(f"T{task['num']} holds {', '.join(names)}.{claims.behind_project(run, task)}", flush=True)
                if not base:
                    return 0
                need_room(run, task["pane"], command)  # Again: the wait for the claim may have been long.
                if why := not_turn(run, task["pane"], command):
                    return turn_refused(why)
                return runner.foreground(command, base, lambda: scope_stop(run, task, asked))
            return claim_refused(blocking)
        except ValueError as exc:
            raise Refused(str(exc)) from exc
        finally:
            if token:
                for message in claims.finish_scope(run, task["num"], token):
                    print(message, file=sys.stderr)


def claim_refused(blocking: list[dict]) -> int:
    print("Not yet. " + " ".join((f"{row['name']} must go to T{row['task']} ({row['title']}, {row['status']}) first"
                                  if row.get("first") else
                                  f"{row['name']} is held by T{row['task']} ({row['title']}, {row['status']})")
                                 + (f": {row['why']}." if row["why"] else ".") for row in blocking)
          + "\nYou are next in line and hold none of what you just asked for. Do other parts of your task now; a message tells you when it is yours. "
            "If there is nothing else to do, write a handoff and let your pane go:\n"
            "orch report parked -m \"waiting for the claim\" --until claim --file handoff.md")
    return NOT_YET


def cmd_release(args) -> None:
    run = pick(args.run)
    if args.of:
        need_orch(run)
    task = task_arg(run, args.of) if args.of else own_task(run)
    try:
        gone = claims.release(run, task, [claims.tidy_name(name, task["cwd"] if args.of else Path.cwd(), task["cwd"]) for name in args.names],
                              args.message or "", forced=bool(args.of))
    except ValueError as exc:
        raise Refused(str(exc)) from exc
    if args.of and task["status"] == "running":
        run.send(f"T{task['num']}", "orch", f"You no longer hold {', '.join(gone)}. {args.message or 'Someone else may work there now.'}")
    print(f"T{task['num']} no longer holds {', '.join(gone) or 'anything'}.")


def cmd_claims(args) -> None:
    print("\n".join(claims.table(pick(args.run, reading=True))) or "Nothing is claimed.")


def cmd_capacity(args) -> None:
    print(supervisor.capacity_text(pick(args.run, reading=True)))


def cmd_board(args) -> None:
    run = pick(args.run, reading=True)
    with run.tx():
        text = supervisor.board(run)
        news.remember_board(run, caller(run))
    print(text)


def cmd_show(args) -> None:
    run = pick(args.run, reading=True)
    task = task_arg(run, args.task)
    folder = run.task_dir(task["num"])
    print(f"T{task['num']}  {task['status']}  {task['pool']}  {task['title']}\nfolder: {task['cwd']}\n")
    for name in ("brief.md", "feedback.md", "report.md"):
        if (folder / name).is_file():
            text = run.brief(task["num"]) if name == "brief.md" else (folder / name).read_text(encoding="utf-8")
            print(f"--- {name}\n{text.rstrip()}\n")


def settle_task(run: Run, task: dict, status: str, allowed: tuple[str, ...], seen: dict | None = None) -> dict:
    with run.tx(durable=True):
        task = run.task(task["num"])
        if task["status"] not in allowed:
            raise Refused(f"T{task['num']} is {task['status']}; this needs {' or '.join(allowed)}.")
        if status == "accepted" and task["debate"] and run.row(
                "SELECT id FROM debates WHERE id=? AND outcome IS NULL", task["debate"]):
            raise Refused(f"The engine accepts T{task['num']} as part of the open debate D{task['debate']}.")
        if status == "accepted" and refusal.stopped(run, task["num"]):
            raise Refused(f"T{task['num']} was declined or refused, so there is nothing to accept. Move or cancel it. "
                          f"{refusal.ways_on(task['num'])}")
        if status == "accepted" and run.get(f"cancelled_wait.{task['num']}"):
            raise Refused(task["summary"])
        if seen is not None and run.get(f"reviewed.{task['num']}") != seen:
            raise Refused(f"T{task['num']}'s review changed during approval. Run `orch accept T{task['num']}` again.")
        if status == "accepted" and task["status"] in ("blocked", "failed"):
            comparison = run.get("comparison")
            if comparison and task["num"] in comparison["answers"]:
                comparison.setdefault("missing", {})[str(task["num"])] = task["status"]
                run.set("comparison", comparison)
        run.set_task(task["num"], status=status)
        testrun.drop(run, task["num"])
        # The report was handled, so unread news of it would only confuse a later orch.
        run.db.execute("UPDATE messages SET delivered=? WHERE dest='orch' AND delivered IS NULL AND sender IN (?,?) AND body LIKE ?",
                       (time.time(), task["pane"], outside.SENDER, f"T{task['num']} %"))
        run.log("task", f"T{task['num']} {status}")
    return task


def cmd_accept(args) -> None:
    run = pick(args.run)
    need_orch(run)
    task = task_arg(run, args.task)
    if args.done_outside:
        return hand_in(run, task, args)
    if args.commit:
        raise Refused("--commit goes with --done-outside.")
    try:
        outside.may_take(run, task["num"], caller(run), agent_shell())
    except outside.Refused as exc:
        raise Refused(str(exc)) from exc
    owed, approved = ("review", "blocked", "failed"), None
    if task["status"] not in owed:
        raise Refused(f"T{task['num']} is {task['status']}; this needs {' or '.join(owed)}.")
    if task["worktree"]:
        try:
            approved = files.approve(run, task)
        except RuntimeError as exc:
            raise Refused(str(exc)) from exc
    seen = testrun.before_accept(run, task)  # Outside the transaction: Git may take long, and others must write.
    with run.tx(durable=True):
        tested = testrun.on_accept(run, task, seen)  # Before: afterwards nothing says a test was still to come.
        task = settle_task(run, task, "accepted", (task["status"],), approved[1] if approved else None)
    print(f"T{task['num']} accepted")
    if tested:
        print(tested)
    if task["worktree"] and approved is None:
        with run.tx(durable=True):
            run.set_task(task["num"], worktree=0)  # It never got a worktree, so there is nothing to merge.
    elif task["worktree"]:
        print(f"{approved[0]}\nIts work is in {task['cwd']}. "
              f"Bring it into the normal checkout with: orch merge T{task['num']}")


def agent_shell() -> bool:
    return any(os.environ.get(mark) for mark in AGENT_MARKS)


def hand_in(run: Run, task: dict, args) -> None:
    """Work done outside goes to review as a worker's report would."""
    who = "the lead" if caller(run) else "the user's contact" if agent_shell() else "the user"
    try:
        print(outside.hand_in(run, task, read_text(args.done_outside), args.commit, who))
    except outside.Refused as exc:
        raise Refused(str(exc)) from exc
    if run.get("status") == "active":  # It runs the tests and opens the check.
        ensure_supervisor(run)


def cmd_merge(args) -> None:
    run = pick(args.run)
    need_orch(run)
    task = task_arg(run, args.task)
    if task["status"] != "accepted":
        raise Refused(f"T{task['num']} is {task['status']}. Accept it first.")
    if caller(run):
        # The orch may be sandboxed away from git's data, so the supervisor does it.
        run.set(f"merge.{task['num']}", "asked")
        end = time.time() + MERGE_WAIT
        while run.get(f"merge.{task['num']}") == "asked" and time.time() < end:
            time.sleep(0.3)
        said = run.get(f"merge.{task['num']}")
        if said == "asked":
            print("Still merging. You will hear if it fails.")
            return
    else:
        said = files.try_merge(run, task)
    if run.task(task["num"])["worktree"]:
        raise Refused(said)
    print(f"{said}\n{files.listing(run, task['num'])}")


def cmd_files(args) -> None:
    run = pick(args.run, reading=True)
    print(files.listing(run, task_arg(run, args.task)["num"] if args.task else None))


def cmd_revise(args) -> None:
    source = args.file or ("-" if args.feedback == ["-"] else None)  # A lone dash is standard input, as for a brief.
    text = read_text(source) if source else " ".join(args.feedback)
    if not text or not text.strip():
        raise Refused("Say what to change.")
    tools = tools_asked(args.tools)
    run = pick(args.run)
    need_orch(run)
    with run.tx(durable=True):
        task = task_arg(run, args.task)
        if refusal.stopped(run, task["num"]):
            raise Refused(f"T{task['num']} stopped after a decline or refusal. {refusal.ways_on(task['num'])}")
        if task["status"] == "blocked" and run.get(f"cancelled_wait.{task['num']}"):
            raise Refused(task["summary"])
        if task["status"] not in ("review", "blocked", "failed", "accepted"):
            raise Refused(f"T{task['num']} is {task['status']}. To reach a running worker: orch say T{task['num']} \"...\"")
        arguing = run.row("SELECT id FROM debates WHERE task=? AND outcome IS NULL", task["num"])
        if arguing:
            raise Refused(f"T{task['num']} is under review in D{arguing['id']}. Wait for the verdict.")
        kept = run.get(f"kept.{task['num']}")
        if kept:  # Its brief and last report speak of a worktree that must not be worked in any more.
            text += (f"\n\nThis work is merged. Change it in {task['cwd']}, never in the kept copy at "
                     f"{files.shown(kept['path'])}.")
        elif run.get(f"handed_tree.{task['num']}"):  # As above: the brief's worktree is not where this work is.
            text += (f"\n\nThis work was handed in from outside the run. Change it in {task['cwd']}: what the brief says "
                     "about your own worktree no longer holds.")
        more_tools(run, task["num"], tools)
        write_atomic(run.task_dir(task["num"]) / "feedback.md", text)
        run.set_task(task["num"], status="queued", feedback=text[:500], crashes=0, revisions=task["revisions"] + 1)
        run.clear_brief_parts(task["num"])
        testrun.forget(run, task["num"])
        run.set(f"outside.{task['num']}", None)  # A worker does it from here.
        if not outside_agent(run):  # Or it could send the work back to be rid of the note.
            run.set(f"edited.{task['num']}", None)
        circles = held_by_dependents(run, task["num"])
    print(f"T{task['num']} sent back (revision {task['revisions'] + 1})")
    for line in circles:
        print(line)
    if task["revisions"] >= 2:
        print("Third time around: consider a stronger pool, a smaller task, or a clearer brief.")


def cmd_move(args) -> None:
    """Give queued, declined or refused work to another pool: the same task and brief, started fresh."""
    tools = tools_asked(args.tools)
    run = pick(args.run)
    with run.tx(durable=True):
        need_orch(run)
        task = task_arg(run, args.task)
        num = task["num"]
        stopped = task["status"] == "blocked" and refusal.stopped(run, num)
        if task["status"] != "queued" and not stopped:
            next_step = {"running": f'orch say T{num} "..."', "parked": f"orch wake T{num}",
                         "review": f"orch accept T{num}", "blocked": f'orch revise T{num} "..."',
                         "failed": f'orch revise T{num} "..."'}.get(task["status"], "leave it closed")
            raise Refused(f"T{num} is {task['status']}. Only queued tasks can move. Next step: {next_step}.")
        if stopped and task["debate"]:
            raise Refused(f"T{num} was part of D{task['debate']}, which is over without it. Ask again with orch check or orch "
                          f"debate and another pool, or: orch cancel T{num}.")
        need_pool(run, args.pool, args.why, task["worktree"], args.hard, task)
        same = args.pool == task["pool"]
        if same and args.alternates is None and tools is None:
            raise Refused(f"T{num} is already in {args.pool}. Choose another pool.")
        others = alternatives(run, args, args.pool, task["worktree"], task)
        if task["debate"] and run.config["pools"][args.pool]["agent"] != run.config["pools"][task["pool"]]["agent"]:
            raise Refused(f"T{num} is part of D{task['debate']}, so it moves only to a pool of the same provider. "
                          f"Otherwise: orch cancel T{num}, or open a new debate.")
        if stopped:
            refusal.move_on(run, num, args.pool)
            run.set_task(num, status="queued", summary=None, crashes=0)
            testrun.forget(run, num)
        if said := limits.before_queue(run, args.pool, None, task["work_kind"] or "build", num):  # After the move on.
            print(said)
        if same:
            run.set_task(num)
        else:
            run.set_task(num, pool=args.pool, model=None, effort=None, session=None, session_tokens=0, pane=None)
        run.clear_brief_parts(num)
        run.set(f"routed.{num}", args.pool)
        run.set(f"alternates.{num}", others or [])
        more_tools(run, num, tools)
        why = f": {args.why}" if args.why else ""
        run.log("route", f"T{num} moved from {task['pool']} to {args.pool}{why}")
        circles = held_by_dependents(run, num)
    print(f"T{num} queued in {args.pool}")
    for line in circles:
        print(line)


def held_by_dependents(run: Run, num: int) -> list[str]:
    """What a task sent back cannot get: held by one that in turn cannot start before it is accepted."""
    names: dict[int, list[str]] = {}
    for row in claims.in_the_way(run, num):
        other = run.task(row["task"])
        needs = num in json.loads(other["deps"]) or other["wake_on"] == num
        stopped = other["status"] in ("queued", "parked", "blocked", "failed") or other["status"] == "running" and other["parking"]
        if needs and stopped:  # One at work or reported can finish, and lets go when accepted.
            names.setdefault(row["task"], []).append(row["name"])
    return [f"T{other} holds {', '.join(held)} and goes on only once T{num} is accepted, and T{num} cannot start while it "
            f"does, so both would wait for ever. End it with: orch release {shlex.join(held)} --of T{other}"
            for other, held in names.items()]


def cmd_cancel(args) -> None:
    run = pick(args.run)
    with run.tx(durable=True):
        need_orch(run)
        task = task_arg(run, args.task)
        num = task["num"]
        waiting = run.dependents(num)
        parked = [other for other in run.tasks("parked", "running") if other["wake_on"] == num or
                  other["status"] == "parked" and run.get(f"cancelled_wake.{other['num']}") == num]
        if args.replacement is None and waiting:
            raise Refused(run.cancelled_wait(num, waiting, run.get(f"replacement.{num}")))
        if args.replacement is not None:
            if (replacement := task_arg(run, args.replacement)["num"]) == num:
                raise Refused(f"Choose a replacement other than T{num}.")
            check_dependency(run, run.task(replacement))
            if any(claims.circle(run, other["num"], {replacement}) for other in waiting + parked):
                raise Refused(f"Using T{replacement} as the replacement would make a circle.")
            run.set(f"replacement.{num}", replacement)
            for other in waiting:
                move_dependency(run, other, num, replacement)
            for other in parked:
                run.set_task(other["num"], wake_on=replacement)
                run.set(f"cancelled_wake.{other['num']}", None)
        if task["status"] != "cancelled" or args.replacement is None:
            settle_task(run, task, "cancelled", ("queued", "running", "parked", "review", "blocked", "failed", "accepted"))
    print(f"T{num} cancelled")
    if args.replacement is not None and waiting + parked:
        names = ", ".join(f"T{other['num']}" for other in waiting + parked)
        print(f"{names} now wait for T{replacement}.")
    elif parked:
        print(run.cancelled_wait(num, parked, run.get(f"replacement.{num}")))


def move_dependency(run: Run, task: dict, old: int, replacement: int) -> None:
    num = task["num"]
    deps = list(dict.fromkeys(replacement if dep == old else dep for dep in json.loads(task["deps"])))
    replace_brief(run, task, after=(deps, run.get(f"rests.{num}", [])))
    values = {"deps": json.dumps(deps)}
    blocked = run.get(f"cancelled_wait.{num}")
    remaining = [dep for dep in deps if run.task(dep)["status"] == "cancelled"] if blocked else []
    if blocked:
        if remaining:
            next_dep = remaining[0]
            values["summary"] = run.cancelled_wait(next_dep, [task], run.get(f"replacement.{next_dep}"))
        else:
            values.update(status="queued", summary=None)
    run.set_task(num, **values)
    if blocked and not remaining:
        run.set(f"cancelled_wait.{num}", None)


START_ONE = ('Start one instead, for example:\n'
             '  cortex orch start "Debate plan.md and tell me what survives"\n'
             '  cortex orch start --compare "a question for both vendors"')


def need_active(run: Run) -> None:
    if run.get("status") != "active":
        raise Refused(f"{run.name} is {run.get('status')}, so nobody would do this. {START_ONE}")


def finished_task(run: Run, text: str) -> dict:
    task = task_arg(run, text)
    if task["status"] not in ("review", "accepted"):
        raise Refused(f"T{task['num']} is {task['status']}; only finished work can be reviewed.")
    if run.row("SELECT id FROM debates WHERE task=? AND outcome IS NULL", task["num"]):
        raise Refused(f"T{task['num']} is already under review.")
    return task


def review_subject(run: Run, text: str, focus: str | None) -> tuple[dict | None, str]:
    """What to review: a finished task, or a document."""
    if re.fullmatch(r"[Tt]\d+", text):
        task = finished_task(run, text)
        return task, focus or task["title"]
    path = Path(text).expanduser().resolve()
    read_text(str(path))
    return None, f"The document {path}" + (f"\n\nFocus: {focus}" if focus else "")


def cmd_check(args) -> None:
    run = pick(args.run)
    need_orch(run)
    need_active(run)
    if args.pool and args.pool not in run.config["pools"]:
        raise Refused(f"No pool '{args.pool}'. Choose from: {', '.join(run.config['pools'])}")
    task, subject = review_subject(run, args.subject, args.focus)
    ident = debate.open_debate(run, task, subject, 0, args.pool)
    print(f"D{ident} started: one fresh reviewer. The findings will come to you.")


def cmd_debate(args) -> None:
    run = pick(args.run)
    need_orch(run)
    need_active(run)
    if not 1 <= args.rounds <= 3:
        raise Refused("Use 1 to 3 rounds.")
    if len(args.subject) > 2 or len({item.upper() for item in args.subject}) != len(args.subject):
        raise Refused("Debate one piece of work, or two different answers to the same question.")
    if len(args.subject) == 1:
        task, subject = review_subject(run, args.subject[0], args.focus)
        opened = [debate.open_debate(run, task, subject, args.rounds)]
    else:
        opened = debate.open_pair(run, [finished_task(run, text) for text in args.subject], args.focus, args.rounds)
    print(f"{' and '.join(f'D{ident}' for ident in opened)} started. Verdicts will come to you.")


def cmd_rotate(args) -> None:
    run = pick(args.run)
    need_orch(run)
    text = read_text(args.handoff) or ""
    if len(text.split()) < 40:
        raise Refused("That handoff is too thin. Cover the state, decisions and why, open risks, and next actions.")
    with run.tx(durable=True):
        if run.get("rotation"):
            raise Refused("A rotation is already under way.")
        path = run.dir / "handoffs" / f"for-g{run.get('generation', 0) + 1}.md"
        write_atomic(path, text)
        run.set("handoff", str(path))
        run.set("handoff_at", time.time())
        run.set("rotation", {"handoff": str(path), "at": time.time()})
    print("A new orch is starting. You still lead until it takes over, and stay open until it has proved itself. "
          "End your turn now and do nothing more.")


def cmd_ack(args) -> None:
    """Take over. The successor first shows that it knows the state, then the lead changes in one step."""
    run = pick(args.run)
    pane, following = caller(run), " ".join(args.next or []).strip()
    said = {int(num) for num in re.findall(r"\d+", " ".join(args.open or []))}
    refusal = ""
    with run.tx(durable=True):
        rotation = run.get("rotation") or {}
        if not pane or rotation.get("to") != pane["name"]:
            if pane and pane["name"] == run.get("orch"):
                raise Refused("You already lead this run. There is no ack step.")
            raise Refused("There is no rotation waiting for you.")
        if pool := handover.past_stop(run, pane):
            raise Refused(f"The user's stop line on {pool} is reached, so you do not take over. End your turn.")
        actual = handover.open_tasks(run)
        if len(following.split()) < 5:
            refusal = "Say what you will do first and why, in a sentence: --next \"...\""
        elif said != actual and not rotation.get("corrected"):
            # Told once. The board can move while it reads, so a second difference must not lock everyone out.
            run.set("rotation", {**rotation, "corrected": True})
            missed, extra = (", ".join(f"T{num}" for num in sorted(nums)) for nums in (actual - said, said - actual))
            refusal = ("That is not what is open." + (f" You left out {missed}." if missed else "")
                       + (f" Not open: {extra}." if extra else "") + " Look at `orch board` and the tasks you missed, then run "
                       "`orch ack` again.")
        if not refusal:
            old = run.pane(run.get("orch"))
            handover.take_lead(run, pane["name"], "handover")
            run.set("rotation", None)
            waiting = old and old["status"] in LIVE
            window = run.get(f"window.{old['name']}") or run.config["compact_window"] if old else 0
            fit = bool(waiting and old["tokens"] < window * run.config["rotate_hard"]
                       and handover.has_room(run, old, time.time()))
            run.set("proving", {"old": old["name"], "at": time.time(), "fit": fit} if waiting else None)
            if waiting:
                run.set_pane(old["name"], status="retiring", seen=time.time())
            run.set("start", {"pane": pane["name"], "text":
                              f"Open: {', '.join(f'T{num}' for num in sorted(said)) or 'none'}\n\nFirst: {following}\n"})
    if refusal:
        raise Refused(refusal)
    supervisor.write_start(run)
    print("You are now the orch, and the only one: the old orch can no longer change anything. Set your pace with "
          "`orch pace 30m` and do your first piece of work. Then run `orch retire` to close the old one.\n\n" + brief(run))


def cmd_retire(args) -> None:
    """The new lead closes the old one. It happens when this turn ends well, so a failure here can still be undone."""
    run = pick(args.run)
    need_orch(run)
    with run.tx():
        proving = run.get("proving")
        if not proving:
            print("There is no old orch to close.")
            return
        run.set("proving", {**proving, "asked": time.time()})
    print(f"{proving['old']} closes when your turn ends.")


def cmd_pace(args) -> None:
    run = pick(args.run)
    need_orch(run)
    if args.use_up:
        if args.every or args.until not in (None, "reset"):
            raise Refused("Say it as: orch pace --use-up claude --until reset (or --off).")
        if not args.off and not args.until:
            raise Refused("Say how long: --until reset. It never carries into the next week.")
        who, said = speaker(args.contact), (args.said or "").strip()
        with run.tx(durable=True):
            try:
                print(limits.use_up(run, args.use_up, who, said, args.answer, args.off))
            except ValueError as exc:
                raise Refused(str(exc)) from exc
            if who != "lead" and not args.off:
                handover.call(run)
        if who != "lead" and not args.off:
            print(handover.read_at(run, time.time()), end="")
        return
    if not args.every:
        raise Refused("Say how often: orch pace 30m. Or use up a week: orch pace --use-up claude --until reset.")
    chosen = seconds(args.every)
    if not 300 <= chosen <= 7200:
        raise Refused("Choose between 5m and 2h.")
    run.set("pace", chosen)
    print(f"You are checked in with every {args.every} while work is open. Reports and trouble still reach you at once.")


# -- keeping the supervisor itself alive ------------------------------------
def rebuild(run: Run) -> str:
    """Bring back a run whose session is gone, once an hour at most. Patrols from cron and the watcher may come together."""
    with open(run.dir / "rebuild.lock", "a+") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return ""
        if run.get("status") != "active" or not panes.session_gone(run):
            return ""  # Somebody else has just done it.
        now = time.time()
        if [at for at in run.get("rebuilt", []) if now - at < 3600]:
            # Really stopped, or it would come back after an hour and could freeze the machine again.
            run.set("status", "stopped")
            run.need("engine", "The run was cut off twice within an hour, so it stays stopped in case it is the cause. Tell the "
                               "agent you talk to to check the machine's load and resume the run. Last resort: `cortex orch load`, "
                               "then: cortex orch resume")
            return "session is gone again; the run was stopped and the user asked"
        run.set("rebuilt", [now])
        run.log("engine", "the tmux session was gone; resuming")
        with contextlib.redirect_stdout(io.StringIO()):
            resume(run, by_user=False)
        return "session rebuilt"


def cmd__patrol(args) -> None:
    """One run's check from outside: is anybody driving? It never touches panes; that is the supervisor's job."""
    run = pick(args.run)
    if run.get("status") != "active":
        return
    did = ""
    if panes.session_exists(run):
        did = ensure_supervisor(run)
    elif supervisor.heartbeat_age(run) > HUNG_SUPERVISOR and not shutil.which("tmux"):
        run.need("engine", f"The run was cut off and cannot go on: {panes.NO_TMUX}")
        did = "session is gone, and tmux is not installed; the user was asked"
    elif supervisor.heartbeat_age(run) > HUNG_SUPERVISOR and panes.session_gone(run):
        did = rebuild(run)
    if did.startswith(("keeps", "hangs", "session is")):
        supervisor.send_alerts(run)
    print(json.dumps({"run": run.name, "heartbeat": round(supervisor.heartbeat_age(run)), "lead": run.get("orch"),
                      "status": run.get("status"), "did": did}))


def patrol_home() -> Path:
    return home().parent / "patrol"


def tidy_worktrees() -> None:
    """Remove merged worktrees that have been kept long enough. A finished run has no supervisor to send its alerts."""
    with contextlib.suppress(Exception):  # Tidying must never stop a patrol.
        for run in files.tidy_all():
            supervisor.send_alerts(run)


def patrol_all() -> list[dict]:
    """Check every open run, each with its own copy of the engine."""
    env = {key: value for key, value in os.environ.items() if key not in ("CORTEX_ORCH_PANE", "CORTEX_ORCH_RUN")}
    broken: list = []
    runs = all_runs(broken)
    found = [{"run": name, "error": f"it cannot be read: {why}"[:300]} for name, why in broken]
    for run in runs:
        if run.get("status") != "active" or not (run.dir / "engine" / "handover.py").is_file():
            continue  # Older runs keep the engine they started with, which has no such command.
        try:
            result = subprocess.run([str(run.dir / "bin" / "orch"), "_patrol"], text=True, capture_output=True, timeout=50, env=env)
            if result.stdout.strip():
                found.append(json.loads(result.stdout))
            elif result.returncode:
                found.append({"run": run.name, "error": result.stderr[-300:] or f"its check ended with {result.returncode}"})
            # Else it ended or was stopped since we looked, and there is nothing to check.
        except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
            found.append({"run": run.name, "error": str(exc)[:300]})
    tidy_worktrees()
    folder, memory = patrol_home(), capacity.memory()
    write_atomic(folder / "README.md", "# Patrol\n\nChecks that every open Panoptes run still has a working supervisor, and brings it back "
                 "if not.\n\n- `now.json`: the latest check of the whole machine\n- `patrol.lock`: keeps this to one background patrol\n\n"
                 "Each run keeps its own patrol records in `orch/<run>/patrol/`.\n", flush=False)
    write_atomic(folder / "now.json", json.dumps({"at": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "runs": found,
                                                  "free_mb": memory[0] >> 20 if memory else None}, indent=2) + "\n", flush=False)
    return found


def cmd_patrol(_args) -> None:
    found = patrol_all()
    for line in found:
        print(f"{line['run']}: {line.get('error') or line['did'] or 'fine'}")
    if not found:
        print("No open runs to check.")


def cmd_boot(_args) -> None:
    """For the machine's own start-up script. The watcher brings back what was open, once an hour at most."""
    ended = t3.wake_ended(boot=True)
    runs = [run.name for run in all_runs([]) if run.get("status") == "active"]
    if ended:
        print(f"Started the T3 view of {', '.join(ended)} again.")
    if not runs:
        if not ended:
            print("No open runs.")
        return
    start_watch()
    print(f"Watching {', '.join(runs)}. A run that was cut off comes back within about two minutes.")


def start_watch() -> None:
    """One small background process per machine, for systems without cron. It ends when no run is open."""
    env = {key: value for key, value in os.environ.items() if key not in ("CORTEX_ORCH_PANE", "CORTEX_ORCH_RUN", "TMUX", "TMUX_PANE")}
    subprocess.Popen([sys.executable, str(Path(__file__).resolve()), "_watch"], env=env, cwd="/", start_new_session=True,
                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def cmd__watch(_args) -> None:
    patrol_home().mkdir(parents=True, exist_ok=True)
    tidy_worktrees()  # Every run start gets here, even when an older engine's watcher holds the lock.
    t3.wake_ended()
    with open(patrol_home() / "patrol.lock", "a+") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return
        while any(run.get("status") == "active" for run in all_runs([])):
            with contextlib.suppress(Exception):
                patrol_all()
            time.sleep(patrol.EVERY)


def cmd_pin(args) -> None:
    run = pick(args.run)
    need_orch(run)
    reason = " ".join(args.reason).strip()
    if not args.off and not reason:
        raise Refused('Say why this orch should stay: orch pin "reason"')
    run.set("pin", None if args.off else reason)
    print("Rotation is on again." if args.off else
          f"Pinned. You will be compacted near {run.config['compact_window'] // 1000}k tokens instead of rotated.")


def cmd_scale(args) -> None:
    run = pick(args.run)
    need_orch(run)
    cap, pools = None, {}
    for text in args.limits:
        name, _, number = text.rpartition("=")
        if not number.isdigit() or not 1 <= int(number) <= 16:
            raise Refused("Use 1 to 16, as in: orch scale 8, or: orch scale opus=4")
        if name and name not in run.config["pools"]:
            raise Refused(f"No pool '{name}'. Choose from: {', '.join(run.config['pools'])}")
        if name:
            pools[name] = int(number)
        else:
            cap = int(number)
    with run.tx():
        if cap:
            run.set("cap", cap)
        run.set("pool_max", {**run.get("pool_max", {}), **pools})
    print(f"Set, as far as usage and memory allow.\n{supervisor.capacity_text(run)}")


def cmd_limit(args) -> None:
    """Set or show spending limits. Outside any pane it is the user's own terminal, or their contact."""
    run = pick(args.run)
    need_orch(run)
    who, said = speaker(args.contact), (args.said or "").strip()
    if args.standing or args.specs:
        before = run.get("limits", {})
        try:
            if args.standing:
                notes = limits.stand(run, args.specs, who, said, args.until)
            else:
                changes = limits.parse(args.specs, run.config["pools"])
                notes = limits.change(run, changes, who, args.by == "user", args.answer, said)
        except ValueError as exc:
            raise Refused(str(exc)) from exc
        for note in notes:
            print(note)
        if who != "lead" and limits.loosened(before, run.get("limits", {})):
            handover.call(run)
            if later := handover.read_at(run, time.time()):
                print(later)
    found = None
    if run.get("limits"):  # Without one, no log is read.
        found = limits.read(  # Not saved: only the supervisor saves readings.
            run.rows("SELECT * FROM panes"), run.get("status"), run.config, run.get("limits_use"))
    print("\n".join([limits.table(run, found), *contact.lines(run.dir)]))


def cmd_pause(args) -> None:
    run = pick(args.run)
    need_orch(run)
    run.set("paused", not args.off)
    print("New work starts again." if args.off else "Paused: running work finishes, nothing new starts.")


def cmd_ask(args) -> None:
    """Put a choice to the user, with the work already done. It holds up what rests on it and nothing else."""
    run = pick(args.run)
    need_orch(run)
    question = " ".join(args.question).strip()
    if not question:
        raise Refused("Ask a question.")
    free = (args.free_text or "").strip()
    if args.free_text is not None and not free:
        raise Refused("--free-text says what a useful answer contains.")
    if args.secret and not free:
        raise Refused('--secret goes with --free-text "what a useful answer contains", such as "two lines: key=... and secret=...".')
    secret = args.secret or bool(keys.WANTED.search(free))
    exact_fields = {"folder": args.folder, "amount": args.amount, "action": args.deed}
    given = [name for name, value in exact_fields.items() if value is not None]
    field = t3.SCOPE_FIELDS.get(args.kind, "")
    names = [t3.split_option(option)[0] for option in args.option]
    if promised := [name for name in names if decisions.promises(name)]:
        raise Refused(f"{promised[0]!r} only promises an answer. Ask it as a question with free text instead: --free-text "
                      '"what a useful answer contains" (no --option or --pick needed). Do not ask what the user has already said.')
    scoped = field in given
    lacks = decisions.incomplete(args.option, args.pick, args.why, args.undo, free=bool(free),
                                 scoped=scoped or bool(field) and not args.option)  # `exact_of` says what to give then.
    if lacks:
        raise Refused(lacks)
    if "" in names or len({decisions.line(name) for name in names}) < len(names):
        raise Refused('Give each option a name of its own, before its first ": ". An answer is recorded by that name.')
    pick_name = (args.pick or "").strip()
    if pick_name and not scoped and not (field and not names) and pick_name not in names:
        raise Refused(f"--pick must name one of the options: {', '.join(map(repr, names))}.")
    if not args.only_you:
        raise Refused("Why can only the user decide this? Say so with --only-you: it cannot be undone, it leaves this machine, it spends "
                      "money, it changes the goal, it needs their access, or it is their taste. If none fits, it is yours: orch settle")
    if args.kind not in decisions.KINDS:
        raise Refused(decisions.KIND_FORM)
    exact = exact_of(run, args, names, pick_name)
    if scoped:
        pick_name = exact["pick"]
    name, group = (args.name or "").strip(), (args.group or "").strip()
    if not name or len(name) > decisions.NAME_MOST or name != decisions.line(name):
        raise Refused(decisions.NAME_FORM)
    if group != decisions.line(group):
        raise Refused('--group is one line, such as "Release".')
    blocked = [task_arg(run, part.strip()) for part in (args.blocks or "").split(",") if part.strip()]
    late = [f"T{task['num']}" for task in blocked if task["status"] not in ("queued", "parked")]
    if late:
        raise Refused(f"{', '.join(late)} cannot be held: only queued or parked tasks can wait. Park it, or let it do what does not rest on this.")
    with run.tx(durable=True):
        if args.kind == "spending" and (why_not := limits.check_question(run, args.option)):
            raise Refused(why_not)
        key = decisions.ask(run, question, args.only_you, options=args.option, why=args.why, undo=args.undo,
                            kind=args.kind, name=name, **({"group": group} if group else {}), **({"free_text": free} if free else {}),
                            **({"secret": True} if secret else {}),
                            **{"pick": pick_name, **exact})
        if allowed.NUMBER in exact.get("command", ""):  # Before anybody sees the card.
            item = decisions.every(run)[key]
            line = item["command"].replace(allowed.NUMBER, key)
            decisions.save(run, key, {**item, "command": line, "files": allowed.named_files(line, item["folder_run"])})
        if exact.get("command") and not t3.held_choices(decisions.every(run)[key]):
            raise Refused("A card cannot show this command and its folder whole, so no tap could allow it. Put it in a script without "
                          "keys, and name that.")
        for task in blocked:  # Asked anew: what was taken back no longer holds these.
            known = decisions.every(run)
            run.set(f"rests.{task['num']}", [one for one in run.get(f"rests.{task['num']}", [])
                                             if known.get(one, {}).get("state") != "withdrawn"])
            decisions.hold(run, task["num"], [key])
    decisions.announce(run, key)
    print(f"{key} is with the user{', with your recommendation' if pick_name else ''}. Do not wait: queue everything that does not rest on it, and what is needed "
          f"either way. Work that does rest on it can be queued too, with --after {key}."
          + (" The answer goes into a private file; you and the workers are told where." if secret else ""))


def plain_line(flag: str, text: str, most: int, check=t3.unshowable) -> str:
    """One line of what would be allowed: it must reach the user's card as it is written."""
    text = text.strip()
    if not text:
        raise Refused(f"{flag} is empty. Say it on one line, or leave the option out.")
    if "\n" in text or "\r" in text:
        raise Refused(f"{flag} is one line. Write it without line breaks.")
    if len(text) > most:
        raise Refused(f"{flag} is {len(text)} characters and takes at most {most}. Name it shorter, or ask smaller questions.")
    if found := check(text):
        raise Refused(f"{flag} holds what a card cannot show plainly ({found}): a character that cannot be seen or turns the "
                      "text round, two blanks in a row, a mark laid over a letter, or a right-to-left letter. Type it again "
                      "in plain characters.")
    return text


def composed(text: str) -> str:
    """With each accented letter as one character. Not where a path may be named: its bytes are what it is called."""
    return text if "/" in text else unicodedata.normalize("NFC", text)


def exact_of(run: Run, args, names: list[str], pick: str) -> dict:
    """What a question of a held kind says exactly: the fields to keep on it. Refused where it says too little."""
    values = {"folder": args.folder, "amount": args.amount, "action": args.deed}
    given = [name for name, value in values.items() if value is not None]
    field = t3.SCOPE_FIELDS.get(args.kind)
    if not field:
        if given or any(one is not None for one in (args.not_included, args.used_by, args.runs)):
            raise Refused(f"--folder, --amount, --action, --not-included, --used-by and --command go only with a question of kind "
                          f"{', '.join(decisions.HELD)}.")
        return {}
    if wrong := [name for name in given if name != field]:
        raise Refused(f"--{wrong[0]} is not for {args.kind}: say what is allowed with --{field}.")
    if not given:
        if args.not_included is not None:
            raise Refused(f"--not-included goes with --{field}.")
        if args.kind == "spending" and exact_changes(run, names):
            return {"exact": True}
        example = {"folder": "--folder PATH", "amount": '--amount "20 EUR, once, for ..."', "action": '--action "..." naming the thing'}
        raise Refused(f"Say exactly what is allowed: {example[field]} (no --option then; --pick allow, or --pick \"don't allow\")."
                      + (" Or make every option the exact change, such as sonnet=5M or use-up claude until reset, "
                         "with one more named keep." if args.kind == "spending" else ""))
    if args.option or args.free_text is not None:
        raise Refused(f"With --{field} the two choices are Allow and Don't allow. Leave out --option and --free-text.")
    if field == "folder":
        # A real folder keeps its name as it is on disk. One a card cannot show plainly gets no button there.
        value = plain_line("--folder", values[field], t3.FIELD_MOST[field], t3.unseen)
        folder = Path(value).expanduser()
        if not folder.is_dir():
            raise Refused(f"--folder takes a folder that exists, not {value}.")
        folder = folder.resolve()
        value = plain_line("--folder, written out in full,", str(folder), t3.FIELD_MOST[field], t3.unseen)
        if Path.home().resolve().is_relative_to(folder):
            raise Refused(f"{value} is the home folder or holds it, which is too much to trust at once. Name a smaller folder, "
                          "such as the project's own.")
    else:
        value = plain_line(f"--{field}", composed(values[field]), t3.FIELD_MOST[field])
        if field == "amount" and not re.search(r"\d", value):
            raise Refused('--amount needs a figure, such as "20 EUR, once, for ...".')
    found = {field: value}
    if args.not_included is not None:
        found["not_included"] = plain_line("--not-included", composed(args.not_included), t3.FIELD_MOST["not_included"])
    if args.kind in allowed.KINDS:
        found["follow"] = True
    if args.used_by is not None:
        found["used_by"] = plain_line("--used-by", composed(args.used_by), t3.FIELD_MOST["used_by"])
    elif args.kind in allowed.KINDS and CLOSES.search(value):
        raise Refused("This closes, blocks or removes something. Say who uses it now and how you know, for example --used-by "
                      '"two monitors, seen in its log of the last 24 hours" or --used-by "nobody in 7 days of its log". Look first: '
                      "a question with a guess here makes the user find out.")
    if args.runs is not None:
        if args.kind not in allowed.KINDS:
            raise Refused(f"--command goes with kind {', '.join(allowed.KINDS)}.")
        found["command"] = plain_line("--command", args.runs, t3.FIELD_MOST["command"])
        found["folder_run"] = os.getcwd()
        try:
            allowed.plain(found["command"].replace(allowed.NUMBER, "Q0"), found["folder_run"])
            found["files"] = allowed.named_files(found["command"], found["folder_run"])
        except allowed.No as exc:
            raise Refused(str(exc)) from exc
    said = pick.casefold().replace("\u2019", "'").strip(" .!")
    if said not in ("allow", "don't allow", "dont allow"):
        raise Refused('--pick says what you recommend: allow, or "don\'t allow".')
    found["pick"] = f"Allow: {value}" if said == "allow" else t3.DENY
    return found


# What an action says that takes something away from whoever uses it. Deleting files has a kind of its own.
CLOSES = re.compile(r"(?i)\b(?:close|block|disable|turn off|switch off|shut|unpublish|uninstall|remove the)\b")


def exact_changes(run: Run, names: list[str]) -> bool:
    """Whether every option of a spending question is an exact change, but for one that changes nothing."""
    changing = [name for name in names
                if limits.named(name, run.config["pools"]) or limits.USE_UP.fullmatch(" ".join(name.split()).lower())]
    others = [name for name in names if name not in changing]
    return bool(changing) and len(others) <= 1 and all(name.casefold() in decisions.NOTHING_CHANGES for name in others)


def need_words(key: str, item: dict, answer: str, said: str) -> None:
    """A held kind of question is settled only with the user's own words on record, and not with words that say otherwise."""
    if not any(one.isalnum() for one in said) or said.casefold() in ("their words", "their exact words", "the user's exact words"):
        raise Refused(f'{key} is settled only by the user. Give what they said, word for word: --said "the user\'s exact words". '
                      "If they have not answered it, ask them; never answer for them.")
    example = f'"{key}: allow" or "{key}: don\'t allow"' if decisions.scope(item) else f'"{key}:" and their choice'
    if decisions.speaks_of_all(said) and not decisions.names(said, key):
        raise Refused(f"Those words speak of everything and do not name {key}. Ask the user about {key} alone, and record "
                      f"words that name it, such as {example}.")
    if found := decisions.a_no_in(key, item, answer, said):
        raise Refused(f'Those words hold "{found}", so they cannot record {decisions.line(answer)!r} for {key}. Ask the user '
                      f"again, and record only words that say it plainly, such as {example}.")


def need_yes(key: str, item: dict, answer: str, said: str) -> None:
    """Words with nothing against them are still no yes: they must say the answer."""
    if not decisions.says_it(key, item, answer, said):
        example = f'"{key}: allow"' if decisions.scope(item) else f'"{key}:" and their choice'
        raise Refused(f"Those words do not say {decisions.line(answer)!r} for {key}. Ask the user again, and record only words "
                      f"that say it, such as {example}.")


def cmd_settle(args) -> None:
    """The orch decides, and leaves a record the user can overturn."""
    run = pick(args.run)
    need_orch(run)
    what = " ".join(args.what).strip()
    key = what.upper() if re.fullmatch(r"[QqDd]\d+", what) else None
    if not what:
        raise Refused("Settle what? A question in words, or Q2 or D3.")
    back = ""
    with run.tx(durable=True):  # An answer that arrives meanwhile is seen here, not written over.
        if key and key not in decisions.every(run) and key not in run.get("needs", {}):
            raise Refused(f"No open point called {key}.")
        known = decisions.every(run).get(key, {}) if key else {}
        if known.get("by") == "user":
            raise Refused(f"The user decided {key}. Only they can change it.")
        said = (args.said or "").strip()
        if known.get("state") == "withdrawn":
            raise Refused(decisions.withdrawn(key))
        if args.pick and known:
            args.pick = decisions.full_answer(known, args.pick)
        if known.get("kind") in decisions.HELD and args.by != "user":
            back = take_back(run, key, known, args)
        elif args.by == "user":
            if not known or not args.pick:
                raise Refused("Name the open question and what the user said: orch settle Q2 --by user --pick \"...\"")
            if not decisions.heard_since(run, key):
                raise Refused(f"The user has said nothing since {key} was asked.")
            if known.get("kind") in decisions.HELD:
                need_words(key, known, args.pick, said)
                why_not = decisions.quotes(run, key, said, args.pick)
                if why_not is None:
                    raise Refused(f"Nothing the user typed to this run since {key} was asked is on disk, so their words cannot be "
                                  "checked. They can answer on its card in T3, or tell their contact, who records it with --said.")
                if why_not:
                    raise Refused(why_not)
                need_yes(key, known, args.pick, said)  # Last: the refusals above say more.
        elif known.get("state") == "open" and args.by != "moot":
            raise Refused(f"{key} is with the user, because: {known['only_you']} If that no longer holds, say why: --by moot --pick ... --why ...")
        else:
            # A split already has its two sides on file.
            sides = args.option or known.get("options") or ([f"both sides are set out in debates/{key}/verdict.md"] * 2 if key else [])
            lacks = decisions.incomplete(sides, args.pick, args.why, args.undo or known.get("undo"))
            if lacks:
                raise Refused(lacks)
        if not back:
            if not key:
                key = decisions.new_key(run)
                decisions.save(run, key, {"question": what, "state": "open", "asked": time.time(), "only_you": "", "pick": args.pick})
            kept_in = ""
            if args.by == "user":
                args.pick, kept_in, said = without_keys(run, key, known, args.pick, said)
            settled = decisions.settle(run, key, "user" if args.by == "user" else "the orch", args.pick, keys=kept_in, options=args.option, why=args.why,
                                       undo=args.undo, how=args.how, through="lead" if args.by == "user" else None,
                                       said=said if args.by == "user" else "",
                                       touches=split_list(args.touches) if args.touches is not None else None)
    if back:
        print(back)
    elif args.by == "user":
        print(f"Repeat this to the user:\n{decisions.settled_line(key, settled)}")
    else:
        print(f"{key} is settled: {args.pick}. It is in {run.dir / 'decisions.md'}, where the user can overturn it.")


def cmd_do(args) -> None:
    """The user's tap let this one command past the lead's own safety check, so the engine runs it, not the lead."""
    run = pick(args.run)
    need_orch(run)
    key = args.key.upper()
    try:
        code, out = allowed.do(run, key)
    except allowed.No as exc:
        raise Refused(f"{key} was not run. {exc}") from exc
    text = Path(out).read_text(encoding="utf-8", errors="replace")
    print(text[-allowed.SHOWN:].rstrip())
    if code is None:
        print(f"{key}: stopped after {allowed.LONGEST // 60} minutes. What it did is not known. Look, then: orch did {key} \"...\"")
    else:
        print(f"{key}: exit code {code}. That yes is used up. Check that it really worked, and tell the user. Output: {out}")
    if code != 0:
        raise SystemExit(1)


def cmd_did(args) -> None:
    run = pick(args.run)
    need_orch(run)
    key, result, why = args.key.upper(), decisions.line(" ".join(args.result)), decisions.line(args.blocked or "")
    if bool(result) == bool(why):
        raise Refused(f'Say what came of it: orch did {key} "restarted, its page answers", or orch did {key} --blocked "why".')
    item = decisions.every(run).get(key) or {}
    if not item.get("follow") or item.get("state") != "settled" or not str(item.get("answer")).startswith("Allow"):
        raise Refused(f"{key} is nothing the user allowed that has to be recorded.")
    allowed.record(run, key, result, why)
    print(f"{key} is recorded as blocked, and the user gets a notice. Tell them too what they can do." if why else f"{key} is recorded as done.")


def take_back(run: Run, key: str, known: dict, args) -> str:
    """A held question is never the orch's to decide. It can only take back an open one, which answers nothing."""
    if known["state"] != "open":
        raise Refused(f"{key} is of kind {known['kind']}, which you never decide. To change it, ask anew with orch ask.")
    if args.by != "moot":
        raise Refused(f"{key} is with the user, because: {known['only_you']} A question of kind {known['kind']} is never yours to "
                      f'decide. If it no longer needs them, take it back: orch settle {key} --by moot --why "..."')
    if args.option or args.pick and decisions.line(args.pick).casefold().strip(" .!\"'") not in decisions.WITHDRAWS:
        raise Refused(f"{key} is of kind {known['kind']}: moot only takes it back and answers nothing. Leave out --pick and "
                      "--option; --why says why it no longer needs them.")
    if not (args.why or "").strip():
        raise Refused('Say why it no longer needs them: --why "..."')
    decisions.withdraw(run, key, args.why)
    waiting = decisions.resting(run, key)
    said = f"{key} is withdrawn, not answered: nothing was allowed by it."
    if waiting:
        said += (f" {', '.join(waiting)} rested on it and stay waiting: ask anew with `orch ask ... --blocks {','.join(waiting)}`, "
                 "or cancel them.")
    return said


ANSWER_BYTES = 60_000  # of an answer from T3, with the evidence of up to two taps
ANSWER_WAIT = 10       # seconds for it to arrive on stdin


def stdin_bytes(most: int, what: str, over: str = "Give less.") -> bytes:
    """All of stdin, without waiting for it without end."""
    data, end = b"", time.monotonic() + ANSWER_WAIT
    while len(data) <= most:
        if not select.select([sys.stdin.fileno()], [], [], max(0, end - time.monotonic()))[0]:
            raise Refused(f"No {what} came on stdin within {ANSWER_WAIT}s.")
        more = os.read(sys.stdin.fileno(), 65536)
        if not more:
            return data
        data += more
    raise Refused(f"That {what} is over {most} bytes. {over}")


def answer_from_stdin() -> str:
    data = stdin_bytes(ANSWER_BYTES, "answer", "Give a shorter one, or decide in the terminal.")
    return data.decode(errors="replace").strip()


def cmd_decide(args) -> None:
    """The user answers a question, settles a split or overturns a decision, during the run or after it."""
    key = args.debate.upper()
    if args.source and not args.run:
        raise Refused("An answer from T3 names its run: --run RUN")
    if args.stdin and not args.source:
        raise Refused("--stdin goes with --from t3.")
    run = pick(args.run, own=True, can=lambda run: decisions.still_open(run) if key == "ALL" else
               key in run.get("needs", {}) or key in decisions.every(run))
    if args.source:
        # T3's server may have inherited a pane's name, so only a pane of this very run is refused.
        mine = os.environ.get("CORTEX_ORCH_RUN", "")  # The folder itself, however it is written.
        if caller(run) and os.path.exists(mine) and os.path.samefile(mine, run.dir):
            raise Refused("This one is for the user. To decide something yourself: orch settle")
        text = answer_from_stdin() if args.stdin and not args.decision else ""
        if key == "ALL" or args.change or not text:
            raise Refused("From T3, answer one open question in words. Anything else is said to the agent you talk to.")
        decide(run, key, text, source=args.source)
        return
    # Every pane of every run has a pane's name. The run's own folder alone says nothing: its `bin/orch` sets that for anyone.
    if os.environ.get("CORTEX_ORCH_PANE"):
        raise Refused("This one is for the user. To decide something yourself: orch settle")
    who = unpaned(args.contact)
    said = (args.said or "").strip()
    if key == "ALL":
        found = decisions.still_open(run)
        if not found:
            raise Refused("No question is waiting for you.")
        left = []
        for each in found:
            item = decisions.every(run)[each]
            # A yes to all is no word on any one of them, so a contact's settles only the light kinds.
            if not item.get("pick") or who == "contact" and item.get("kind") not in t3.ANSWERABLE:
                left.append(each)
            else:
                decide(run, each, item["pick"], sweeping=True, who=who, said=said)
        if left:
            items = decisions.every(run)
            print("Still open, to be answered one at a time:")
            for each in left:
                print(f"  {each} ({decisions.name_of(items[each])}): {decisions.line(items[each]['question'])}")
        return
    text = " ".join(args.decision).strip()
    known = decisions.every(run).get(key)
    if key not in run.get("needs", {}) and not known:
        raise Refused(f"Nothing called {key} is waiting for you.")
    answered = known and known.get("via") and not args.change  # In T3: `decide` says so.
    if not text and not (known and (known["state"] == "open" or answered)):
        raise Refused("Say what you decided.")
    if not text and not known.get("pick"):
        raise Refused(f"{key} has no recommendation to take. Say what you decided.")
    decide(run, key, text or known["pick"], change=args.change, who=who, said=said)


def decide(run: Run, key: str, text: str, source: str | None = None, change: bool = False, sweeping: bool = False,
           who: str = "user", said: str = "") -> None:
    # One step from reading to writing, so the first answer counts. An answer the lead never hears of would be as good as lost.
    if not text.strip(". …"):  # The command as it is shown, run without filling it in.
        raise Refused(f'Put your answer in place of the dots: cortex orch decide {key} "..."')
    with run.tx(durable=True):
        before = decisions.every(run).get(key, {})
        if before.get("state") == "withdrawn":
            raise Refused(decisions.withdrawn(key))
        proof = []
        if source and before.get("state") == "open" and before.get("kind") in decisions.HELD:
            text, proof = tapped_answer(run, key, before, text)
        elif source:
            if why := decisions.not_from_t3(run, key):
                raise Refused(why)
        elif sweeping and before["state"] != "open":
            print(f"{key} was settled meanwhile, so it stays: {decisions.line(before['answer'])}")
            return
        elif before.get("via") and not change:
            raise Refused(f"{key} was already answered in T3: {decisions.line(before['answer'])}. To replace it, give the same command with --change: "
                          f'cortex orch decide {key} --change "..."')
        path = run.dir / "debates" / key / "verdict.md"
        if path.is_file():  # After the commit, like the page: a kill must not leave a verdict the run does not have.
            run.after(lambda: write_atomic(path, path.read_text(encoding="utf-8").rstrip() + f"\n\nDecided by the user: {decisions.line(text)}\n"))
        active = run.get("status") == "active"
        through = None if source or who != "contact" else "contact"
        if not source:
            text = decisions.full_answer(before, text) if before else text
        spending = (not source or bool(proof)) and before.get("kind") == "spending"
        changes = limits.named(text, run.config["pools"]) if spending else []
        use = limits.USE_UP.fullmatch(" ".join(text.split()).lower()) if spending else None
        late = []
        if proof:  # A tap may be read only after a restart: what the user has set since it stands.
            tapped = min(one["at"] for one in proof)
            late = [name for name, _, _ in changes if run.get("limits_said", {}).get(name, {}).get("at", 0) >= tapped]
            if use and run.get("use_up_said", {}).get(use[1], {}).get("at", 0) >= tapped:
                late.append(use[1])
            if late:
                changes, use = [], None
        if use and through and not said:
            raise Refused('Only the user says use-up. Say what they told you: --said "their words".')
        if through and changes and not said:
            try:
                limits.unquoted(run, changes)  # Before anything is written, the log's own file included.
            except ValueError as exc:
                raise Refused(str(exc)) from exc
        if through and before.get("kind") in decisions.HELD:
            need_words(key, before, text, said)
            need_yes(key, before, text, said)
        # Last, so that the checks above saw the user's own words. A held kind's answer is one of its choices, never a key.
        text, kept_in, quoted = without_keys(run, key, before, text, said if through else "")
        settled = decisions.settle(run, key, "user", text, via=source, direct=not source or bool(proof),  # Not what the lead records.
                                   through=through, said=quoted, proof=proof, keys=kept_in)
        notes = [f"Not applied: you changed the limit of {', '.join(late)} after this tap, and that stands."] if late else []
        if changes:  # An exact change is applied here: nobody has to carry the answer to `orch limit`.
            try:
                notes = limits.change(run, changes, who, said=said, question=key)
            except ValueError as exc:
                raise Refused(str(exc)) from exc
        if use:
            try:
                limits.use_up(run, use[1], who, said, question=key)
            except ValueError as exc:
                raise Refused(str(exc)) from exc
        if active:
            handover.call(run)
            # The answer wakes it, so the run no longer waits for the user to do so. One from T3 starts no lead that was
            # closed or keeps failing: it stays in the queue until the run is resumed.
            if not source or run.get("needs", {}).get("orch") == IDLE:
                run.met("orch")
            if proof:
                run.send("orch", source, tapped_news(key, settled, proof, changes, notes if late else []))
            elif source:
                # Not sender 'user': that would let the lead record any open question as answered by them.
                run.send("orch", source, f"{key} was answered in T3: {text}\nThis answers {key} only: it approves no trust, "
                                         "permission, spending, publishing, deleting or access, which have cards of their own.")
            else:
                replaced = "the answer from T3" if before.get("via") else "your choice"
                spoke = f"The user's contact settled {key}" if through else f"I settled {key}"
                applied = f"\nThe limits are changed to that: {limits.spec_of(changes)}." if changes else ""
                sent = run.send("orch", "user", f"{spoke}: {text}{applied}" + (
                    f"\nThis replaces {replaced}, {before['answer']}. Find what was built on that and put it right."
                    if before.get("answer") else ""))
                # Filed for the lead to read. It answers this question, and vouches for no other.
                run.set("relayed", [*run.get("relayed", []), sent])
    if active and source:  # T3's PATH may not find tmux: use the one the run was started with.
        os.environ["PATH"] = run.config.get("path") or os.environ.get("PATH", "")
        try:
            ensure_supervisor(run)
        except Exception as exc:  # The answer is recorded, and failing now would read as a refusal.
            print(f"The supervisor could not be restarted: {exc}", file=sys.stderr)
    elif active:
        ensure_supervisor(run)
    print(f"{key} is settled, answered in T3: {text}" if source else decisions.settled_line(key, settled))
    for note in notes:
        print(note)


def without_keys(run: Run, key: str, item: dict, answer: str, said: str) -> tuple[str, str, str]:
    """(the answer to record, the file its keys are in or "", the quoted words) of what the user answered."""
    choices = [item.get("pick"), *(t3.split_option(one)[0] for one in item.get("options") or [])]
    if item.get("kind") in decisions.HELD or answer in choices:
        return answer, "", keys.masked(said)
    secret = bool(item.get("secret"))
    answer, path = keys.put_away(run.dir, key, answer, whole=secret)
    return answer, path, "" if secret else keys.masked(said)


def tapped_answer(run: Run, key: str, item: dict, given: str) -> tuple[str, list]:
    """(the answer, what proves each tap) of a question of a held kind, from what `t3.py` hands over after it has read
    T3's record. Read in the transaction that settles: all is held against the question as it is now."""
    try:
        data = json.loads(given)
        evidence, mark = list(data["evidence"]), data["hash"]
    except (ValueError, KeyError, TypeError):
        raise Refused(decisions.not_from_t3(run, key)) from None
    if any(os.environ.get(name) for name in (*AGENT_MARKS, "CORTEX_ORCH_PANE", "CORTEX_ORCH_RUN")):
        raise Refused(f"{key} takes a tap on its card in T3, which no agent's shell can hand in.")
    if mark != t3.card_hash(key, item):
        raise Refused(f"{key} has changed since its card was shown")
    taps = t3.held_choices(item)
    if not taps:
        raise Refused(f"No button may allow {key}. Tell the agent you talk to.")
    try:
        labels = [one["text"].rsplit("\n", 1)[1] for one in evidence]
        proof = [{"request": str(one["requestId"]), "source": one["creationSource"], "text": one["text"], "at": float(one["at"])}
                 for one in evidence]
        people = all(one["createdBy"] == "user" and one["creationSource"] in t3.PEOPLE and one["requestId"] for one in evidence)
    except (KeyError, TypeError, ValueError, IndexError, AttributeError):
        raise Refused(f"What came with the answer to {key} is not the record of a tap.") from None
    if not people:
        raise Refused(f"T3's record does not show that you answered {key}.")
    if len({one["request"] for one in proof}) != len(proof):
        raise Refused(f"One tap cannot count twice for {key}.")
    if item.get("exact"):
        answer = labels[0] if len(labels) == 1 and labels[0] in taps[0] else None
    elif labels == [t3.DENY] or len(taps) == 2 and labels == [taps[0][0], t3.LEAVE]:
        answer = t3.DENY
    else:
        answer = taps[0][0] if labels == [tap[0] for tap in taps] else None
    if answer is None:
        raise Refused(f"These taps do not make an answer to {key}.")
    return answer, proof


def tapped_news(key: str, item: dict, proof: list, changes: list, late: list) -> str:
    """What the lead is told of an answer of the user's own taps: which question, its exact scope, and no more."""
    where = " and ".join(sorted({one["source"] for one in proof}))
    head = f"{key} ({decisions.name_of(item)}) was answered by the user, tapped on its card in T3 ({where}): {item['answer']}"
    lines = [head, f"The question: {decisions.line(item['question'])}"]
    value = decisions.scope(item)
    if value and item["answer"] == t3.DENY:
        lines.append(f"They did not allow: {value}. Nothing here is allowed.")
    elif value:
        lines.append(f"This covers exactly {value} and nothing else.")
        if item.get("not_included"):
            lines.append(f"Not included: {item['not_included']}.")
        if item.get("follow"):
            lines.append(f"Next: {allowed.how(key, item)}.")
        if item["kind"] == "trust":
            lines.append("That folder only, not what is above, below or beside it, and `orch trust` allows no more than before.")
    else:
        lines.append("It covers this answer to this question and nothing else.")
    if changes:
        lines.append(f"The limits are changed to that: {limits.spec_of(changes)}.")
    return "\n".join([*lines, *late])


def cmd_finish(args) -> None:
    run = pick(args.run)
    need_orch(run)
    unfinished = run.tasks("queued", "running", "parked", "review", "blocked")
    if unfinished and not args.force:
        listing = ", ".join(f"T{task['num']} {task['status']}" for task in unfinished)
        raise Refused(f"Still open: {listing}. Accept, revise or cancel them first.")
    apart = [f"T{task['num']}" for task in run.tasks("accepted") if task["worktree"]]
    if apart and not args.force:
        raise Refused(f"Accepted but not merged: {', '.join(apart)}. The user's checkout does not have that work yet. "
                      "Run `orch merge` for each, or `orch cancel` what is not wanted.")
    blocked = [line for line, item in zip(allowed.lines(run), allowed.waiting(run).values()) if item.get("blocked")]
    if (left := [line for line in allowed.lines(run) if line not in blocked]) and not args.force:
        raise Refused("Allowed by the user, with no result recorded. Do it, or record what became of it with `orch did`:\n- " + "\n- ".join(left))
    summary = " ".join(args.summary).strip()
    if not summary:
        raise Refused("Say what was achieved, how it was checked, and what is left.")
    if blocked:
        summary += "\n\nAllowed by you, and not done:\n- " + "\n- ".join(blocked)
    own = t3.started_here(str(run.dir))
    if own and not (args.no_question or args.force) and not decisions.questions(run):
        raise Refused(decisions.ASK_FIRST)
    with run.tx(durable=True):  # No report can be filed between looking for lessons and finishing, and no question.
        if (asked := decisions.questions(run)) and not args.force:
            raise Refused(decisions.still_asked(asked))
        held, notice = lessons.before_finish(run, (args.remembered or "").strip())
        if not held:  # Refused outside the transaction, which would undo what was shown.
            result, old = run.dir / "result.md", run.dir / "result-old.md"
            if result.is_file():  # A run that goes on and ends again must not lose what it said before.
                earlier = old.read_text(encoding="utf-8") + "\n---\n\n" if old.is_file() else ""
                write_atomic(old, earlier + result.read_text(encoding="utf-8"))
                print(f"The earlier result is kept in {old}")
            write_atomic(result, summary + "\n")
            shelve_workers = [pane for pane in run.panes("worker") if pane["pane_id"]]
            run.set("finished_at", time.time())  # Before the status: kept worktrees are removed some days after this.
            run.set("status", "finished")
    if held:
        raise Refused(held)
    if notice:
        print(notice)
    run.alert(f"finished. {summary[:200]}")
    for pane in shelve_workers:
        panes.kill(pane["pane_id"])
        run.set_pane(pane["name"], status="reaped")
    if run.get("limits"):
        try:
            limits.record_costs(run)
        except Exception as exc:  # The run is finished; `orch ledger` can still fill these in.
            run.log("limit", f"what its tasks cost was not kept: {type(exc).__name__}")
    print(f"Finished. Summary saved to {run.dir / 'result.md'}")
    if own:
        print(decisions.LAST_WORDS)


def brief(run: Run) -> str:
    """Everything a new or compacted orch needs, rebuilt from disk."""
    parts = [f"# Goal\n\n{run.config['goal']}", *filter(None, [allowed.for_brief(run), lessons.for_brief(run)]), f"# Board\n\n{supervisor.board(run)}", f"# Pools\n\n{pool_text(run.config)}"]
    waiting = run.tasks("review", "blocked", "failed", "parked")
    if waiting:
        parts.append("# Waiting for you\n\n" + "\n".join(
            f"- T{task['num']} {task['status']}: {task['title']}. Read it with `orch show T{task['num']}`"
            + (" (its tests are still to run; you are told)" if testrun.get(run, task["num"]) else "") for task in waiting))
    if decisions.every(run):
        parts.append(f"# Decisions\n\nReasons and options are in {run.dir / 'decisions.md'}.\n\n" + "\n".join(
            f"- {key}: {item['question']} " + (f"OPEN, with the user. You recommended {item['pick']}" if item["state"] == "open"
                                              else "withdrawn by you, not answered: nothing was allowed" if item["state"] == "withdrawn"
                                              else f"{decisions.line(item['answer'])} (by {item['by']}{', answered in T3' if item.get('via') else ''})")
            for key, item in decisions.every(run).items()))
    handoff = run.get("handoff")
    if handoff and not Path(handoff).is_file():
        handoff = None
    handoff_at = (run.get("handoff_at") or 0) if handoff else 0
    if handoff:
        date = f" written {lessons.stamp(handoff_at)}" if handoff_at else ""
        parts.append(f"# Handoff{date}\n\n{handoff}")
    if run.get("generation", 0) > 1:
        sources = [name for name in ("decisions.md", "lessons.md") if (run.dir / name).is_file()]
        sources.extend(("the task folders' briefs and reports", "log.md"))
        title = "Where to pick up" if handoff else "No handoff"
        parts.append(f"# {title}\n\nFor the current state, read {', '.join(sources[:-1])} and {sources[-1]} in {run.dir}.")
    said = run.rows("SELECT body, created FROM messages WHERE dest='orch' AND sender='user' AND created>? ORDER BY id DESC LIMIT 10",
                    handoff_at)
    if said:  # An instruction must survive its reader.
        since = " since the last handoff" if handoff_at else ""
        parts.append(f"# What the user said{since}\n\n" + "\n".join(
            f"- {time.strftime('%H:%M', time.localtime(row['created']))} " + "\n  ".join(row['body'][:1500].splitlines()) for row in reversed(said)))
    parts.append(f"# Files\n\n- Run folder: {run.dir}\n- Your guide: {run.dir / 'guide' / 'orch.md'}")
    return "\n\n".join(parts)


def cmd_brief(args) -> None:
    run = pick(args.run, reading=True)
    with run.tx():
        text = brief(run)
        news.remember_board(run, caller(run))
    print(text)


# -- everyone's commands ---------------------------------------------------
def cmd_say(args) -> None:
    if args.source or args.stdin:
        return from_t3.say(args, sys.modules[__name__])
    run = pick(args.run)
    text = " ".join(args.text).strip()
    target, pane = args.to, caller(run)
    address = None  # Set for task mail, which follows the task rather than the pane now doing it.
    if not text:  # `cortex orch say "hello"` talks to the orch.
        target, text = "orch", args.to
    if pane and pane["role"] == "orch" and target != "orch":
        need_orch(run)  # A replaced orch must not steer workers.
    if target != "orch":
        if re.fullmatch(r"[Tt]\d+", target):
            task = task_arg(run, target)
            if task["status"] == "parked":
                need_orch(run)
                sender = pane["name"] if pane else "user"
                with run.tx(durable=True):
                    if not supervisor.wake(run, task, text, sender):  # Woken or cancelled since the look above.
                        status = run.task(task["num"])["status"]
                        if status not in ("queued", "running"):
                            raise Refused(f"T{task['num']} is {status} just now, so your message was not sent.")
                        run.send(f"T{task['num']}", sender, text)
                print(f"T{task['num']} was parked, so it is queued again with your message.")
                return
            target = task["pane"] if task["status"] == "running" else None
            address = f"T{task['num']}"
        found = run.pane(target)
        if not found or found["name"] not in {live["name"] for live in run.panes("worker")}:
            raise Refused(f"{args.to} is not running, so it cannot be told anything.")
    if not pane:
        text, _ = keys.put_away(run.dir, "message", text)
    if target == "orch" and not pane:
        run.met("orch")
        handover.call(run, words=True)
        text += decisions.reminder(run)
    if args.now:
        if target == "orch":
            raise Refused("--now is for workers.")
        need_orch(run)
        type_into(run, target, text)
    else:
        with run.tx(durable=True):  # A report filed since the check above would leave task mail unread for good.
            if address and run.task(int(address[1:]))["status"] != "running":
                raise Refused(f"{address} stopped running just now, so your message was not sent.")
            sent = run.send(address or target, pane["name"] if pane else "user", text)
            if target == "orch" and not pane and unpaned() != "user":
                run.set("relayed", [*run.get("relayed", []), sent])
    ensure_supervisor(run)
    print(f"sent to {target} in {run.name}")
    if target == "orch" and not pane and (later := handover.read_at(run, time.time())):
        print(later)


def cmd_look(args) -> None:
    """The supervisor saves every live screen, so this works from inside a sandbox too."""
    run = pick(args.run, reading=True)
    name = task_arg(run, args.pane)["pane"] if re.fullmatch(r"[Tt]\d+", args.pane) else args.pane
    path = run.dir / "panes" / str(name) / "screen.txt"
    if not run.pane(name) or not path.is_file():
        raise Refused(f"No screen for {args.pane}. See: orch board")
    print(path.read_text(encoding="utf-8"))


def cmd_inbox(args) -> None:
    run = pick(args.run)
    pane = caller(run)
    mail = news.inbox(run, pane) if pane else None
    if mail is None:
        raise Refused("Only a current orch or worker pane has an inbox.")
    print(mail or "No new messages.")


def after_heading(text: str) -> str:
    return re.split(r"(?im)^#+ *continue from here.*$", text, maxsplit=1)[1] if re.search(
        r"(?im)^#+ *continue from here", text) else ""


def cmd_report(args) -> None:
    mail = file_report(args)
    lessons.write(pick(args.run))
    if mail:  # Raised only now: inside the transaction it would roll back the read and repeat the mail.
        raise Refused("REPORT NOT FILED: mail for your task was waiting, and there may be more. Act on it, update "
                      f"your report, then run `orch report` again.\n\n{mail}")
    print("Report filed. End your turn now; you are finished.")


def file_report(args) -> str | None:
    """File the report, or change nothing and return the unread task mail to be acted on first."""
    run = pick(args.run)
    pane = caller(run)
    text = read_text(args.file)
    data = seen = None
    uncommitted = ""
    task = run.task(pane["task"]) if pane and pane["task"] else None
    if args.outcome != "declined" and task and task["pane"] == pane["name"] and task["status"] == "running" and task["kind"] == "work":
        seen = files.pin(run, task)
        uncommitted = files.uncommitted_report(task)
        refusal.moved(run, pane)
    # What the report points at was written by the worker and by Git, which flush little. All of it, before the row.
    os.sync()
    with run.tx(durable=True):
        pane = caller(run)  # Again: it may have died while the report waited on stdin.
        task = run.task(pane["task"]) if pane and pane["task"] else None
        if not task or task["pane"] != pane["name"] or pane["status"] not in LIVE:
            raise Refused("You have no task to report on.")
        if task["status"] != "running":
            raise Refused(f"T{task['num']} is already {task['status']}. Stop here.")
        if args.outcome == "blocked" and "recommend" not in f"{text} {args.message}".lower():
            raise Refused("A problem needs a way forward. Say what the options are, what speaks for and against each, and which one you "
                          "recommend. Do first whatever does not depend on it.")
        # A command that has just ended is news too, so it goes into the mail that holds this report back.
        held.settle(run, task["num"], time.time(), run.config["contract_minutes"]["worker"] * 60)
        mail = run.take(f"T{task['num']}")  # Once the task stops running, nobody would read it.
        if mail:
            return mail
        if args.outcome == "declined":
            reason = (args.message or "").strip()
            if not reason:
                raise Refused('Give the reason with -m "..."')
            report = run.task_dir(task["num"]) / "report.md"
            write_atomic(report, text or reason + "\n")
            run.set(f"report.{task['num']}", digest(report))
            lessons.copy(run, task["num"], text or "")
            refusal.declined(run, task, pane, reason)
            return None
        if not args.message and not text:
            raise Refused('Give a one-line summary with -m "..." and details with --file report.md')
        if args.outcome == "done" and task["kind"] != "work":
            try:
                data = json.loads(read_text(args.data) or "")
            except json.JSONDecodeError as exc:
                raise Refused(f"--data must be a JSON file: {exc}") from exc
            problem = debate.check_against(run, task, data)
            if problem:
                raise Refused(f"Not accepted: {problem}. Fix the JSON and report again.")
        folder = run.task_dir(task["num"])
        # A park the orch asked for keeps its wake rule, unless the worker names another.
        turn = args.outcome == "parked" and args.until == "claim"  # Back in the queue, which knows when the claim is free.
        if turn and not claims.rows(run, False, task["num"]):
            raise Refused("You are not waiting for a claim. If you asked for one, it is yours now: run `orch inbox` and go on.")
        rule = wake_rule(run, task, args.until) if args.outcome == "parked" and not turn and (args.until or not task["parking"]) else {}
        made = [str(Path(path).expanduser().resolve()) for path in args.made]
        absent = [path for path in made if not Path(path).exists()]
        if absent:
            raise Refused(f"--made names files that do not exist: {', '.join(absent)}")
        handoff = text if args.outcome == "parked" else after_heading(text or "")
        if task["kind"] == "work" and not (handoff or "").strip():
            if args.outcome == "parked":
                raise Refused("Parking needs a handoff: --file handoff.md")
            if pane["tokens"] >= run.config["reopen_tokens"]["cold"]:
                raise Refused("Your context is large, so whoever continues may not have it. End the report with a "
                              "`## Continue from here` section: state, decisions and why, dead ends, files worth reading.")
        if handoff:
            write_atomic(folder / "handoff.md", handoff)
        summary = (args.message or text.strip().splitlines()[0])[:600]
        write_atomic(folder / "report.md", text or summary + "\n")
        run.set(f"report.{task['num']}", digest(folder / "report.md"))  # Filed: nothing to rescue if its worker goes.
        run.set(f"outside.{task['num']}", None)
        if data is not None:
            write_atomic(folder / "result.json", json.dumps(data, indent=2))
        status = {"done": "review", "blocked": "blocked", "failed": "failed", "parked": "parked"}[args.outcome]
        run.set_task(task["num"], status="queued" if turn else status, summary=summary,
                     parking=time.time() if turn else None, waiting=None, **supervisor.session_of(pane), **rule)
        run.mail_done(f"T{task['num']}")  # A filed report closes what this worker had read.
        crossed, checker = "", run.get(f"check.{task['num']}")
        if task["kind"] == "work":
            files.record(run, task, made, seen)
            crossed = claims.trespass(run, task)
            if args.outcome == "done" and (note := run.get(f"test-note.{task['num']}")):
                crossed += note
                run.set(f"test-note.{task['num']}", None)
            if moved := run.get(f"moved_task.{task['num']}"):  # Kept, as a report may take several tries to file.
                crossed += f"\n{moved['said']}"
        ended = held.end(run, task["num"])
        if ended and ended[1]:  # It finished while this report was being filed.
            print(held.news(*ended))
            crossed += f"\nIts held command finished as it reported, {held.brief(*ended)}"
        elif ended:
            unfinished = ended[0]["command"][:200]
            print(f"Your held command was still running and is stopped: {unfinished}")
            crossed += f" Its held command was still running and was stopped: {unfinished}"
        woke = run.get(f"woke.{task['num']}")
        if woke and not turn:  # Back in the queue, nothing is said to the lead yet.
            run.set(f"woke.{task['num']}", None)
            if not news.had(pane, f"Whole output: {woke['log']}"):
                unheard = f"Its worker may never have seen how its held command went, {woke['said']}"
                crossed += f"\n{unheard}"
                if task["kind"] != "work":  # Nothing else of this report goes to the lead.
                    run.send("orch", pane["name"], f"T{task['num']}: {unheard}")
        lessons.copy(run, task["num"], text or "")
        run.log("report", f"T{task['num']} {args.outcome}: {summary}")
        if checker and task["kind"] == "work":  # Told with the verdict: alone it wakes nobody.
            run.set(f"uncommitted.{task['num']}", uncommitted)
        if args.outcome == "done" and task["kind"] == "work":
            run.set(f"report-notice.{task['num']}", {"summary": summary, "crossed": crossed, "uncommitted": uncommitted, "checker": checker})
        if args.outcome == "done" and task["kind"] == "work" and testrun.wanted(run, task["num"]):
            testrun.reported(run, task["num"], pane["name"], summary, crossed, checker, uncommitted)
        elif args.outcome == "done" and checker and task["kind"] == "work":
            run.set(f"checking.{task['num']}", checker)
            if crossed:
                run.send("orch", pane["name"], f"T{task['num']} is done and goes to its check.{crossed}")
        elif task["kind"] == "work" and not turn:
            run.send("orch", pane["name"],
                     f"T{task['num']} {args.outcome}: {summary}\nReport: {folder / 'report.md'}{crossed}{uncommitted}")
            if args.outcome == "done":
                testrun.told(run, task["num"])


# -- called by the agent CLIs, not by people -------------------------------
def cmd_supervise(args) -> None:
    start_watch()  # It keeps an eye on this process, as this one does on the panes.
    supervisor.Supervisor(pick(args.run)).loop()


def cmd_exited(args) -> None:
    run = pick(args.run)
    if caller(run):
        run.set_pane(caller(run)["name"], exit_code=args.code)


def cmd_status_line(args) -> None:
    data = json.load(sys.stdin)
    run = pick(args.run)
    pane = caller(run)
    if not pane:
        return
    context = data.get("context_window") or {}
    tokens = int(context.get("total_input_tokens") or 0)
    model = data.get("model") or {}
    model_id = model.get("id")
    effort = (data.get("effort") or {}).get("level", "")
    changes = {"seen": time.time(), "warned": 0}
    if tokens:
        changes["tokens"] = tokens
    if pane["status"] == "attention" and time.time() - pane["seen"] > 3:
        changes["status"] = "busy"  # The CLI is moving again, so the dialog was answered.
    with run.tx():
        now = run.pane(pane["name"])["status"]
        if now == "retiring" or now not in LIVE:  # Drawn as the pane closed: not a use of its session.
            changes = {key: value for key, value in changes.items() if key == "tokens"}
        elif pane["task"]:
            task = run.task(pane["task"])
            if task and task["pane"] == pane["name"]:
                ran = {key: value for key, value in (("ran_model", model_id), ("ran_effort", effort))
                       if isinstance(value, str) and value and value != task[key]}
                if ran:
                    run.update("tasks", "num", task["num"], **ran)
        elif pane["role"] == "orch" and isinstance(model_id, str) and model_id:
            ran = {"pane": pane["name"], "model": model_id, "effort": effort if isinstance(effort, str) else ""}
            if ran != run.get("lead_ran"):
                run.set("lead_ran", ran)
        run.set_pane(pane["name"], **changes)
    if data.get("rate_limits"):
        run.set("usage.claude", {**data["rate_limits"], "at": time.time()})
        limits.note_plan(run, "claude", data["rate_limits"])
    window = run.config["compact_window"]
    name = model.get("display_name", "")
    five = ((data.get("rate_limits") or {}).get("five_hour") or {}).get("used_percentage")
    usage = f"  5h {five:.0f}%" if five is not None else ""
    task = f" T{pane['task']}" if pane["task"] else ""
    print(f"{pane['name']}{task}  {name} {effort}  {tokens // 1000}k/{window // 1000}k{usage}")


def cmd_notify(args) -> None:
    """Codex calls this after each turn."""
    data = json.loads(args.payload)
    run = pick(args.run)
    pane = run.pane(args.pane)
    thread = data.get("thread-id") or ""
    if not pane or pane["status"] == "retiring" or pane["status"] not in LIVE or data.get("type") != "agent-turn-complete":
        return
    # Codex also announces its own side threads, such as the one that titles the
    # session. Only the worker's own thread, which has a session file, counts.
    if thread != pane["session"] and (pane["session"] or panes.codex_usage(thread) is None):
        return
    with run.tx():
        if run.get("orch") == pane["name"]:
            news.settle(run, ended=pane["name"])
        run.turn_done(pane["name"])  # First: an idle pane may be closed at once.
        run.set_pane(pane["name"], status="idle", seen=time.time(), session=thread,
                     detail=(data.get("last-assistant-message") or "")[:4000], failures=0, retry_at=None, warned=0)
        handover.answered(run, pane)
    worked(run, pane)
    if run.get("orch") == pane["name"]:
        advice = rotation_words(run, run.pane(pane["name"]))
        if advice:
            run.send("orch", "supervisor", advice)
    ensure_supervisor(run)


def cmd_hook(args) -> None:
    data = json.load(sys.stdin)
    run = pick(args.run)
    pane = caller(run)
    if not pane or run.get("status") != "active":
        return
    handler = HOOKS.get(data.get("hook_event_name"))
    if handler:
        # What the user types to the lead exists nowhere else, so that commit is on disk before the turn goes on.
        with run.tx(durable=pane["role"] == "orch" and data.get("hook_event_name") == "UserPromptSubmit"):
            pane = caller(run)
            if pane["status"] not in LIVE:
                return  # Closed already. A late hook must not bring it back, nor take mail meant for its successor.
            output = handler(run, pane, data)
        if output:
            print(output if isinstance(output, str) else json.dumps(output))
    ensure_supervisor(run)


def context(event: str, text: str) -> dict:
    return {"hookSpecificOutput": {"hookEventName": event, "additionalContext": text}}


def on_session_start(run: Run, pane: dict, data: dict):
    run.set_pane(pane["name"], status="busy" if pane["status"] == "starting" else pane["status"], seen=time.time(),
                 session=data.get("session_id"), transcript=data.get("transcript_path"))
    if run.get("orch") == pane["name"]:
        news.settle(run)
    if data.get("source") in ("compact", "clear") and run.get("orch") == pane["name"]:
        run.set("advised", 0)
        return context("SessionStart", f"Your context was reset. This is the run's state, from disk:\n\n{brief(run)}"[:9500])


def on_prompt(run: Run, pane: dict, data: dict):
    if pane["status"] != "retiring":
        run.set_pane(pane["name"], status="busy", seen=time.time(), blocks=0, warned=0, rang=0)
    typed = str(data.get("prompt", ""))
    open_ = ""
    # Neither a bell nor the engine's own opening line is the user answering a question.
    if run.get("orch") == pane["name"] and not typed.startswith((panes.BELL, handover.marker(run, pane["name"]))):
        run.met("orch")
        if not decisions.injected(typed):  # A notice of the program's own is not the user speaking.
            run.db.execute("INSERT INTO messages (dest,sender,body,created,delivered) VALUES ('orch','user',?,?,?)",
                           (typed, time.time(), time.time()))
            run.keep()
            handover.call(run, words=True)
            open_ = decisions.reminder(run).strip()
    box = run.mailbox(pane["name"])
    if box == "orch":
        news.settle(run)
        warm = typed == panes.WARM_LINE
        run.set("news.warming", pane["name"] if warm else None)
        message = "" if warm else news.offer_news(run, pane)
    else:
        message = run.take(box) if box else ""
    mail = "\n\n".join(filter(None, [message, open_]))
    return context("UserPromptSubmit", mail) if mail else None


def worked(run: Run, pane: dict) -> None:
    """A finished turn by the very pane that could not sign in shows that it can again, as a lead's shows its provider works."""
    handover.lead_worked(run, pane)
    if run.get(f"cut_off.{pane['agent']}"):
        run.set(f"cut_off.{pane['agent']}", None)
    if (run.get(f"signed_out.{pane['agent']}") or {}).get("pane") == pane["name"]:
        run.signed_in(pane["agent"])


def on_stop(run: Run, pane: dict, data: dict):
    waiting = bool(data.get("background_tasks"))
    values = {"seen": time.time(), "failures": 0, "retry_at": None,
              "detail": (data.get("last_assistant_message") or "")[:4000]}
    if pane["status"] == "retiring":
        return None
    leads = run.get("orch") == pane["name"]
    if leads:
        news.settle(run, ended=pane["name"])
    run.turn_done(pane["name"])
    worked(run, pane)
    if moved := refusal.moved(run, pane):
        run.send("orch", "supervisor", moved)
    warm = leads and run.get("news.warming") == pane["name"]
    if warm:
        run.set("news.warming", None)
    text = next_words(run, pane, waiting) if not warm and pane["blocks"] < MAX_BLOCKS else ""
    if leads and not (text or warm or waiting) and pane["blocks"] < MAX_BLOCKS:
        text = decisions.asked_in_words(run, str(data.get("last_assistant_message") or "")) or allowed.before_stop(run, pane)
    if text:
        run.set_pane(pane["name"], status="busy", blocks=pane["blocks"] + 1, **values)
        return {"decision": "block", "reason": text}
    run.set_pane(pane["name"], status="busy" if waiting else "idle", **values)
    if not waiting and not warm:
        handover.answered(run, pane)


def next_words(run: Run, pane: dict, waiting: bool) -> str:
    """What this pane should hear before it may stop, if anything."""
    box = run.mailbox(pane["name"])
    if box == "orch" and handover.past_stop(run, pane):
        return ""  # At the user's stop line its turn ends here, and it is closed.
    if box == "orch":
        mail = news.offer_news(run, pane) if run.unread(box) else ""
    else:
        mail = run.take(box) if box else ""
    if mail:
        return mail
    if pane["role"] == "worker":
        task = run.task(pane["task"])
        if task and task["status"] == "running" and not waiting and not task["waiting"] and pane["nags"] < supervisor.MAX_NAGS:
            run.set_pane(pane["name"], nags=pane["nags"] + 1)
            return (f"T{task['num']} has no report yet, so nobody knows it is done. Finish it, then run "
                    "`orch report done|blocked|failed|declined -m \"summary\"` (add `--file report.md` for details).")
        return ""
    return rotation_words(run, pane) if box else ""


def rotation_words(run: Run, pane: dict) -> str:
    config, now = run.config, time.time()
    if run.get("rotation") or run.get("proving") or "orch" in run.get("needs", {}):
        return ""
    steps = (f"Write a handoff with the /handoff skill's structure to {run.dir / 'handoffs' / 'draft.md'} "
             "(not into the project), then run `orch rotate --handoff` with that file.")
    other = handover.way_out(run, pane["agent"], now)
    state, why = handover.may_lead(run, pane, now)
    near = state == "tight" and limits.shut(run, handover.NEAR).get(limits.key(pane))
    if state == "tight" and not other and not run.get("called"):
        if run.get("stop_advised") == pane["name"]:
            return ""
        run.set("stop_advised", pane["name"])
        return (f"{why[0].upper()}{why[1:]}, and no other may lead. {steps.split(', then run')[0]} now, so the job can go on "
                "from disk, then carry on. Nobody takes over unless the user raises it.")
    if other and state == "fit":  # Only going back, so there is time, and a pin counts.
        if not run.get("pin") and now - run.get("return_advised", 0) > 1800:
            run.set("return_advised", now)
            return (f"{other['agent']}, the chosen orch, has room again. Hand over at the next clean boundary: "
                    f"the next orch runs on {other['agent']}. {steps} Running workers carry on by themselves.")
    elif other:  # Even a pinned orch: without its provider it cannot stay.
        if now - run.get("usage_advised", 0) < 300:
            return ""
        run.set("usage_advised", now)
        trouble = why[0].upper() + why[1:] if near else f"{pane['agent']} is nearly out of usage"
        return (f"{trouble}, and then you could not hand over at all. Do it "
                f"now: the next orch runs on {other['agent']}. {steps} Running workers carry on by themselves.")
    window = min(config["compact_window"], run.get(f"window.{pane['name']}") or config["compact_window"])
    advice = policy.rotation_advice(pane["tokens"], window, config["rotate_soft"],
                                    config["rotate_hard"], bool(run.get("pin")))
    if advice == "ok":
        run.set("advised", 0)
        return ""
    # Say it once, then again only after the context has clearly grown.
    if advice == "soft" and pane["tokens"] < run.get("advised", 0) + window * 0.1:
        return ""
    run.set("advised", pane["tokens"])
    used = f"Your context is at {pane['tokens'] // 1000}k of {window // 1000}k."
    if advice == "hard":
        return f"{used} Rotate now, before it is compacted. {steps} Running workers carry on by themselves."
    return (f"{used} The grid: {handover.situation(run)} Decide: if you are at a clean boundary, rotate now. {steps} If you are holding reasoning that would "
            "not survive a handoff, finish that first. To stay on purpose, run `orch pin \"reason\"`.")


def refuse_tool(why: str) -> dict:
    return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny", "permissionDecisionReason": why}}


def on_tool(run: Run, pane: dict, data: dict):
    """A worker wants helpers of its own, or starts something heavy. Fine, unless usage or memory is already tight."""
    if pane["role"] != "worker":
        return None
    if data.get("tool_name") == "Bash":
        asked = data.get("tool_input")
        program = room.heavy(str(asked.get("command") or "")) if isinstance(asked, dict) else ""
        if not program:
            return None
        if room.has(run, pane["name"]):
            suite = room.alone(str(asked.get("command") or ""))
            why = suite and room.turn(run.config, str(run.dir / pane["name"]), suite)
            return refuse_tool(f"Not started yet, by rule: {why} Nothing in this command was run. Do something else, "
                               'then run it again, or: orch wait "my turn" --time 5m') if why else None
        return refuse_tool(f"Not started, by rule: {program} can take enough memory to freeze this machine. Nothing in this command was run. Set "
                           f"memory aside first, with your own estimate in MB: orch room 700 \"{program}\" --time 20m. Then run it again, and give "
                           "it back with: orch room --done")
    allowed, why = policy.worker_limit(4, run.usage("claude"), time.time())
    if allowed <= 1:
        why = f"usage is tight ({why})"
    elif run.get("capacity", {}).get("slots", 1) < 1:
        why = "memory is tight"
    else:
        return None
    return refuse_tool(f"No helpers right now: {why}. Do this part yourself.")


def on_stop_failure(run: Run, pane: dict, data: dict):
    error = str(data.get("error") or "unknown")
    failures, now = pane["failures"] + 1, time.time()
    if "auth" in error:
        run.sign_out(pane, panes.login_saved("claude"))
        return
    refused = refusal.last(pane, str(data.get("last_assistant_message") or "")) if "invalid" in error or error == "unknown" else None
    if refused:
        refusal.moved(run, pane)
        refusal.ended(run, pane, refused)
        return
    if any(word in error for word in NEEDS_PERSON):
        run.set_pane(pane["name"], status="attention", detail=error, failures=failures, seen=now)
        run.need(pane["name"], f"{pane['name']} stopped: {error}. {str(data.get('error_details') or '')[:200]} "
                               "Tell the agent you talk to what you want done.")
        return
    retry = now + policy.backoff(failures)
    if "rate" in error or "limit" in error:
        reset = policy.full_until(run.usage("claude"), now)
        retry = reset + 60 if reset else max(retry, now + 300)
        if reset or failures >= 4:
            run.set("cut_off.claude", retry if reset else now + 3600)
    run.set_pane(pane["name"], status="stalled", detail=error, failures=failures, retry_at=retry, seen=now)
    run.log("stall", f"{pane['name']}: {error}, retrying in {int(retry - now)}s")


def on_notification(run: Run, pane: dict, data: dict):
    kind = str(data.get("notification_type") or "")
    if "permission" not in kind and "elicitation" not in kind:
        return
    run.set_pane(pane["name"], status="attention", detail=str(data.get("message") or kind)[:300], seen=time.time())
    if pane["role"] == "worker":
        run.send("orch", "supervisor", f"{pane['name']} (T{pane['task']}) is waiting for a person: {data.get('message')}. "
                                       "Only the user can answer it. Keep other work moving, and tell them if it matters.")
    run.need(pane["name"], f"{pane['name']} is waiting for you: {data.get('message') or kind}. Only you answer that, on its "
                           "own screen. Ask the agent you talk to if you cannot get there. Last resort: cortex orch attach")


def on_pre_compact(run: Run, pane: dict, _data: dict):
    if pane["role"] == "orch":
        run.log("compact", pane["name"])
        return (f"This session orchestrates a run whose state is on disk in {run.dir}. Keep: decisions and their reasons, "
                "judgements about each task's quality, open risks, and the plan. Drop: file contents, logs and board listings.")


HOOKS = {
    "SessionStart": on_session_start, "UserPromptSubmit": on_prompt, "Stop": on_stop,
    "PreToolUse": on_tool, "StopFailure": on_stop_failure, "Notification": on_notification, "PreCompact": on_pre_compact,
}


FOR_PEOPLE = ("start", "status", "digest", "attach", "spend", "ledger", "load", "say", "decide", "files", "capacity", "limit", "stop", "resume", "boot", "patrol", "list", "t3")


# -- the view in T3 Code ----------------------------------------------------
def cmd_t3(args) -> None:
    import t3
    if args.step and os.environ.get("CORTEX_ORCH_PANE"):
        raise Refused("T3 Code's settings are the user's to change: a pane of a run may not.")
    try:
        done = t3.setup(args.step, args.yes)
    except t3.Stop as exc:
        raise Refused(str(exc)) from exc
    if not done:
        raise SystemExit(1)


# -- command line ----------------------------------------------------------
def spoken(sub) -> None:
    """For what somebody may say in the user's name."""
    sub.add_argument("--contact", action="store_true", help="you speak for the user and are not them (an agent's shell is told so anyway)")
    sub.add_argument("--said", metavar="WORDS", help="the user's own words: a contact quotes them to loosen a limit or to answer "
                     f"for them on {', '.join(decisions.HELD)}")


def typed_in_t3(sub) -> None:
    """For T3's own agent, which passes on what the user typed in a thread."""
    sub.add_argument("--from", dest="source", choices=("t3",), help=argparse.SUPPRESS)
    sub.add_argument("--stdin", action="store_true", help=argparse.SUPPRESS)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="orch", description=__doc__)
    parser.set_defaults(run=None)
    commands = parser.add_subparsers(dest="command", metavar="command")

    inside = []

    def command(name: str, action, text: str | None = None):
        # Only what a person needs is listed. The rest is one line at the end.
        person = name in FOR_PEOPLE
        made = commands.add_parser(name, description=text, **({"help": text} if person else {}))
        if text and not person:
            inside.append(name)
        made.set_defaults(action=action)
        return made

    def with_run(made):
        made.add_argument("run", nargs="?", help="run name (default: the current one)")
        return made

    sub = command("start", cmd_start, 'start a job: start "goal"')
    sub.add_argument("goal", nargs="*")
    sub.add_argument("--file", help="read the goal from a file")
    sub.add_argument("--compare", action="store_true",
                     help="both vendors answer separately, then attack, defend and judge; you get one defended answer")
    sub.add_argument("--one-vendor", action="store_true", help="go ahead even if only one vendor is available")
    sub.add_argument("--size", choices=policy.SIZES, help="most workers at once: 2, 6 (default) or 10")
    sub.add_argument("--max", type=int, choices=range(1, 17), metavar="N", help="exact worker cap, 1-16")
    sub.add_argument("--orch", metavar="POOL", help="who runs the job: opus (default), astra, or fable")
    sub.add_argument("--use", action="append", default=[], metavar="POOL", help="turn on a pool that is off, such as fable")
    sub.add_argument("--model", help="another model for the orch itself")
    sub.add_argument("--effort", help="reasoning effort for the orch itself")
    sub.add_argument("--long", action="store_true", help="keep one orch and compact it, instead of rotating")
    sub.add_argument("--cwd", help="folder to work in (default: here)")
    sub.add_argument("--trust", action="append", default=[], metavar="PATH",
                     help="a folder outside this one whose trust questions the orch may answer (repeatable)")
    sub.add_argument("--attach", action="store_true", help="open it right away")
    typed_in_t3(sub)
    sub.add_argument("--limit", action="append", default=[], metavar="POOL=N[/STOP]",
                     help="spending limit: sonnet=2.5M (weighted tokens), astra=40/50 (credits, stop line)")
    with_run(command("status", cmd_status, "show a run"))
    with_run(command("attach", cmd_attach, "open a run in tmux"))
    sub = with_run(command("digest", cmd_digest, "what changed since you last asked"))
    sub.add_argument("--wait", metavar="TIME", help="stay silent until something changes, like 30m")
    sub = with_run(command("spend", cmd_spend, "tokens a run used, by role, model and kind of work"))
    sub.add_argument("--json", action="store_true", help="the same as data")
    sub.add_argument("--contact-session", metavar="ID", help="count this session as the contact, for an older run")
    sub = command("ledger", cmd_ledger, "one row per task over all runs: model, cost, change, findings")
    sub.add_argument("run", nargs="?", help="only this run (default: every run)")
    sub.add_argument("--json", action="store_true", help="every field, as data")
    sub.add_argument("--moments", action="store_true", help="instead: pick steps worth judging, as data")
    sub.add_argument("--seed", type=int, default=ledger.SEED, help="seed of the random part of --moments")
    sub.add_argument("--exclude", action="append", default=[], metavar="RUN",
                     help="leave a run out of --moments; 'active' leaves out every active run (repeatable)")
    sub = with_run(command("load", cmd_load, "were we too hard on the machine? memory over time, and who took it"))
    sub.add_argument("--hours", type=float, default=24, help="how far back (default 24)")
    sub = command("say", cmd_say, 'talk to the orch: say "..." (or to a worker: say T3 "...")')
    sub.add_argument("to")
    sub.add_argument("text", nargs="*")
    sub.add_argument("--now", action="store_true", help="type it into the worker's pane at once, even mid-turn")
    sub.add_argument("--run", help="run name, when several are open")
    typed_in_t3(sub)
    sub = command("decide", cmd_decide, 'answer Q1, take the advice (no text; or: decide all), settle a split, or overturn a choice: decide Q1 "..."')
    spoken(sub)
    sub.add_argument("debate")
    sub.add_argument("decision", nargs="*")
    sub.add_argument("--run", help="run name, when several are open")
    sub.add_argument("--change", action="store_true", help="replace an answer that was given in T3")
    sub.add_argument("--from", dest="source", choices=("t3",), help=argparse.SUPPRESS)
    sub.add_argument("--stdin", action="store_true", help=argparse.SUPPRESS)
    typed_in_t3(with_run(command("stop", cmd_stop, "stop a run; it can be resumed")))
    with_run(command("resume", cmd_resume, "continue a stopped or interrupted run"))
    command("list", cmd_list, "list all runs")
    sub = command("t3", cmd_t3, "see runs in T3 Code: t3 says if it would work; t3 setup; t3 undo")
    sub.add_argument("step", nargs="?", choices=("setup", "undo"), help="setup shows the change to T3's settings and asks first")
    sub.add_argument("--yes", action="store_true", help="do not ask")

    sub = command("add", cmd_add, "queue a task")
    sub.add_argument("title")
    sub.add_argument("--brief", required=True, help="brief file, or - for stdin")
    sub.add_argument("--pool", help="default: sonnet or sol, whichever provider has more usage left")
    sub.add_argument("--or", dest="alternates", help="pools that may stand in, separated by commas")
    sub.add_argument("--work", choices=policy.WORK_KINDS, help="kind of work when the default does not fit")
    sub.add_argument("--why", help="with a thinking pool: what it has to decide")
    sub.add_argument("--hard", action="store_true", help="let a thinking pool write code: a doing model failed, or the user asked")
    sub.add_argument("--claim", metavar="NAMES", help="files, folders or labels nobody else may work on meanwhile: src/api,full-tests")
    sub.add_argument("--check", metavar="POOL", help="when it is done, a fresh reviewer from this pool checks it and you get the verdict. auto: the other vendor")
    sub.add_argument("--test", metavar="COMMAND", help="code runs this in the task's folder once it is reported done, and tells you how it went")
    sub.add_argument("--test-time", metavar="TIME", help="its time limit (default 10m)")
    sub.add_argument("--after", help="tasks that must be accepted, or questions that must be answered, first: T1,Q2")
    sub.add_argument("--worktree", action="store_true", help="private git checkout; use for parallel edits")
    sub.add_argument("--from-commit", action="store_true", help="with --worktree: the task does not need uncommitted changes")
    sub.add_argument("--base", help="with --worktree: start from this branch or commit")
    sub.add_argument("--next", metavar="TIME", help="first progress due after this long, like 45m")
    sub.add_argument("--out", metavar="PATH", help="where a deliverable goes, if it is not a project change")
    sub.add_argument("--cwd")
    sub.add_argument("--model")
    sub.add_argument("--effort")
    sub.add_argument("--tools", metavar="NAMES", help="more tools for a Claude worker, like WebSearch,Agent; full: everything, MCP servers too")
    sub = command("edit", cmd_edit, "change queued work or update a test command")
    sub.add_argument("task")
    sub.add_argument("--brief", help="new brief file, or - for stdin (only before the task starts)")
    sub.add_argument("--after", help="replace prerequisites, or clear them with none")
    sub.add_argument("--pool", help="choose the pool for this task")
    sub.add_argument("--or", dest="alternates", help="replace standby pools, or clear them with none")
    sub.add_argument("--title", help="new task title")
    sub.add_argument("--claim", help="replace requested claims, or pass an empty string to clear them")
    sub.add_argument("--why", help="with a thinking pool: what it has to decide")
    sub.add_argument("--hard", action="store_true", help="allow a thinking pool to take a worktree task")
    sub.add_argument("--first", action="store_true", help="put this task ahead of other queued work")
    sub.add_argument("--tools", metavar="NAMES", help="replace the tools added for this task; an empty string takes them away")
    test = sub.add_mutually_exclusive_group()
    test.add_argument("--test", metavar="COMMAND", help="replace the command run after the task reports done")
    test.add_argument("--no-test", action="store_true", help="remove the test command")
    sub.add_argument("--test-time", metavar="TIME", help="its time limit (default 10m)")
    command("board", cmd_board, "show panes and tasks")
    command("look", cmd_look, "see a worker's screen").add_argument("pane", help="T3 or w3")
    command("trust", cmd_trust, "let a worker start in this run's own project").add_argument("pane", help="T3 or w3")
    sub = command("keys", cmd_keys, 'press keys in a worker: keys T3 Down Enter --expect "words on its screen"')
    sub.add_argument("pane", help="T3 or w3")
    sub.add_argument("keys", nargs="+")
    sub.add_argument("--expect", required=True, help="words that must still be on its screen")
    command("brief", cmd_brief, "goal, board and handoff if available")
    command("show", cmd_show, "one task in full").add_argument("task")
    sub = command("accept", cmd_accept, "accept reviewed work, or hand in work done outside the run")
    sub.add_argument("task")
    sub.add_argument("--done-outside", metavar="REPORT", help="file this report for work done outside; it goes to review")
    sub.add_argument("--commit", metavar="SHA", help="with --done-outside: the commit that holds it")
    command("tests", cmd_tests, "how the tests of a task went, and whether that still holds").add_argument("task")
    command("merge", cmd_merge, "bring an accepted worktree into the normal checkout").add_argument("task")
    sub = command("files", cmd_files, "every file the tasks made, with full paths")
    sub.add_argument("task", nargs="?")
    sub.add_argument("--run", help="run name, when several are open")
    sub = command("revise", cmd_revise, "send work back with feedback")
    sub.add_argument("task")
    sub.add_argument("feedback", nargs="*")
    sub.add_argument("--file")
    sub.add_argument("--tools", metavar="NAMES", help="more tools for this task from now on, or full")
    sub = command("move", cmd_move, "move queued, declined or refused work to another pool")
    sub.add_argument("task")
    sub.add_argument("--pool", required=True)
    sub.add_argument("--or", dest="alternates", help="pools that may stand in, separated by commas")
    sub.add_argument("--why", help="with a thinking pool: what it has to decide")
    sub.add_argument("--hard", action="store_true", help="allow a thinking pool to take a worktree task")
    sub.add_argument("--tools", metavar="NAMES", help="more tools for this task from now on, or full")
    sub = command("cancel", cmd_cancel, "drop a task")
    sub.add_argument("task")
    sub.add_argument("--for", dest="replacement", metavar="TASK", help="move dependents to this replacement task")
    sub = command("park", cmd_park, "pause a task: it hands off and its pane closes")
    sub.add_argument("task")
    sub.add_argument("why", nargs="*")
    sub.add_argument("--until", metavar="WHEN", help="when it comes back: 2h, T5 (once accepted) or room (when the machine is calm). Default: before its cache runs out")
    sub = command("wake", cmd_wake, "bring parked work back")
    sub.add_argument("task")
    sub.add_argument("note", nargs="*")
    sub = command("room", cmd_room, 'a worker sets memory aside before something heavy: room 700 "headless browser"')
    sub.add_argument("mb", nargs="?", type=int)
    sub.add_argument("what", nargs="*")
    sub.add_argument("--time", default="20m", help="reservation time without --run, like 20m (2h at most)")
    sub.add_argument("--done", action="store_true", help="give it back")
    sub.add_argument("--run", dest="run_command", metavar="COMMAND", help="run a shell command with the memory set aside")
    sub = command("claim", cmd_claim, "a worker takes files, folders or labels for itself, or queues for them")
    sub.add_argument("names", nargs="+")
    sub.add_argument("--why", help="what you need it for")
    sub.add_argument("--run", dest="run_command", metavar="COMMAND", help="run a shell command with the claim")
    sub.add_argument("--wait", metavar="TIME", help="wait for the claim before running, like 10m")
    sub = command("release", cmd_release, "give claims back before the task is over")
    sub.add_argument("names", nargs="*", help="default: all of them")
    sub.add_argument("-m", "--message", help="what the next one should know")
    sub.add_argument("--of", metavar="TASK", help="for the orch: take them from this task")
    command("claims", cmd_claims, "who holds what, and who waits for it")
    command("capacity", cmd_capacity, "memory and usage left, and how many more panes fit")
    sub = command("check", cmd_check, "have one fresh reviewer check a task or document")
    sub.add_argument("subject", help="T3, or a file")
    sub.add_argument("--focus", help="what to check it against")
    sub.add_argument("--pool", help="who checks (default: the other vendor)")
    sub = command("debate", cmd_debate, "attack, defend and judge a task, a document, or two rival answers")
    sub.add_argument("subject", nargs="+", help="T3, a file, or two answers: T1 T2")
    sub.add_argument("--focus", help="what to argue about")
    sub.add_argument("--rounds", type=int, default=1)
    command("rotate", cmd_rotate, "hand over to a fresh orch").add_argument("--handoff", required=True)
    sub = command("ack", cmd_ack, 'take over as the new orch: ack --open "T2 T5" --next "..."')
    sub.add_argument("--open", nargs="+", help="every task still open, or none")
    sub.add_argument("--next", nargs="+", help="what you will do first, and why")
    command("retire", cmd_retire, "close the old orch, once you have taken over")
    pace = command("pace", cmd_pace, "how often you are checked in with: pace 30m; or use a week up: --use-up claude --until reset")
    pace.add_argument("every", nargs="?")
    pace.add_argument("--use-up", choices=("claude", "codex"), dest="use_up")
    pace.add_argument("--until", choices=("reset",))
    pace.add_argument("--off", action="store_true")
    pace.add_argument("--said")
    pace.add_argument("--contact", action="store_true")
    pace.add_argument("--answer")
    command("patrol", cmd_patrol, "check that every open run is being driven, and revive what is not (safe for cron)")
    command("_patrol", cmd__patrol)
    command("boot", cmd_boot, "for a start-up script: bring back runs that were open when the machine went down")
    command("_watch", cmd__watch)
    sub = command("pin", cmd_pin, "stay long-lived instead of rotating")
    sub.add_argument("reason", nargs="*")
    sub.add_argument("--off", action="store_true")
    command("scale", cmd_scale, "change how many work at once: scale 8, or one pool: scale opus=4").add_argument("limits", nargs="+")
    sub = command("limit", cmd_limit, "spending limits per pool: limit astra=40 sonnet=2.5M, or alone to see them")
    sub.add_argument("specs", nargs="*", metavar="POOL=N[/STOP]|POOL=off")
    sub.add_argument("--run", help="run name, when several are open")
    sub.add_argument("--by", choices=("user",), help="the goal names this limit, so it is the user's")
    sub.add_argument("--answer", metavar="Qn", help="the user's answer to a spending question, to loosen their limit")
    sub.add_argument("--standing", action="store_true",
                     help="the user's standing yes: the lead may raise these up to it: --standing sonnet=50M opus=any (or =off)")
    sub.add_argument("--until", metavar="YYYY-MM-DD", help="with --standing: when it ends (default: with the run)")
    spoken(sub)
    command("pause", cmd_pause, "stop starting new work").add_argument("--off", action="store_true")
    for name, action, text, what in (("ask", cmd_ask, "put a choice to the user, with options and a recommendation", "question"),
                                     ("settle", cmd_settle, "decide something yourself and record it, or record the user's answer", "what")):
        sub = command(name, action, text)
        sub.add_argument(what, nargs="*")
        sub.add_argument("--option", action="append", default=[], metavar='"NAME: for, against, limits"', help="give at least two")
        sub.add_argument("--pick", help="the option you recommend, or choose")
        sub.add_argument("--why", help="what decides it")
        sub.add_argument("--undo", help="how to go back later, and what that costs")
        if name == "ask":
            sub.add_argument("--only-you", metavar="WHY", help="why only the user can decide it")
            sub.add_argument("--kind", help=f"one of: {', '.join(decisions.KINDS)}")
            sub.add_argument("--blocks", metavar="TASKS", help="queued or parked tasks that must wait for it: T4,T6")
            sub.add_argument("--name", help=f"a short name for it, at most {decisions.NAME_MOST} characters")
            sub.add_argument("--group", help="what related questions share, such as Release")
            sub.add_argument("--free-text", metavar="WHAT", help="ask for an answer in words: what a useful one contains")
            sub.add_argument("--secret", action="store_true", help="the answer is a key or password: it is kept in a private file")
            sub.add_argument("--folder", metavar="PATH", help="kind trust: exactly the folder to trust")
            sub.add_argument("--amount", metavar="WHAT", help='kind spending: exactly the amount, as "20 EUR, once, for ..."')
            # `args.action` is the command's own function.
            sub.add_argument("--action", dest="deed", metavar="WHAT", help="kind permission, publishing, deleting, access: what is allowed, naming the thing")
            sub.add_argument("--not-included", metavar="WHAT", help="what the yes does not cover")
            sub.add_argument("--used-by", metavar="WHO", help="who uses now what would be closed, blocked or removed, and how you know")
            sub.add_argument("--command", dest="runs", metavar="LINE", help="the one command the yes lets `orch do` run, once; "
                             "{Q} in it becomes the question's number")
        else:
            sub.add_argument("--how", help="how it was settled: a test, a source, D3")
            sub.add_argument("--touches", metavar="TASKS,PATHS", help="scope, such as T4,src/x.py (empty clears it)")
            sub.add_argument("--by", choices=("user", "moot"), help="user: they answered. moot: it no longer needs them")
            sub.add_argument("--said", metavar="WORDS", help="with --by user: their exact words")
    sub = command("do", cmd_do, "run, once, the command the user allowed on a card")
    sub.add_argument("key", metavar="Q3")
    sub = command("did", cmd_did, "what became of something the user allowed")
    sub.add_argument("key", metavar="Q3")
    sub.add_argument("result", nargs="*")
    sub.add_argument("--blocked", metavar="WHY", help="it could not be done: the user is told")
    sub = command("finish", cmd_finish, "the goal is met")
    sub.add_argument("summary", nargs="*")
    sub.add_argument("--force", action="store_true")
    sub.add_argument("--no-question", action="store_true", help="you have nothing left to ask or offer the user")
    sub.add_argument("--remembered", metavar="TEXT", help="what you stored of the lessons shown, or why nothing")
    sub = command("report", cmd_report, "a worker's result")
    sub.add_argument("outcome", choices=("done", "blocked", "failed", "parked", "declined"))
    sub.add_argument("--until", metavar="WHEN", help="with parked: wake after 2h, once T5 is accepted, when there is room, or with `claim` when what you asked for is yours")
    sub.add_argument("-m", "--message", help="one-line summary")
    sub.add_argument("--file", help="full report, or - for stdin")
    sub.add_argument("--data", help="JSON result, for debate roles")
    sub.add_argument("--made", action="append", default=[], metavar="PATH", help="a file this task delivered")
    sub = command("progress", cmd_progress, "a worker's note on where its task stands")
    sub.add_argument("text", nargs="*")
    sub.add_argument("--next", metavar="TIME", help="next word due after this long, like 20m")
    sub.add_argument("--found", action="append", default=[], metavar="TEXT",
                     help="something that took effort to learn, kept whole in findings.md")
    sub = command("wait", cmd_wait, "a worker pauses briefly, keeping its pane")
    sub.add_argument("what", nargs="*")
    sub.add_argument("--time", default="10m", help="like 10m")
    sub.add_argument("--run", dest="held", metavar="COMMAND", help="a command to watch: you are woken with how it ended")
    command("inbox", cmd_inbox, "read new messages")

    command("_supervise", cmd_supervise)
    command("_exited", cmd_exited).add_argument("code", type=int)
    command("_status", cmd_status_line)
    command("_hook", cmd_hook)
    sub = command("_notify", cmd_notify)
    sub.add_argument("pane")
    sub.add_argument("payload")
    parser.epilog = f"The orch and its workers also use: {', '.join(inside)}. Each has its own --help."
    return parser


def main() -> int:
    parser = build_parser()
    args, rest = parser.parse_known_args()
    if rest:  # Before Python 3.13 the words of `decide` that follow an option are left over.
        if args.command != "decide" or any(word.startswith("-") for word in rest):
            parser.error(f"unrecognized arguments: {' '.join(rest)}")
        args.decision += rest
    if not args.command:
        parser.print_help()
        return 0
    try:
        result = args.action(args)
    except Refused as exc:
        print(exc, file=sys.stderr)
        return 1
    note_contact(args)
    return result if isinstance(result, int) else 0


if __name__ == "__main__":
    raise SystemExit(main())
