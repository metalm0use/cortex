"""`orch spend`: the tokens one run used, by role, model and kind of work, read from the vendors' session logs.

Read only. `store.Run` runs pragmas and migrations, which write, so this never uses it. Prints counts and fixed
labels only: nothing from a log line reaches the output, not even in an error.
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
from panes import codex_sessions, event_time
from store import LIVE, home

# Also in assets/pools.json, which a run copies into its run.json. This copy serves runs started before that,
# and engine copies, which have no assets folder beside them.
WEIGHTS = {
    "dated": "2026-12-24",
    "source": "Codex: OpenAI ChatGPT rate card, credits per million (help.openai.com/en/articles/12642688). "
              "Claude: ratios inside one model, from our own measurement of local sessions",
    "order": ["fresh", "cache read", "cache write", "output"],
    "models": {"gpt-6.2-sol": [50, 2.5, 0, 250], "gpt-6.3-astra": [200, 10, 0, 1000], "claude-": [1, 0.1, 2, 5]},
}
NOTE = ("Shares are weights inside one model, not a bill; a call is counted whole, under the first kind of work "
        "its tools match.")
FIELDS = ("fresh", "cache_read", "cache_write", "output")
ROLES = {"work": "building", "attack": "attacking", "defend": "defending", "judge": "judging", "orch": "orch"}
# First match wins. A rule of thumb about tool input.
KINDS = [(label, re.compile(pattern)) for label, pattern in (
    ("edit", r'apply_patch|"Edit"|"Write"|write_text|<<\s*[\'"]?\w+'),
    ("run tests", r"unittest|pytest|cortex ok|validate\.py|full-suite|tests/orch/\S+\.py(?!.*(sed|cat|rg|grep))"),
    ("wait or poll", r'write_stdin|TaskOutput|BashOutput|"Monitor"|\bsleep \{"duration_ms"|'
                     # A command that begins by waiting. A pause inside a longer script, as between two taps, is work.
                     r'(?:"Bash" |\bcmd["\']?: ?["\'`])(?:rtk (?:proxy )?|cd [^;&"]+(?:;|&&) *)*(?:sleep \d|(?:while(?! read)|until)\b[^`]*?\bsleep \d)'),
    ("orch: decide", r"orch (add|accept|revise|cancel|merge|debate|verdict|uphold|decide|ask|park|wake|say|report"
                     r"|finish|rotate|takeover|handoff|scale|trust|review)\b"),
    ("orch: look", r"orch (inbox|status|board|brief|show|look|ls|files|usage|progress|capacity|log|help|guide)\b|orch$"),
    ("memory (icm)", r"\bicm\b"),
    ("read, search, git", r'"Read"|"Grep"|"Glob"|\b(cat|sed|rg|grep|git|ls|head|tail|find|wc|diff)\b'),
)]
CODEX_TOTALS = ("input_tokens", "cached_input_tokens", "cache_write_input_tokens", "output_tokens",
                "reasoning_output_tokens", "total_tokens")


class Problem(Exception):
    """Why there is nothing to show, in words of our own."""


def kind(tools: str) -> str:
    if not tools:
        return "no tool: only words"
    return next((label for label, pattern in KINDS if pattern.search(tools)), "other command")


def plain(model: object) -> str:
    """A model name from a log, or `unknown`: nothing else from a log may be printed."""
    return model if isinstance(model, str) and re.fullmatch(r"[\w.:\[\]/-]{1,60}", model) else "unknown"


# -- the logs --------------------------------------------------------------
def records(path: Path, missed: Counter):
    with path.open(encoding="utf-8", errors="replace") as handle:
        for line in handle:
            try:
                record = json.loads(line)
            except (ValueError, RecursionError):
                missed["lines that are not whole records (such as a cut last line)"] += 1
                continue
            if isinstance(record, dict):
                yield record
            else:
                missed["records of an unexpected shape"] += 1


def codex_calls(path: Path, missed: Counter, efforts: list | None = None):
    """(time, model, kind, counts) per response, from differences between the running totals.

    `efforts`, when given, gets the effort of each call as it is yielded.
    """
    previous = (0,) * len(CODEX_TOTALS)
    seen, model, effort, tools = {previous}, None, None, []
    for record in records(path, missed):
        try:
            payload = record.get("payload") or {}
            what = payload.get("type")
            if record.get("type") == "turn_context":
                model, effort = payload.get("model"), payload.get("effort")
            elif record.get("type") == "response_item" and what in ("custom_tool_call", "function_call"):
                tools.append(f"{payload.get('name', '')} {payload.get('input') or payload.get('arguments') or ''}")
            elif record.get("type") == "event_msg" and what == "token_count":
                info = payload.get("info") or {}
                total = info.get("total_token_usage")
                if not total:
                    continue  # A snapshot of the limits alone: no call.
                current = tuple(int(total.get(name, 0)) for name in CODEX_TOTALS)
                if current in seen:
                    continue
                delta = tuple(new - old for new, old in zip(current, previous))
                if min(delta) < 0:
                    last = info.get("last_token_usage") or {}
                    if current != tuple(int(last.get(name, 0)) for name in CODEX_TOTALS) or max(delta) > 0:
                        missed["Codex totals that went backwards"] += 1
                        continue
                    delta = current  # The counter started again.
                    seen.clear()
                previous = current
                seen.add(current)
                used = dict(zip(CODEX_TOTALS, delta))
                cached = used["cached_input_tokens"]
                if efforts is not None:
                    efforts.append(plain(effort))
                yield (event_time(record.get("timestamp")), plain(model), kind(" ".join(tools)),
                       (used["input_tokens"] - cached, cached, used["cache_write_input_tokens"], used["output_tokens"]))
                tools = []
        except (AttributeError, KeyError, TypeError, ValueError):
            missed["records of an unexpected shape"] += 1


def claude_calls(path: Path, missed: Counter, efforts: list | None = None, sidechain: bool = False):
    """(time, model, kind, counts, message id). One message spans several lines with one id and one usage.

    A helper's own log holds nothing but sidechain records, so it is read with `sidechain`.
    """
    messages = {}
    for record in records(path, missed):
        try:
            message = record.get("message") or {}
            if (record.get("type") != "assistant" or record.get("isSidechain") and not sidechain or not message.get("usage")
                    or message.get("model") == "<synthetic>"):
                continue
            usage = message["usage"]
            counts = tuple(int(usage.get(name, 0)) for name in (
                "input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens", "output_tokens"))
            ident = message.get("id") or f"{path}#{len(messages)}"  # Without one, it is this file's own.
            found = messages.setdefault(ident, [event_time(record.get("timestamp")), plain(message.get("model")), "", counts,
                                                plain(record.get("effort"))])
            found[2] += "".join(f'"{block.get("name")}" {(block.get("input") or {}).get("command", "")} '
                                for block in message.get("content") or []
                                if isinstance(block, dict) and block.get("type") == "tool_use")
        except (AttributeError, KeyError, TypeError, ValueError):
            missed["records of an unexpected shape"] += 1
    for ident, (at, model, tools, counts, effort) in messages.items():
        if efforts is not None:
            efforts.append(effort)
        yield at, model, kind(tools), counts, ident


# -- calls and the panes that made them -------------------------------------
OUTSIDE = "calls outside the time of any pane of this run"


def codex_logs() -> dict[str, list[Path]]:
    found = defaultdict(list)
    for path in codex_sessions().glob("**/*.jsonl"):
        found[path.stem[-36:]].append(path)
    return found


def sources_of(panes: list[dict], codex_files: dict, unread: list) -> dict:
    """(vendor, log file) to the panes that wrote it: a resumed session is one file that several panes wrote."""
    sources = defaultdict(list)
    for pane in panes:
        agent, name = pane.get("agent"), pane.get("name")
        if agent == "codex":
            found = codex_files.get(pane.get("session") or "", [])
            path = found[0] if len(found) == 1 else None
            why = "several session files" if found else "no session file or ID"
        elif agent == "claude":
            path = Path(pane["transcript"]) if pane.get("transcript") else None
            path = path if path and path.is_file() else None
            why = "no transcript"
        else:
            path, why = None, "an agent this cannot read"
        if path:
            sources[agent, path.resolve()].append(pane)
        else:
            unread.append(f"pane {name}: {why}")
    return sources


def subagent_logs(path: Path) -> list[Path]:
    return sorted((path.with_suffix("") / "subagents").glob("*.jsonl"))


def pane_at(sharing: list[dict], at: float, status: str, now: float) -> dict | None:
    """The pane of these that was open then. A pane that still runs has worked since it was last seen."""
    inside = [pane for pane in sharing if (pane.get("started") or 0) <= at <= (
        now if status == "active" and pane.get("status") in LIVE else pane.get("seen") or 0)]
    return max(inside, key=lambda p: (p.get("started") or 0, p.get("name") or "")) if inside else None


def calls_of(vendor: str, path: Path, missed: Counter, cache: dict | None) -> tuple[list, list]:
    """A log's calls and their efforts. With a `cache`, a log that has not changed is not read again."""
    mark = None
    if cache is not None:
        found = path.stat()
        mark = (found.st_size, found.st_mtime_ns)
        if path in cache and cache[path][0] == mark:
            missed.update(cache[path][2])
            return cache[path][1]
    efforts: list = []
    own: Counter = Counter()
    calls = list((codex_calls if vendor == "codex" else claude_calls)(path, own, efforts))
    missed.update(own)
    if cache is not None:
        cache[path] = (mark, (calls, efforts), own)
    return calls, efforts


