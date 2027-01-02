"""tmux and agent CLI plumbing: start panes, read screens, ring doorbells."""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import time
import uuid
from datetime import datetime
from pathlib import Path

import claims
import room
from store import Run, write_atomic

# Variables that tie a process to the agent session that launched it. A pane
# must be its own session, so these never reach it. Sign-in settings are kept.
SESSION_ENV = re.compile(
    r"^(CLAUDECODE|CLAUDE_PID|CLAUDE_EFFORT|CLAUDE_AGENT_SDK_VERSION"
    r"|CLAUDE_CODE_(SESSION\w*|MESSAGING\w*|CHILD\w*|ENTRYPOINT|EXECPATH|SSE_PORT|STARTER\w*|SAFE_MODE|SIMPLE)"
    r"|CODEX_THREAD_ID|CODEX_SANDBOX\w*|CORTEX_ORCH_(RUN|PANE)|TMUX|TMUX_PANE)$"
)
ALWAYS_UNSET = (
    "CLAUDECODE", "CLAUDE_PID", "CLAUDE_EFFORT", "CLAUDE_CODE_SESSION_ID", "CLAUDE_CODE_CHILD_SESSION",
    "CLAUDE_CODE_MESSAGING_SOCKET", "CLAUDE_CODE_MESSAGING_TOKEN", "CLAUDE_CODE_ENTRYPOINT",
)
HOOK_EVENTS = (
    "SessionStart", "UserPromptSubmit", "Stop", "StopFailure", "Notification", "PreCompact",
)
# Tools that would open a dialog nobody is watching.
NO_DIALOGS = ["AskUserQuestion", "EnterPlanMode"]
# The run has one schedule, the patrol. A pane with its own would outlive a handover.
NO_SCHEDULES = ["CronCreate", "ScheduleWakeup", "RemoteTrigger"]
BELL = "[orch]"
WARM_LINE = f"{BELL} Nothing to do: this only keeps your session cached. Answer with one word and run nothing."
PASTED = re.compile(r"\[Pasted Content [\d,]+ chars\]", re.IGNORECASE)


# -- tmux ------------------------------------------------------------------
NO_TMUX = "tmux is not installed. Install it with your package manager, then try again."


def tmux_command() -> list[str]:
    socket = os.environ.get("CORTEX_ORCH_TMUX_SOCKET")
    return ["tmux", *(["-L", socket] if socket else [])]


def tmux(*args: str) -> tuple[bool, str]:
    # A server we start keeps its client's environment, so a binding would reach every later shell.
    env = {key: value for key, value in os.environ.items() if key not in ("CORTEX_ORCH_RUN", "CORTEX_ORCH_PANE")}
    try:
        result = subprocess.run([*tmux_command(), *args], text=True, capture_output=True, timeout=20, env=env)
    except subprocess.TimeoutExpired:
        return False, "tmux did not answer"
    except FileNotFoundError:  # A rebuilt container can come back without it.
        return False, NO_TMUX
    return result.returncode == 0, (result.stdout if result.returncode == 0 else result.stderr).rstrip("\n")


def session_exists(run: Run) -> bool:
    return tmux("has-session", "-t", f"={run.config['session']}")[0]


def session_gone(run: Run) -> bool:
    """tmux itself says so. Not the same as no answer, which a busy machine gives too."""
    there, said = tmux("has-session", "-t", f"={run.config['session']}")
    return not there and any(words in said for words in ("can't find session", "no server running", "error connecting"))


def set_up(run: Run) -> None:
    """Make the session pleasant to use. Set on this session only, never on the user's own tmux."""
    session = f"={run.config['session']}"
    for name, value in (
        ("mouse", "on"), ("history-limit", "50000"), ("status-interval", "5"),
        ("status-left-length", "50"), ("status-right-length", "110"),
        ("status-left", f" {run.name} | "),
        ("status-right", " #{@orch_note} | scroll or drag: mouse | zoom: C-b z | leave: C-b d "),
    ):
        tmux("set-option", "-t", f"{session}:", name, value)  # Options need the colon after an exact name.
    # Orch first, workers second; the control board stays out of the way at the end.
    tmux("move-window", "-s", f"{session}:board", "-t", f"{session}:9")


def note(run: Run, text: str) -> None:
    tmux("set-option", "-t", f"={run.config['session']}:", "@orch_note", text.replace("#", "")[:70])


def watched(run: Run) -> bool:
    """Whether a person has this session open."""
    return bool(tmux("list-clients", "-t", f"={run.config['session']}")[1].strip())


def pane_states(run: Run) -> dict[str, bool] | None:
    """{pane_id: is_dead} for this session, or None when tmux did not answer."""
    done, out = tmux("list-panes", "-s", "-t", f"={run.config['session']}", "-F", "#{pane_id} #{pane_dead}")
    if not done:
        return None
    return {line.split()[0]: line.split()[1] == "1" for line in out.splitlines() if line.strip()}


def pane_pids(run: Run) -> dict[str, int]:
    _, out = tmux("list-panes", "-s", "-t", f"={run.config['session']}", "-F", "#{pane_id} #{pane_pid}")
    return {line.split()[0]: int(line.split()[1]) for line in out.splitlines() if len(line.split()) == 2}


