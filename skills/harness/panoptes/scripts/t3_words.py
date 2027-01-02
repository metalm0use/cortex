"""Words and ACP updates for the T3 lead thread, from snapshots."""

from __future__ import annotations

import os
import re
import time
import unicodedata
from types import SimpleNamespace

import t3


_PLAN_LIMIT = 12
_PLAN_INTERVAL = 10
_PLAN_STATES = {
    "accepted": ("completed", ""),
    "running": ("in_progress", ""),
    "review": ("in_progress", " (being checked)"),
    "parked": ("in_progress", " (waiting)"),
    "queued": ("pending", ""),
    "blocked": ("pending", " (stuck)"),
    "failed": ("pending", " (failed)"),
}
_MARKUP = re.compile(r"[\\`*_{}\[\]<>~|&]")
_ANSI = re.compile(r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\))")


def _line(value) -> str:
    # Join controls that could split a secret, and keep line breaks for the cleaner.
    text = _ANSI.sub("", str(value if value is not None else ""))
    text = "".join(char for char in text if char.isspace() or unicodedata.category(char) not in ("Cc", "Cf", "Cs"))
    return " ".join(t3.clean(text).split())


def _cut(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[:limit - 1].rstrip() + "…"


def _markup(text: str) -> str:
    return _MARKUP.sub(lambda found: "\\" + found[0], text)


def _leader(value) -> str:
    name = _cut(_line(value), 40)
    return name[:1].upper() + name[1:]


def model_parts(model, effort) -> tuple[str, str, str]:
    """(name, version, effort), as `Sonnet`, `5.6`, `medium`. Pools name a model short, its own status line in full."""
    text = _cut(_line(model), 60)
    name = next((word for word in re.split(r"[-./:\[\]]", text) if word.isalpha() and word not in ("claude", "gpt")), "")
    number = re.search(r"(?<![\w.])(\d{1,2})(?:[.-](\d{1,2}))?(?!\w)", text)
    version = ".".join(part for part in number.groups() if part) if number else ""
    return (_leader(name), version, _cut(_line(effort), 12)) if name else (text, "", _cut(_line(effort), 12))


def model_short(name: str, version: str, effort: str) -> str:
    """For a title, where there is little room: `Sonnet medium`."""
    return f"{name} {effort}".strip() if name else ""


def model_line(name: str, version: str, effort: str) -> str:
    """`Sonnet 5.6, medium effort`."""
    return _markup(f"{name} {version}".strip() + (f", {effort} effort" if effort else "")) if name else ""


def config_options(config: dict, selected: dict | None = None, *, which=None) -> list[dict]:
    """Offer installed, enabled thinking pools from the already merged configuration."""
    if which is None:
        import shutil  # Here: the agent T3 keeps per thread would carry it for nothing.
        which = shutil.which
    configured = (config.get("orch") or {}).get("pool")
    pools = config.get("pools") or {}
    names = sorted(pools, key=lambda name: name != configured)
    leaders = [{"value": name, "name": f"{_leader(name)} leads", "description": _cut(_line(pool.get("use")), 160)}
               for name in names if name != "pane" and (pool := pools[name]) and pool.get("class") == "think"
               and not pool.get("off") and pool.get("agent") and which(pool["agent"])]
    if not leaders and (pools.get(configured) or {}).get("agent"):
        # With no program at all the start must still be reached: it says which one is missing.
        leaders.append({"value": configured, "name": f"{_leader(configured)} leads",
                        "description": "Its program was not found"})
    leaders.append({"value": "pane", "name": "View of a run", "description": "For threads Panoptes opens itself"})
    cap = config.get("cap")
    cap = cap if type(cap) is int else 6
    # Smallest first, and the usual limit once: it is also what a thread starts with.
    workers = [{"value": "usual" if number == cap else str(number), "name": f"Up to {number}"}
               for number in sorted({2, 4, 10, cap})]
    offered = [("model", "Lead", "model", leaders), ("workers", "Workers at once", "model_config", workers)]
    found = []
    for key, name, category, options in offered:
        value = (selected or {}).get(key)
        if all(value != option["value"] for option in options):
            value = "usual" if key == "workers" else options[0]["value"]
        found.append({"id": key, "name": name, "category": category, "type": "select",
                      "currentValue": value, "options": options})
    return found


def settings() -> dict:
    """The pools Cortex comes with, with the user's own over them: as `orch.merged_settings`, which is too heavy here."""
    skill = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    config = t3.read_json(os.path.join(skill, "assets", "pools.json"))
    base = os.environ.get("XDG_CONFIG_HOME") or os.path.join(os.path.expanduser("~"), ".config")
    mine = t3.read_json(os.path.join(base, "cortex", "orch.json"))
    pools = dict(config.get("pools") or {})
    for name, pool in (mine.get("pools") if isinstance(mine.get("pools"), dict) else {}).items():
        if isinstance(pool, dict):
            pools[name] = {**pools.get(name, {}), **pool}
        else:
            pools.pop(name, None)
    for key, value in mine.items():
        if key != "pools":
            both = isinstance(config.get(key), dict) and isinstance(value, dict)
            config[key] = {**config[key], **value} if both else value
    return {**config, "pools": pools}


def on_path(program: str) -> str | None:
    """As `shutil.which`, which every agent T3 keeps would carry for this alone. T3's PATH may lack ~/.local/bin."""
    if os.environ.get("CORTEX_ORCH_AGENT_CMD"):  # A stand-in for every program, as the engine takes it.
        return program
    folders = [*os.environ.get("PATH", os.defpath).split(os.pathsep),
               os.path.join(os.path.expanduser("~"), ".local", "bin")]
    paths = (os.path.join(folder, program) for folder in folders if folder)
    return next((path for path in paths if os.path.isfile(path) and os.access(path, os.X_OK)), None)


def offers(selected: dict | None = None) -> list[dict]:
    """What a session offers: who leads and how many workers, from the settings on this machine."""
    try:
        return config_options(settings(), selected, which=on_path)
    except Exception:  # A broken settings file must not keep a thread from opening. A start says what is wrong.
        return config_options({}, selected, which=on_path)


# Skills with no use in this thread, and what to say instead.
NOT_HERE = {"fresh": "the lead moves to a new session by itself when its context gets long. For another job, open a new thread.",
            "panoptes": "this thread is Panoptes already. Write what you want done."}


def skills() -> dict[str, tuple[str, str]]:
    """The skills Cortex installed on this machine: name -> (its file, what it is for). Read anew at each call."""
    home, found = os.path.expanduser("~"), {}
    for base in (os.environ.get("CLAUDE_CONFIG_DIR") or os.path.join(home, ".claude"),
                 os.environ.get("CODEX_HOME") or os.path.join(home, ".codex")):
        try:
            names = sorted(os.listdir(os.path.join(base, "skills")))
        except OSError:
            continue
        for name in names:
            path = os.path.join(base, "skills", name, "SKILL.md")
            if name in found or name in NOT_HERE or f"/{name}" in t3.COMMANDS or not re.fullmatch(r"[a-z][a-z0-9-]*", name) \
                    or not os.path.isfile(os.path.join(base, "skills", name, ".cortex-managed")):
                continue
            try:
                with open(path, encoding="utf-8") as handle:
                    said = re.search(r'(?m)^description:[ \t]*"?(.*?)"?[ \t]*$', handle.read(4000))
            except (OSError, ValueError):
                continue
            about = (said[1] if said else "").split(" Use when ")[0]
            found[name] = path, _cut(_line(about), 160) or "A Cortex skill"
    return found


# T3 writes a picked skill as $name, anywhere in the message. Its menu shows /skill:name, which a user may type.
PICKED = re.compile(r"(?<!\S)(?:\$|/skill:)([a-z][a-z0-9-]*)(?=[\s.,;:!?)]|$)", re.IGNORECASE)


def picked(words: str, known: dict) -> list[str]:
    """The skills picked in a message, each once, in its order."""
    return list(dict.fromkeys(name for one in PICKED.findall(words) if (name := one.lower()) in known))


def available_commands() -> dict:
    """The ACP update to send when a session is opened or loaded. T3 offers a command only at the very start of a
    message, and a skill anywhere, after / or $: this mark is how it tells a skill."""
    skill = {"_meta": {"cognition.ai/category": "Skills"}}
    return {"sessionUpdate": "available_commands_update", "availableCommands": [
        {"name": "status", "description": "See what the run is doing"},
        {"name": "needs-me", "description": "See what needs you"},
        {"name": "stop", "description": "Ask to stop the run"},
        *({"name": name, "description": about, **skill} for name, (_, about) in skills().items()),
    ]}


def _entry(content: str, status: str) -> dict:
    return {"content": content, "status": status, "priority": "medium"}


def plan(tasks: list[dict]) -> list[dict]:
    """Produce a bounded ACP plan from task rows, independent of their progress notes."""
    entries = []
    for task in sorted(tasks, key=lambda one: one["num"]):
        if task["status"] in _PLAN_STATES:
            status, suffix = _PLAN_STATES[task["status"]]
            content = f"T{task['num']} {_line(task.get('title'))}".rstrip()
            entries.append(_entry(_cut(content, 60 - len(suffix)) + suffix, status))
    if len(entries) <= _PLAN_LIMIT:
        return entries

    done = [item for item in entries if item["status"] == "completed"]
    active = [item for item in entries if item["status"] == "in_progress"]
    pending = [item for item in entries if item["status"] == "pending"]
    head = ([_entry(f"{len(done) - 3} done before", "completed")] if len(done) > 3 else []) + done[-3:]
    slots = _PLAN_LIMIT - len(head)
    # Keep a slot for overflow when the active set alone can fill the plan.
    more = len(active) + len(pending) > slots or len(pending) > 6
    shown = (active + pending[:6])[:slots - int(more)]
    left = len(active) + len(pending) - len(shown)
    return head + shown + ([_entry(f"and {left} more", "pending")] if left else [])


def plan_due(entries: list[dict], sent: list[dict] | None, sent_at: float | None, now: float) -> bool:
    """Compare to the last successful send. Check again on ticks even when the snapshot is unchanged."""
    return entries != sent and (sent_at is None or now - sent_at >= _PLAN_INTERVAL)


def _wanted(rows: tuple[dict, list, list]) -> list[dict]:
    # Give View.wanted the caller's snapshot in place of a disk read.
    return t3.View.wanted(SimpleNamespace(rows=lambda: rows))


def _need_label(one: dict) -> str:
    item = one["item"]
    name = _line(item.get("name"))
    if not item:
        name = _line(one["text"])
    elif not name:
        question = _line(item.get("question") or one["text"])
        first = " ".join(question.split()[:6])
        name = _cut(first, 40).rstrip(" ,;:.?")
        if len(first) < len(question) and not name.endswith("…"):
            name += "…"
    key = _markup(_cut(_line(one["key"]), 30))
    return f"{key} · {_markup(_cut(name, 80))}" if name else key


def needs_me(rows: tuple[dict, list, list]) -> str:
    """List the needs in card order and say where each answer goes."""
    found = []
    for one in _wanted(rows):
        kind = one["item"].get("kind")
        label = _need_label(one)
        if kind in t3.SCOPE_FIELDS:
            label += " — Only its card or your chat agent takes the answer."
        elif kind in t3.ANSWERABLE:
            label += f" — Write {_markup(_line(one['key']))} and your answer here, or use its card."
        elif one["item"].get("state") == "open":
            label += " — Answer through your chat agent."
        found.append(label)
    return "  \n".join(found) or "Nothing needs you."


def _lasted(seconds: float) -> str:
    minutes = int(max(0, seconds) // 60)
    return "under a minute" if not minutes else f"{minutes} min" if minutes < 60 else f"{minutes // 60} h {minutes % 60} min"


def lead_now(found: dict, at: float) -> str:
    """What the lead is at, from `t3.doing`."""
    if not found:
        return ""
    since = f"{_lasted(at - found['since'])} so far"
    if found["tool"]:
        name, data = found["tool"]
        short = " ".join(t3.clean(t3.brief(name, data)).split())
        what = "running a command" if name in t3.SHELLS else f"using {_markup(_cut(_line(name), 40))}"
        now = f"Now · {what}, {since}" + (f" ({_markup(_cut(short, 60))})" if short.strip("… ") else "")
    else:
        now = f"Now · thinking, {since}"
    said = _markup(_cut(_line(found["said"].split("\n\n")[0]), 200))
    return now + (f"  \nIt last said · {said}" if said else "")


def status(rows: tuple[dict, list, list], *, lead: str | None = None, progress: dict[int, str] | None = None,
           week_used: float | None = None, now: str = "") -> str:
    """A short status. The caller may supply fields the view does not read."""
    kv, tasks, panes = rows
    pane = next((one for one in panes if one["name"] == kv.get("orch") and one["role"] == "orch"), {})
    state = kv.get("status")
    if state == "stopped":
        head = "Stopped. Write here to take it up again."
    elif state == "finished":
        head = "Finished. Write here to ask to carry on."
    elif asleep := kv.get("asleep"):
        until = asleep.get("until")
        head = (f"Sleeping. Expected back around {time.strftime('%a %H:%M', time.localtime(until))}. "
                if until else "Sleeping. ")
        head += "Write here to ask it to wake."
    elif state != "active" or pane.get("status") == "starting" or not panes:
        head = "Starting. Try /status again in a moment."
    elif _wanted(rows) and pane.get("status") == "idle" and not any(one["status"] in ("running", "queued", "review")
                                                                     for one in tasks):
        head = "Waiting for you."
    else:
        head = "Running."
    lines = [head]
    if on := model_line(*model_parts(*t3.lead_ran(kv, pane))):
        lines.append(f"Lead · {on}")
    elif label := _leader(lead or pane.get("agent")):
        lines.append(f"{_markup(label)} leads.")
    if now and head == "Running.":
        lines.append(now)
    done = sum(one["status"] == "accepted" for one in tasks)
    running = [one for one in tasks if one["status"] == "running"]
    checked = sum(one["status"] == "review" for one in tasks)
    parked = sum(one["status"] == "parked" for one in tasks)
    pending = sum(one["status"] in ("queued", "blocked", "failed") for one in tasks)
    between = (f" · being checked {checked}" if checked else "") + (f" · waiting {parked}" if parked else "")
    lines.append(f"done {done} · running {len(running)}{between} · next {pending}")
    for one in sorted(running, key=lambda item: item["num"]):
        num = one["num"]
        title = _markup(_cut(_line(one.get("title")), 56))
        note = (progress or {}).get(num) or one.get("progress") or one.get("waiting")
        detail = _markup(_cut(_line(note), 80))
        worker = next((each for each in panes if one.get("pane") and each["name"] == one["pane"]), {})
        on = model_line(*model_parts(*t3.task_ran(one, worker)))
        lines.append(f"T{num}" + (f" · {title}" if title else "") + (f" · {on}" if on else "") + (f" — {detail}" if detail else ""))
    if wanted := _wanted(rows):
        label = _need_label(wanted[0])
        others = f" and {len(wanted) - 1} more" if len(wanted) > 1 else ""
        lines.append(f"Needs you · {label}{others}. See /needs-me.")
    if week_used is not None:
        lines.append(f"Week used · {week_used:g}%")
    return "  \n".join(lines)


def thread_title(text: str, *, task: int | None = None, started: str | None = None, ran: str = "") -> str:
    """The short title, with what it runs on, and an optional local start time already formatted by the caller."""
    head = "Lead" if task is None else f"T{task}"
    clock = _line(started)
    tail = f" · {clock}" if re.fullmatch(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]", clock) else ""
    title = _line(text)
    head += f" · {ran}" if ran else ""
    return _cut(head + (f" · {title}" if title else ""), 80 - len(tail)) + tail