def attributed(sources: dict, status: str, missed: Counter, unread: list, outside: list | None = None,
               cache: dict | None = None, counted: set | None = None):
    """(vendor, pane, model, kind, counts, effort) for each call that fell inside the time of a pane.

    `outside`, when given, is filled with (panes of the session, time) for each call that fell inside none.
    """
    now = time.time()
    counted = set() if counted is None else counted  # Message ids: a copied history must not count twice.
    left = {}
    for (vendor, path), sharing in sorted(sources.items()):
        try:
            calls, efforts = calls_of(vendor, path, missed, cache)
        except OSError:
            unread.extend(f"pane {pane.get('name')}: its log cannot be opened" for pane in sharing)
            continue
        for (at, model, work, counts, *ident), effort in zip(calls, efforts):
            if ident and ident[0] in counted:
                continue
            pane = pane_at(sharing, at, status, now)
            if not pane:
                missed[OUTSIDE] += 1
                left[ident[0] if ident else (path, len(left))] = (sharing, at)
                continue
            counted.update(ident)
            yield vendor, pane, model if model != "unknown" else plain(pane.get("model")), work, counts, effort
    if outside is not None:  # A copy of the history may hold a call before the log that places it.
        outside.extend(found for ident, found in left.items() if ident not in counted)


# -- the run ---------------------------------------------------------------
def read_only(folder: Path) -> sqlite3.Connection:
    # Without a log beside it the database is whole, and `immutable` keeps SQLite from making files here.
    mode = "mode=ro" if (folder / "state.db-wal").exists() else "mode=ro&immutable=1"
    db = sqlite3.connect(f"{(folder / 'state.db').resolve().as_uri()}?{mode}", uri=True, timeout=30)
    db.row_factory = sqlite3.Row
    return db