def capture(pane_id: str, colours: bool = False) -> list[str]:
    done, out = tmux("capture-pane", "-p", *(["-e"] if colours else []), "-t", pane_id)
    return [line.rstrip() for line in out.splitlines()] if done else []


def kill(pane_id: str) -> None:
    tmux("kill-pane", "-t", pane_id)


def place(run: Run, window: str, command: str, cwd: str, label: str) -> str:
    """Open a pane in the named window, making the window if needed. Returns the pane id."""
    session = run.config["session"]
    _, listing = tmux("list-windows", "-t", f"={session}", "-F", "#{window_name} #{window_id}")
    windows = dict(line.rsplit(" ", 1) for line in listing.splitlines() if " " in line)
    done, pane_id = False, ""
    if window in windows:
        tmux("select-layout", "-t", windows[window], "tiled")
        done, pane_id = tmux(
            "split-window", "-d", "-t", windows[window], "-c", cwd, "-P", "-F", "#{pane_id}", command
        )
        if not done:  # No room left: carry on in a second window, and only ever that one.
            window += "+"
            if window in windows:
                done, pane_id = tmux(
                    "split-window", "-d", "-t", windows[window], "-c", cwd, "-P", "-F", "#{pane_id}", command
                )
    if not done:
        done, pane_id = tmux(
            "new-window", "-d", "-t", f"={session}:", "-n", window, "-c", cwd, "-P", "-F", "#{pane_id}", command
        )
    if not done:
        raise RuntimeError(f"tmux could not open a pane: {pane_id}")
    for option in (("remain-on-exit", "on"), ("automatic-rename", "off"), ("allow-rename", "off"),
                   ("pane-border-status", "top"), ("pane-border-format", " #{@orch_label} ")):
        tmux("set-option", "-w", "-t", pane_id, *option)
    tmux("set-option", "-p", "-t", pane_id, "@orch_label", label)
    # The orch and, while it changes over, the next one: old left, new right.
    tmux("select-layout", "-t", pane_id, "even-horizontal" if window == "orch" else "tiled")
    return pane_id


def tidy_windows(run: Run) -> list[str]:
    """Every pane in the window it belongs to. The orch window holds the lead and its successor, nothing else.

    A pane the engine did not open may be the user's, so it is moved aside and never closed.
    """
    session, moved = run.config["session"], []
    done, out = tmux("list-panes", "-s", "-t", f"={session}", "-F", "#{pane_id} #{window_id} #{window_name}")
    if not done:
        return []
    known = {pane["pane_id"]: pane for pane in run.panes() if pane["pane_id"]}
    for line in out.splitlines():
        ident, _, name = line.split(" ", 2)
        pane, home = known.get(ident), name.rstrip("+")
        if pane:
            belongs = "orch" if pane["role"] == "orch" else "workers"
        else:
            belongs = "other" if home in ("orch", "workers") else home
        if home == belongs:
            continue
        _, listing = tmux("list-windows", "-t", f"={session}", "-F", "#{window_name} #{window_id}")
        windows = dict(row.rsplit(" ", 1) for row in listing.splitlines() if " " in row)
        if belongs in windows:
            done, _ = tmux("join-pane", "-d", "-s", ident, "-t", windows[belongs])
        else:
            done, _ = tmux("break-pane", "-d", "-s", ident, "-n", belongs, "-t", f"={session}:")
        if done:
            for option in (("automatic-rename", "off"), ("allow-rename", "off")):
                tmux("set-option", "-w", "-t", ident, *option)
            for where in (ident, *([windows[name]] if name in windows else [])):
                tmux("select-layout", "-t", where, "even-horizontal" if where != ident and home == "orch" or belongs == "orch" else "tiled")
            moved.append(f"moved {pane['name'] if pane else 'a pane of yours'} from {name} to {belongs}")
    return moved


def find_lost(run: Run, name: str) -> str | None:
    """A pane that was opened just before a crash, so its id was never written down."""
    _, out = tmux("list-panes", "-s", "-t", f"={run.config['session']}", "-F", "#{pane_id} #{pane_start_command}")
    script = str(run.dir / "panes" / name / "launch.sh")
    return next((line.split()[0] for line in out.splitlines() if script in line), None)


# -- reading the screen ----------------------------------------------------
ANSI = re.compile(r"\x1b\[[0-9;:]*m")
DIM = re.compile(r"\x1b\[(?:[0-9;]*;)?2(?:;[0-9;]*)?m")


def composer(lines: list[str]) -> str | None:
    """Text waiting in the prompt box, or None when no prompt box is on screen.

    Dialogs also draw a pointer beside the selected option, so a prompt only
    counts when it is recognisably the input box. If in doubt this says None,
    and nothing gets typed.
    """
    box = composer_box(lines)
    return box[0] if box else None


def composer_box(lines: list[str]) -> list[str] | None:
    """The visible prompt and its continuation, for comparing two reads of a paste."""
    plain = [ANSI.sub("", line) for line in lines]
    for index in range(len(plain) - 1, -1, -1):
        text = plain[index].strip()
        if text.startswith("❯") and (below := framed(plain, index)) is not None:
            if re.match(r"❯\s*\d+\.", text):  # A choice of a dialog, not words in the box.
                return None
            rest = plain[index + 1:]
            # A choice further down means this is an older box, left above a dialog.
            if any(line.strip().startswith(("❯", "›")) for line in plain[below:]):
                return None
            # Joined, since a narrow pane wraps the words.
            if re.search(r"enter to (?:confirm|select)", " ".join(line.strip() for line in rest), re.I):
                return None
        elif text.startswith("›") and not re.match(r"› ?\d+\.", text):
            rest = plain[index + 1:]
            if any(re.search(r"press enter|esc to cancel", line, re.I) for line in rest):
                return None
        else:
            continue
        if any(re.search(r"enter to confirm|enter to select", line, re.I) for line in rest):
            return None
        typed = text[1:].strip()
        # Dim text is a placeholder the CLI drew, not something a person typed.
        return ["" if typed and DIM.search(lines[index]) else typed, *rest]
    return None


def offer(lines: list[str]) -> bool:
    """Whether Claude Code's own offer to set up auto mode is open. Nobody waits for an answer to it, and it stops all mail."""
    text = " ".join(" ".join(ANSI.sub("", line) for line in lines[-25:]).split())
    return bool(re.search(r"Teach auto mode about your environment\?.*Don't show again.*esc to cancel", text))


def is_rule(line: str) -> bool:
    return set(line.strip()) == {"─"}


def framed(plain: list[str], index: int) -> int | None:
    """Where the screen goes on below Claude's input box, if the prompt on line `index` is in one, else None.

    The box has a rule above the prompt and one below what was typed. In a narrow pane the run's title fills the
    upper one, so it need not start with a line: it is then known by ending in one and being as wide as the lower
    rule. A pane made narrower wraps both rules over the same number of lines, until the CLI draws them again.
    """
    top = next((at for at in range(index + 1, len(plain)) if is_rule(plain[at])), None)
    if top is None:
        return None
    end = next((at for at in range(top, len(plain)) if not is_rule(plain[at])), len(plain))
    lower = [line.strip() for line in plain[top:end]]
    pane, width, count = len(lower[0]), sum(map(len, lower)), len(lower)
    if pane < 10 or index < count:
        return None
    upper = [line.rstrip() for line in plain[index - count:index]]
    if count == 1:
        line = upper[0]
        found = line.lstrip().startswith("──") or len(line) == width and line.endswith(" ─")
    else:  # The spaces cut off the ends of the wrapped pieces are put back.
        line = "".join(piece.ljust(pane) for piece in upper)[:width]
        found = len(line) == width and line.startswith("──") and line.endswith("─")
    return end if found else None


def working(pane_id: str) -> bool:
    """Whether the CLI says a turn is under way. The prompt box alone does not tell: it shows during turns too."""
    return any("esc to interrupt" in line for line in capture(pane_id)[-15:])


def paste_text(pane_id: str, text: str) -> bool:
    """Send a bracketed paste without borrowing the user's tmux buffer."""
    name = f"orch-{uuid.uuid4().hex}"
    text = re.sub(r"[\x00-\x09\x0b-\x1f\x7f-\x9f]", "", text.replace("\t", " "))  # Dropped, a tab joins two words.
    try:
        result = subprocess.run([*tmux_command(), "load-buffer", "-b", name, "-"],
                                input=text.encode(), capture_output=True, timeout=20)
    except (OSError, subprocess.TimeoutExpired):
        return False
    if result.returncode:
        return False
    if tmux("paste-buffer", "-d", "-p", "-r", "-b", name, "-t", pane_id)[0]:
        return True
    tmux("delete-buffer", "-b", name)
    return False


def ring(pane_id: str, text: str, before=None) -> str:
    """Ring only at the prompt. `before` is called once something is about to be typed or entered."""
    seen = capture(pane_id, colours=True)
    if offer(seen):
        tmux("send-keys", "-t", pane_id, "Escape")
        time.sleep(0.5)
        seen = capture(pane_id, colours=True)
    waiting = composer(seen)
    if waiting is None:  # Look twice: a screen being redrawn has no prompt either.
        time.sleep(0.7)
        waiting = composer(capture(pane_id, colours=True))
    if waiting is None:
        return "dialog"
    if waiting and not waiting.startswith(BELL):
        return "typing"
    if before:
        before()
    if not waiting:
        tmux("send-keys", "-t", pane_id, "-l", text)
        time.sleep(0.2)
    start = (waiting or text)[:20]
    for _ in range(4):
        tmux("send-keys", "-t", pane_id, "Enter")
        time.sleep(0.3)
        if not (composer(capture(pane_id, colours=True)) or "").startswith(start):
            return "rang"
    return "typing"