def state(folder: Path) -> tuple[list[dict], dict[int, str], str]:
    """Panes, task kinds and the run's status. SELECT * so that an older run's missing columns do not matter."""
    with closing(read_only(folder)) as db:
        panes = [dict(row) for row in db.execute("SELECT * FROM panes")]
        kinds = {row["num"]: row.get("kind", "work") for row in (dict(r) for r in db.execute("SELECT * FROM tasks"))}
        status = db.execute("SELECT value FROM kv WHERE key='status'").fetchone()
    return panes, kinds, json.loads(status[0]) if status else ""


def settings(folder: Path) -> dict:
    try:
        config = json.loads((folder / "run.json").read_text(encoding="utf-8"))
        return config if isinstance(config, dict) else {}
    except (OSError, ValueError):
        return {}


def locate(name: str | None) -> Path:
    """The folder of the run meant, chosen as other reading commands choose, without opening it for writing."""
    if name:
        if not (home() / name / "run.json").is_file():
            raise Problem(f"No run named {name}.")
        return home() / name
    if os.environ.get("CORTEX_ORCH_RUN"):
        return Path(os.environ["CORTEX_ORCH_RUN"])
    found = [path for path in home().iterdir() if not path.is_symlink() and (path / "state.db").is_file()
             and (path / "run.json").is_file()] if home().is_dir() else []
    if not found:
        raise Problem('No runs yet. Start one: cortex orch start "goal"')
    found.sort(key=lambda path: (path / "run.json").stat().st_mtime, reverse=True)
    here = Path.cwd().resolve()
    where = {path: Path(settings(path).get("cwd") or path).resolve() for path in found}
    around = [path for path in found if here.is_relative_to(where[path])]
    closest = max((where[path] for path in around), key=lambda path: len(path.parts), default=None)
    local = [path for path in around if where[path] == closest]
    active = []
    for path in local or found:
        try:
            if state(path)[2] == "active":
                active.append(path)
        except (sqlite3.Error, ValueError):
            continue
    if len(active) > 1:
        raise Problem("Several runs are open. Name one:\n" + "\n".join(f"  orch spend {path.name}" for path in active))
    return (active or local or found)[0]