def ring_paste(pane_id: str, text: str, previous: list[str] | None = None, before=None) -> tuple[str, list[str] | None]:
    """Paste into an empty box or submit the same box left by our last attempt."""
    box = composer_box(capture(pane_id, colours=True))
    if box is None:
        time.sleep(0.7)
        box = composer_box(capture(pane_id, colours=True))
    if box is None:
        return "dialog", None
    if previous is not None:
        if not box[0]:
            return "empty", None
        if box != previous:
            return "occupied", None
        if before:
            before()
    else:
        if box[0]:
            return "occupied", None
        if before:
            before()
        if not paste_text(pane_id, text):
            return "dialog", None
        time.sleep(0.2)
    start = text.split("\n", 1)[0][:20]
    for _ in range(4):
        tmux("send-keys", "-t", pane_id, "Enter")
        time.sleep(0.3)
        box = composer_box(capture(pane_id, colours=True))
        if not box or not box[0]:
            return "rang", None
        if previous is not None and box != previous:
            return "occupied", None
        if previous is None and not (box[0].startswith(start) or PASTED.fullmatch(box[0])):
            return "occupied", None
        previous = box
    return "typing", previous


# -- dialogs ---------------------------------------------------------------
POINTER = re.compile(r"^\s*[❯›]\s*")
# "every" too: that one is for the user, and must be seen as a trust question so that no keys are sent into it.
TRUST_ASKED = re.compile(r"\btrust (?:this|the|every)\b.*\?", re.I)
FOOTER = re.compile(r"enter to (?:confirm|continue)|^\s*enter continue\b", re.I)  # Codex now leaves out the "to".
CHOICE = r"^\s*[❯›]?\s*(?:\d+\.\s*)?"
TRUST_YES = re.compile(CHOICE + r"(?:Yes, (?:I trust|continue|proceed|allow Codex)|Trust and continue)\b", re.I)
TRUST_OTHER = re.compile(CHOICE + r"(?:No|Back to Agent Command Center|Open restricted|Open existing task|"
                                  r"Keep current directory)\b", re.I)
# A yes to these reaches further than the folder that is checked.
BEYOND = re.compile(r"home (?:folder|directory)|every (?:listed )?worktree|add and trust", re.I)
APPROVAL = re.compile(r"do you want to|would you like to|allow (?:this|once|codex|claude)|yes, (?:and )?(?:allow|proceed|run)", re.I)
KEY = re.compile(r"(?:Up|Down|Left|Right|Enter|Escape|Tab|BTab|Space|BSpace|Home|End|PageUp|PageDown|C-[a-z]|[!-~])")


def trust_folder(lines: list[str]) -> str | None:
    """The folder a trust dialog is asking about, or None when no such dialog is open."""
    plain = [ANSI.sub("", line).rstrip() for line in lines]
    asked = [index for index, line in enumerate(plain) if TRUST_ASKED.search(line)]
    if not asked or not any(FOOTER.search(line) for line in plain[asked[-1]:]):
        return None
    # Claude Code names the folder under the question, Codex just above it.
    for at in [*range(asked[-1] + 1, len(plain)), *reversed(range(max(asked[-1] - 6, 0), asked[-1]))]:
        found = re.match(r"^\W*(?:You are in\s+)?([/~]\S.*)$", plain[at])
        if found:
            return unwrapped(str(Path(found[1].strip()).expanduser()), plain[at + 1:])
    return ""


def unwrapped(path: str, below: list[str]) -> str:
    """The path with the lines a narrow pane wrapped it onto, if there is a folder of that longer name."""
    longest = whole = path
    for line in below:
        if not line.strip() or TRUST_ASKED.search(line):
            break
        whole += line.strip()
        if os.path.isdir(whole):
            longest = whole
    return longest


def beyond(lines: list[str]) -> str:
    """Why only the user may answer the trust question on screen, whatever folder it names. '' if the folder decides."""
    plain = [ANSI.sub("", line).strip() for line in lines]
    asked = [index for index, line in enumerate(plain) if TRUST_ASKED.search(line)]
    # Joined, since a narrow pane wraps the words.
    if asked and BEYOND.search(" ".join(plain[asked[-1]:])):
        return "it asks to trust more than one folder (the home folder, other worktrees or an added folder)"
    return ""


def trust_choices(lines: list[str]) -> tuple[str, int, int] | None:
    """(folder, pointed line, Yes line) of a trust dialog that is open now, or None.

    `trust_folder` only says that the screen talks of one. Before a key is pressed, the question, its own choices and
    its footer have to be the last thing on the screen: an old question left above some other confirmation is not it.
    """
    folder = trust_folder(lines)
    if folder is None or beyond(lines):
        return None
    plain = [ANSI.sub("", line).rstrip() for line in lines]
    asked = max(index for index, line in enumerate(plain) if TRUST_ASKED.search(line))
    foot = max(index for index, line in enumerate(plain) if FOOTER.search(line))
    between = range(asked + 1, foot)
    if foot <= asked or any(char.isalnum() for line in plain[foot + 1:] for char in line):
        return None
    if any(plain[index].rstrip(" │|").endswith("?") for index in between):  # Somebody else's question.
        return None
    at = [index for index in between if POINTER.match(plain[index])]
    yes = [index for index in between if TRUST_YES.match(plain[index])]
    other = [index for index in between if TRUST_OTHER.match(plain[index])]
    if len(at) != 1 or len(yes) != 1 or not other or at[0] not in (*yes, *other):
        return None
    choices = sorted([*yes, *other])
    if not all(plain[index].strip() for index in range(choices[0], choices[-1] + 1)):
        return None
    return folder, at[0], yes[0]


def give_trust(pane_id: str, why_not) -> str:
    """Answer yes to a folder trust dialog. Returns '' when done, else why not. Nothing else is ever confirmed.

    `why_not` says why the orch may not answer for a folder. It is asked again just before the key is pressed.
    """
    lines = capture(pane_id)
    folder = trust_folder(lines)
    if folder is None:
        return "it is not asking whether to trust a folder"
    if why := beyond(lines) or why_not(folder):
        return f"{why}. Only the user can answer"
    for _ in range(6):
        found = trust_choices(capture(pane_id))
        if not found or found[0] != folder:
            return "its screen changed, or has no trust dialog with its own Yes to choose"
        _, at, yes = found
        if at == yes:
            if why := why_not(folder):
                return f"{why}. Only the user can answer"
            tmux("send-keys", "-t", pane_id, "Enter")
            for _ in range(10):
                time.sleep(0.3)
                if trust_folder(capture(pane_id)) is None:
                    return ""
            return "the dialog did not close"
        tmux("send-keys", "-t", pane_id, "Down" if yes > at else "Up")
        time.sleep(0.3)
    return "Yes could not be selected"


def press(pane_id: str, keys: list[str], expect: str) -> str:
    """Send named keys if the screen still shows `expect`. Returns '' when sent, else why not."""
    lines = capture(pane_id, colours=True)
    text = " ".join(" ".join(ANSI.sub("", line) for line in lines).split())
    if " ".join(expect.split()) not in text:
        return f"its screen no longer shows \"{expect}\""
    if trust_folder(lines) is not None:
        return "it asks whether to trust a folder. Use `orch trust` for that"
    box = composer(lines)
    if box is None and APPROVAL.search(text):
        return "it asks for a permission, which only the user can give"
    if box and not box.startswith(BELL):
        return "somebody is typing there"
    for key in keys:
        tmux("send-keys", "-t", pane_id, *(["-l"] if len(key) == 1 else []), key)
        time.sleep(0.15)
    return ""


# -- starting agents -------------------------------------------------------
SHORT_TOOLS = ("Bash", "Read", "Edit", "Write")  # What "short" means.
WEB_TOOLS = ("WebSearch", "WebFetch")
TOOL_FLAGS = ("--tools", "--mcp-config", "--strict-mcp-config")
TOOL_NAME = re.compile(r"[A-Z][A-Za-z]*")
BUILT_IN_SERVERS = ["mcp__easel__chart"]  # An interactive session adds it even under --strict-mcp-config.


def parse_tools(text: str) -> str | list[str]:
    """What `--tools` was given: "full", or names to add."""
    if text == "full":
        return text
    names = [name.strip() for name in text.split(",") if name.strip()]
    if not names or not all(map(TOOL_NAME.fullmatch, names)):
        raise ValueError(f"--tools takes full, or tool names like WebSearch,Agent, not '{text}'. MCP tools come with full.")
    return names


def tool_setting(value: object) -> bool:
    """Whether `claude_tools`, or a pool's `tools`, can be used."""
    return value in ("short", "full") or (isinstance(value, list) and bool(value)
                                          and all(isinstance(name, str) and TOOL_NAME.fullmatch(name) for name in value))


def task_tools(run: Run, task: dict) -> str | list[str]:
    """What this task gets on top of the usual tools. Research, plans, checks and comparisons need the web."""
    extra = run.get(f"tools.{task['num']}") or []
    looks_up = (task["kind"] != "work" or task["work_kind"] in ("find", "plan")
                or task["num"] in (run.get("comparison") or {}).get("answers", []))
    if extra == "full" or not looks_up:
        return extra
    return list(dict.fromkeys([*extra, *WEB_TOOLS]))


def tool_list(config: dict, spec: dict) -> list[str] | None:
    """The built-in tools a Claude pane starts with. None leaves the CLI's tools and MCP servers as they are."""
    base = spec.get("tools") or config.get("claude_tools") or "full"  # A run from before has neither.
    extra = spec.get("add_tools") or []
    own = any(str(arg).split("=")[0] in TOOL_FLAGS for arg in spec.get("args", []))  # The user's flags win.
    if spec["agent"] != "claude" or own or "full" in (base, extra):
        return None
    return list(dict.fromkeys([*(SHORT_TOOLS if base == "short" else base), *extra]))


def skills_folder() -> Path:
    return Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude") / "skills"


def tool_note(tools: list[str], role: str) -> str:
    """A pane cannot see what it was not given, so its prompt says what it has and where skills are."""
    skills = "" if "Skill" in tools else (f"; skills are files, {skills_folder()}/NAME/SKILL.md, to read when the brief, "
                                          "the guide or CLAUDE.md names one or one plainly fits")
    missing = ("give that part to a task with `orch add --tools NAME`" if role == "orch"
               else "report `blocked` naming it")
    return f" Your tools are {', '.join(tools)}{skills}; if the work cannot be done without another tool, {missing}."