def collect(folder: Path, contact_session: str | None = None) -> dict:
    """Everything `orch spend` shows, as data."""
    try:
        panes, kinds, status = state(folder)
    except (sqlite3.Error, ValueError, KeyError) as exc:
        raise Problem(f"Cannot read the state of {folder.name}.") from exc
    weights = settings(folder).get("spend_weights") or WEIGHTS
    missed, unread = Counter(), []
    sources = sources_of(panes, codex_logs(), unread)
    totals = defaultdict(lambda: [0, 0, 0, 0, 0])  # calls, then FIELDS
    used_by = defaultdict(set)
    counted: set = set()
    for vendor, pane, model, work, counts, _ in attributed(sources, status, missed, unread, counted=counted):
        role = kinds.get(pane.get("task")) or pane.get("role")
        key = (vendor, model, ROLES.get(role, plain(role)), work)
        totals[key] = [a + b for a, b in zip(totals[key], (1, *counts))]
        used_by[key[:3]].add(pane.get("name"))
    helpers = sum(len(subagent_logs(path)) for vendor, path in sources if vendor == "claude")

    rows = []
    for key in sorted(totals):
        vendor, model, role, work = key
        calls, *counts = totals[key]
        weight = weight_of(weights, model)
        rows.append({"vendor": vendor, "model": model, "role": role, "kind": work, "panes": len(used_by[key[:3]]),
                     "calls": calls, **dict(zip(FIELDS, counts)),
                     "weighted": sum(w * n for w, n in zip(weight, counts)) if weight else None})
    whole = Counter()
    for row in rows:
        whole[row["vendor"], row["model"]] += row["weighted"] or 0
    for row in rows:
        total, weighted = whole[row["vendor"], row["model"]], row.pop("weighted")
        row["share"] = None if weighted is None or not total else weighted / total

    not_counted = unread + [f"{count} {what}" for what, count in sorted(missed.items())]
    if helpers:
        not_counted.append(f"{helpers} subagent logs of Claude panes")
    unweighted = sorted({row["model"] for row in rows if row["share"] is None})
    if unweighted:
        not_counted.append(f"shares for {', '.join(unweighted)}: no weights for it (the tokens are counted)")
    with closing(read_only(folder)) as db:
        kv = {row["key"]: json.loads(row["value"])
              for row in db.execute("SELECT * FROM kv WHERE key IN ('limits', 'limits_use', 'plan_use')")}
    limited = {}
    if kv.get("limits"):
        config = settings(folder)
        reading = limits.read(panes, status, config, kv.get("limits_use"))
        limited = {"limits": limits.rows(config, kv["limits"], reading)}
    limited_agents = {row["agent"] for row in limited.get("limits", [])}
    if plan := limits.plan_text(kv.get("plan_use") or {}, panes, kv.get("limits_use"), limited_agents):
        limited["plan"] = plan
    import contact

    always = "Subagents, helper sessions and anything run outside this run's panes."
    try:
        outside = contact.count(folder, contact_session, counted)
    except (OSError, sqlite3.Error, ValueError, KeyError, TypeError) as exc:
        raise Problem(f"Cannot count the contact of {folder.name}.") from exc
    if outside:
        limited["contact"] = outside
        always = "Subagents and helper sessions of this run's panes, and anything else but its contact."
    return {**limited, "run": folder.resolve().name, "status": status, "note": NOTE,
            "weights": {"dated": weights.get("dated"), "source": weights.get("source")},
            "always_left_out": always,
            "rows": rows, "not_counted": not_counted}