def write_settings(run: Run, folder: Path, role: str, tools: list[str] | None = None) -> Path:
    engine = shlex.quote(str(run.dir / "bin" / "orch"))
    settings: dict = {
        "statusLine": {"type": "command", "command": f"{engine} _status"},
        "hooks": {
            event: [{"hooks": [{"type": "command", "command": f"{engine} _hook", "timeout": 30}]}]
            for event in HOOK_EVENTS
        },
        "env": {"CLAUDE_CODE_ENABLE_PROMPT_SUGGESTION": "false"},
        "skillOverrides": {"auto-mode-setup": "off"},  # Its offer opens under an idle prompt, which then takes no mail.
        # File rules for the run folder only. Adding it as a working directory
        # instead would open a trust dialog in every new pane.
        "permissions": {
            "allow": ["Bash(orch:*)", "Bash(rtk orch:*)", "Bash(rtk proxy orch:*)",
                      f"Read(/{run.dir}/**)", f"Edit(/{run.dir}/**)"],
            "deny": [*NO_DIALOGS, *NO_SCHEDULES, *(["Workflow"] if role == "orch" else [])],
        },
    }
    if role != "orch":
        # Workers may start helpers, but each start is checked against usage and memory.
        settings["hooks"]["PreToolUse"] = [
            {"matcher": "Agent|Task|Workflow", "hooks": [{"type": "command", "command": f"{engine} _hook", "timeout": 30}]},
            # Most commands are light, so grep decides whether the engine has to look at all.
            {"matcher": "Bash", "hooks": [{"type": "command", "timeout": 30, "command": f"asked=$(cat); printf '%s' \"$asked\" | grep -qE "
                                           f"{shlex.quote(room.MAYBE)} || exit 0; printf '%s' \"$asked\" | {engine} _hook"}]}]
        settings["remoteControlAtStartup"] = False
    if tools is not None:
        settings["permissions"]["deny"] += BUILT_IN_SERVERS
        if "Skill" not in tools:  # Skills are then read as files, without a question.
            settings["permissions"]["allow"].append(f"Read(/{skills_folder()}/**)")
    path = folder / "settings.json"
    write_atomic(path, json.dumps(settings, indent=2), flush=False)  # Written again at every launch.
    return path


def agent_command(run: Run, folder: Path, name: str, spec: dict, prompt: str, resume: str | None) -> list[str]:
    """The real CLI invocation. A prompt always follows a single-value flag, so it is never swallowed."""
    program = os.environ.get("CORTEX_ORCH_AGENT_CMD") or run.config["programs"][spec["agent"]]
    command = [*shlex.split(program)]
    extra = [str(arg) for arg in spec.get("args", [])]
    if spec["agent"] == "claude":
        tools = tool_list(run.config, spec)
        command += ["--settings", str(write_settings(run, folder, spec["role"], tools))]
        # Always explicit: without it the CLI may open a settings dialog.
        command += ["--autocompact", str(run.config["compact_window"])]
        if tools is not None:  # The `=` form: these flags take several values and would swallow the prompt.
            command += [f"--tools={','.join(tools)}", "--strict-mcp-config", '--mcp-config={"mcpServers":{}}']
            prompt += tool_note(tools, spec["role"])
        command += extra
        for flag, key in (("--model", "model"), ("--effort", "effort"), ("--permission-mode", "permission_mode")):
            if spec.get(key):
                command += [flag, spec[key]]
        if resume:
            command += ["--resume", resume]
        return [*command, "--name", f"{run.name} {name}", prompt]
    if resume:
        command.append("resume")
    notify = json.dumps([str(run.dir / "bin" / "orch"), "_notify", name])
    # Codex refuses --add-dir on resume, so a resumed session gets the same access as a setting.
    access = (["-c", f"sandbox_workspace_write.writable_roots={json.dumps([str(run.dir)])}"] if resume
              else ["--add-dir", str(run.dir)])
    command += [*access, "--no-daemon", "--no-alt-screen", *extra, "-c", f"notify={notify}"]
    if spec.get("model"):
        command += ["--model", spec["model"]]
    if spec.get("effort"):
        command += ["-c", f'model_reasoning_effort="{spec["effort"]}"']
    return [*command, *([resume] if resume else []), prompt]


def launch(run: Run, name: str, spec: dict, prompt: str, cwd: str, resume: str | None = None,
           task: int | None = None) -> None:
    """Start one agent in its own pane and record it."""
    folder = run.dir / "panes" / name
    command = agent_command(run, folder, name, spec, prompt, resume)
    unset = sorted({*ALWAYS_UNSET, *(key for key in os.environ if SESSION_ENV.match(key))} - {"TMUX", "TMUX_PANE"})
    path = f"{run.dir / 'bin'}:{os.environ.get('PATH', '')}"
    lines = ["#!/bin/sh", f"unset {' '.join(unset)}", f"export PATH={shlex.quote(path)}",
             f"export CORTEX_ORCH_RUN={shlex.quote(str(run.dir))} CORTEX_ORCH_PANE={shlex.quote(name)}"]
    if spec["role"] != "orch":
        # Workers yield to the orch, the supervisor and whatever the user is doing.
        lines.append("renice -n 10 -p $$ >/dev/null 2>&1; command -v ionice >/dev/null && ionice -c 2 -n 7 -p $$ 2>/dev/null")
    for key in ("CORTEX_ORCH_HOME", "CORTEX_ORCH_TMUX_SOCKET"):
        if os.environ.get(key):
            lines.append(f"export {key}={shlex.quote(os.environ[key])}")
    lines += [f"cd {shlex.quote(cwd)} || exit 97", shlex.join(command), "code=$?", "orch _exited $code", "exit $code"]
    write_atomic(folder / "launch.sh", "\n".join(lines) + "\n", flush=False)  # Written again at every launch.

    now = time.time()
    label = " ".join(filter(None, [name, f"T{task}" if task else "", spec["agent"], spec.get("model"), spec.get("effort")]))
    # Recorded first, so a hook that fires at once always finds its pane.
    with run.tx():
        previous = run.task(task) if task is not None else None
        run.db.execute("DELETE FROM panes WHERE name=?", (name,))
        run.db.execute(
            "INSERT INTO panes (name,pane_id,role,agent,model,effort,task,session,started,seen) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (name, "", spec["role"], spec["agent"], spec.get("model"), spec.get("effort"), task, resume, now, now),
        )
        if previous:
            run.update("tasks", "num", task, ran_model=spec.get("model"), ran_effort=spec.get("effort"))
    try:
        window = "orch" if spec["role"] == "orch" else "workers"
        # Through the guard, so that what the agent leaves running still counts as this pane's.
        guard = [sys.executable, str(Path(__file__).resolve().parent / "guard.py")]
        pane_id = place(run, window, shlex.join([*guard, "sh", str(folder / "launch.sh")]), cwd, label)
    except RuntimeError:
        with run.tx():
            run.set_pane(name, status="dead", detail="tmux could not open a pane")
            if previous and run.task(task)["pane"] == name:
                run.update("tasks", "num", task, ran_model=previous["ran_model"], ran_effort=previous["ran_effort"])
        raise
    run.set_pane(name, pane_id=pane_id)
    run.log("pane", f"{label} started")


def find_programs() -> dict[str, str]:
    return {name: path for name in ("claude", "codex") if (path := shutil.which(name))}


def path_of_codex_config() -> Path:
    return Path(os.environ.get("CODEX_HOME", Path.home() / ".codex")) / "config.toml"


def trust_entries(path: Path) -> dict | None:
    """The [projects."..."] trust levels, read without a TOML parser.

    None when `projects` is written in a way this cannot read. A level that is not text is 0, so it counts as unknown.
    """
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return {}
    found = re.findall(r"""(?m)^\[projects\.["'](.+?)["']\]\s*\n(?:(?!\[).*\n)*?trust_level\s*=\s*(?:["'](\w+)["']|\S)""", text)
    top = re.split(r"(?m)^\s*\[", text, maxsplit=1)[0]
    if re.search(r"(?m)^\s*projects\s*[.=]", top) or re.search(r"(?m)^\s*\[\s*projects\s*\]", text):
        return None
    return {name: {"trust_level": level or 0} for name, level in found}


def recorded(projects: object, places: list[str], key: str, kind: type) -> list | None:
    """What a settings file says under `key` about each place, or None when it is not shaped as expected.

    Only the places asked about are judged, so an odd entry for another folder changes nothing.
    """
    if not isinstance(projects, dict):
        return None
    entries = [projects.get(place, {}) for place in places]
    if not all(isinstance(entry, dict) for entry in entries):
        return None
    found = [entry.get(key) for entry in entries]
    return found if all(value is None or isinstance(value, kind) for value in found) else None


def codex_projects() -> object:
    """The folders Codex has on record, whatever their shape, or None when its settings cannot be read."""
    path = path_of_codex_config()
    try:
        text = path.read_text(encoding="utf-8")
        try:
            import tomllib  # Python 3.11+
        except ImportError:
            return trust_entries(path)  # Python 3.10
        return tomllib.loads(text).get("projects", {})
    except (OSError, ValueError):
        return None


def codex_trusted(cwd: Path) -> bool | None:
    """What Codex's settings say about starting here, or None when that cannot be told."""
    projects = codex_projects()
    if projects is None:
        return None
    root = subprocess.run(["git", "-C", str(cwd), "rev-parse", "--show-toplevel"], text=True, capture_output=True)
    found = recorded(projects, [str(cwd), root.stdout.strip()], "trust_level", str)
    return None if found is None else "trusted" in found


def codex_trusts(cwd: Path) -> bool:
    """Whether Codex will start here without asking. When unsure, the answer is no."""
    return codex_trusted(cwd) is True