def weight_of(weights: dict, model: str) -> list | None:
    """An exact name, or a family written with a trailing dash."""
    models = weights.get("models") or {}
    return models.get(model) or next((value for name, value in models.items()
                                      if name.endswith("-") and model.startswith(name)), None)


# -- words -----------------------------------------------------------------
def line(label: str, panes: object, rows: list[dict]) -> str:
    counts = "".join(f"{sum(row[name] for row in rows):>14,}" for name in FIELDS)
    shares = [row["share"] for row in rows]
    share = "-" if None in shares else f"{100 * sum(shares):.0f}%"
    return f"  {label:<26}{panes!s:>5}{sum(row['calls'] for row in rows):>7,}{counts}{share:>7}"


def text(data: dict) -> str:
    limited = [f"Limits. {limits.NOTE}", *map(limits.line, data["limits"]), ""] if "limits" in data else []
    plan = [*data["plan"], "What follows is detail.", ""] if "plan" in data else []
    out = [*plan, *limited, f"Spend of {data['run']} ({data['status'] or 'no status'}). {data['note']}",
           f"Weights dated {data['weights']['dated']}. {data['weights']['source']}."]
    head = f"  {'role / kind of work':<26}{'panes':>5}{'calls':>7}" + "".join(
        f"{name.replace('_', ' '):>14}" for name in FIELDS) + f"{'share':>7}"
    for vendor in sorted({row["vendor"] for row in data["rows"]}):
        out += ["", vendor.capitalize()]
        mine = [row for row in data["rows"] if row["vendor"] == vendor]
        for model in sorted({row["model"] for row in mine}):
            of_model = [row for row in mine if row["model"] == model]
            out += [f"{model}", head]
            for role in sorted({row["role"] for row in of_model}):
                of_role = [row for row in of_model if row["role"] == role]
                out.append(line(role, of_role[0]["panes"], of_role))
                out += [line(f"  {row['kind']}", "", [row])
                        for row in sorted(of_role, key=lambda r: (-(r["share"] or 0), -r["output"], r["kind"]))]
            out.append(line("all roles", "", of_model))
    if not data["rows"]:
        out += ["", "No usage could be counted."]
    if "contact" in data:
        import contact

        out += contact.text(data["contact"])
    out += ["", "Not counted:", *(f"- {item}" for item in data["not_counted"]), f"- {data['always_left_out']}"]
    return "\n".join(out)


def report(name: str | None, as_json: bool = False, contact_session: str | None = None) -> str:
    data = collect(locate(name), contact_session)
    return json.dumps(data, indent=2) if as_json else text(data)