def asked_about(folder: str | Path) -> Path:
    """The folder an agent asks to trust when started here: the repository's top, the main one for a worktree."""
    return claims.checkouts(folder)[-1]


def claude_trusts(folder: str | Path) -> bool | None:
    """Whether Claude will start here without asking, or None when that cannot be told. Its file is only read."""
    folder = asked_about(folder)
    path = Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home()) / ".claude.json"
    try:
        settings = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(settings, dict):
            return None
        # Trust of a parent covers a plain folder, but not a repository inside it.
        places = [folder] if (folder / ".git").exists() else [folder, *folder.parents]
        found = recorded(settings.get("projects", {}), [str(place) for place in places], "hasTrustDialogAccepted", bool)
    except (OSError, ValueError):
        return None
    return None if found is None else True in found


def trusts(agent: str, folder: str | Path) -> bool | None:
    """True or False for what this provider will do in the folder; None when unknown."""
    if agent == "claude":
        return claude_trusts(folder)
    found = [codex_trusted(Path(folder)), codex_trusted(asked_about(folder))]  # Codex accepts either.
    return True if True in found else None if None in found else False


# -- Codex session records -------------------------------------------------
# Best effort: the file format is not a stable API, so nothing depends on it.
def codex_sessions() -> Path:
    return Path(os.environ.get("CODEX_HOME", Path.home() / ".codex")) / "sessions"


def codex_session(marker: str, since: float, known: set[str] = frozenset()) -> str | None:
    """The id of the session whose opening mentions this marker, leaving out ones already claimed."""
    for path in codex_sessions().glob("**/rollout-*.jsonl"):
        if path.stat().st_mtime < since or path.stem[-36:] in known:
            continue
        with open(path, encoding="utf-8", errors="replace") as handle:
            if marker in handle.read(400_000):
                return path.stem[-36:]
    return None


def codex_file(session: str) -> Path | None:
    return max(codex_sessions().glob(f"**/rollout-*{session}.jsonl"), default=None)


def codex_active(session: str, since: float) -> bool:
    """Whether this session has written anything since then. A resumed one keeps its old file."""
    return any(path.stat().st_mtime > since for path in codex_sessions().glob(f"**/rollout-*{session}.jsonl"))


def login_saved(agent: str) -> float:
    """When this provider's sign-in was last written to disk; 0 if it is kept elsewhere, as on macOS."""
    home = {"claude": ("CLAUDE_CONFIG_DIR", ".claude", ".credentials.json"), "codex": ("CODEX_HOME", ".codex", "auth.json")}
    variable, folder, name = home[agent]
    try:
        return (Path(os.environ.get(variable) or Path.home() / folder) / name).stat().st_mtime
    except OSError:
        return 0.0


def signed_out(lines: list[str], starting: bool = False) -> bool:
    """Whether a stopped pane says it has to sign in again. Codex records that nowhere else.

    Only its own error line counts, and only while nothing came after it: workers may well write these words.
    """
    if starting:
        text = " ".join(line.strip() for line in lines)
        return bool(re.search(r"Sign in with ChatGPT|Select login method", text))
    # The error row starts at the left edge; quoted output is indented.
    start = max((index for index, line in enumerate(lines) if line.startswith("■ ")), default=None)
    if start is None or any("• " in line for line in lines[start:]):
        return False
    said = []
    for line in lines[start:]:  # Its wrapped rows end at a blank row or at the prompt or a choice.
        if not line.strip() or line.strip().startswith("›"):
            break
        said.append(line.strip())
    return bool(re.match(r"■ [^■]{0,300}?(sign|log) ?in again", " ".join(said), re.I))


def event_time(stamp: object) -> float:
    """When a session file row was written; 0 if it does not say."""
    try:
        return datetime.fromisoformat(stamp.replace("Z", "+00:00")).timestamp()
    except (AttributeError, ValueError, OverflowError):
        return 0.0


def codex_usage(session: str) -> tuple[int, dict, int] | None:
    """(context tokens, usage windows, model's context window) from a Codex session file.

    The usage windows carry `at`, the time of the event that gave them.
    """
    path = codex_file(session)
    if not path:
        return None
    with open(path, "rb") as handle:
        handle.seek(0, os.SEEK_END)
        handle.seek(max(0, handle.tell() - 400_000))
        lines = handle.read().decode("utf-8", "replace").splitlines()
    for line in reversed(lines):
        if '"token_count"' not in line:
            continue
        try:
            event = json.loads(line)
            payload = event["payload"]
            tokens = int(payload["info"]["last_token_usage"]["total_tokens"])
            limits = payload.get("rate_limits") or {}
            usage = {}
            for part in (limits.get("primary"), limits.get("secondary")):
                if part:
                    key = "five_hour" if part.get("window_minutes", 0) <= 600 else "seven_day"
                    usage[key] = {"used_percentage": part.get("used_percent"), "resets_at": part.get("resets_at")}
            if usage:
                usage["at"] = event_time(event.get("timestamp"))
            return tokens, usage, int(payload["info"].get("model_context_window") or 0)
        except (KeyError, TypeError, ValueError):
            continue
    return None
