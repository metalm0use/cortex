"""Spending limits per pool: what has been used, who may change a limit, when to warn and stop, and what work cost before.

Without a limit in a run nothing here warns or stops, and only the plan's shares are said. `store` imports this, so what needs `store` is
imported where it is used.
"""

from __future__ import annotations

import json
import math
import os
import re
import statistics
import time
from collections import Counter, defaultdict
from pathlib import Path

import policy

EVERY = 120  # seconds between two readings by the supervisor
NOTE = "Subagents' logs are not counted."
NUMBER = re.compile(r"(\d+(?:\.\d+)?|\.\d+)([kKmM]?)")
SPEC_FORM = "Give POOL=LIMIT or POOL=LIMIT/STOP, as in sonnet=2.5M or astra=40/50, or POOL=off."
WARNINGS = {1: "has reached 80% of its limit", 2: "has passed its limit",
            3: "has reached its stop line: nothing new starts there, and running work goes on. Move waiting tasks with "
               "`orch move T5 --pool ...`"}


# -- units and models -------------------------------------------------------
def family(model: str | None) -> str:
    """`opus` for claude-opus-4-8 and claude-opus-5-6: pools name models short and logs in full, old and new."""
    words = re.split(r"[-./:\[\]]", model or "")
    return next((word for word in words if word.isalpha() and word not in ("claude", "gpt")), model or "")


def key(pool: dict, model: str | None = None) -> str:
    return f"{pool['agent']}/{family(model or pool.get('model'))}"


def units(agent: str, weighted: float) -> float:
    """Codex weights are credits per million tokens; Claude's limits are in weighted tokens."""
    return weighted / 1e6 if agent == "codex" else weighted


def amount(agent: str, number: float, unit: bool = True) -> str:
    if agent == "codex":
        return f"{round(number, 1):g}" + (" credits" if unit else "")
    for size, letter in ((1e6, "M"), (1e3, "k")):
        if abs(number) >= size:
            return f"{round(number / size, 2):g}{letter}" + (" weighted tokens" if unit else "")
    return f"{number:.0f}" + (" weighted tokens" if unit else "")


# -- setting ----------------------------------------------------------------
def number(text: str) -> float:
    found = NUMBER.fullmatch(text)
    value = float(found[1]) * {"": 1, "k": 1e3, "m": 1e6}[found[2].lower()] if found else 0
    if not 0 < value < math.inf:
        raise ValueError(f"{text!r} is not a number above nothing. {SPEC_FORM}")
    return value


def parse(specs: list[str], pools: dict) -> list[tuple[str, float | None, float | None]]:
    """(pool, limit or None for off, stop line or None for the usual one). All are checked before any is used."""
    found = []
    for spec in specs:
        name, _, value = spec.partition("=")
        if name in {given for given, _, _ in found}:
            raise ValueError(f"Pool {name} is named twice. Give each pool once.")
        if name not in pools:
            raise ValueError(f"No pool '{name}'. Choose from: {', '.join(pools)}")
        if not pools[name].get("model"):
            raise ValueError(f"Pool {name} names no model, so its use cannot be told apart.")
        if value == "off":
            found.append((name, None, None))
            continue
        limit, slash, stop = value.partition("/")
        limit, stop = number(limit), number(stop) if slash else None
        if stop is not None and stop < limit:
            raise ValueError(f"The stop line of {name} is below its limit.")
        found.append((name, limit, stop))
    return found


def hard(entry: dict) -> bool:
    """Whether the user typed this stop line. Only such a one shuts a lead. Where no `given` says, it is inferred."""
    return entry["by"] == "user" and bool(entry.get("given", not usual(entry["limit"], entry["stop"])))


def usual(limit: float, stop: float) -> bool:
    return abs(stop - 1.5 * limit) <= 1e-9 * stop


def of_user(limit: float, stop: float, typed: bool) -> dict:
    """A limit of the user's. Another stop line than the usual one says whether they typed it."""
    return {"limit": limit, "stop": stop, "by": "user", **({"given": typed} if typed or not usual(limit, stop) else {})}


def lower(entry: dict) -> tuple[float, float]:
    """The limit and stop line that count for warnings and new tasks: the lower of the user's and the lead's own."""
    own = entry.get("own") or entry
    return min(entry["limit"], own["limit"]), min(entry["stop"], own["stop"])


def day(at: float) -> str:
    then = time.localtime(at)
    return f"{then.tm_mday} {time.strftime('%b', then)}"


def speaker(who: str, said: str = "", standing: float | None = None, answer: str | None = None, goal: bool = False) -> str:
    """Who made a change, for the log and the decisions page."""
    name = {"user": "the user", "contact": "the user's contact", "lead": "the lead"}[who]
    if standing:
        return f"{name}, under the user's standing yes of {day(standing)}"
    if answer:
        return f"{name}, on the user's answer {answer}"
    if goal:
        return f"{name}, from the goal"
    return name + (f', who quotes: "{" ".join(said.split())}"' if said and who == "contact" else "")


def shown(agent: str, entry: dict | None) -> str:
    return "off" if not entry else f"{amount(agent, entry['limit'], False)}/{amount(agent, entry['stop'], False)}"


def spec_of(changes: list) -> str:
    return " ".join(f"{name}=" + ("off" if limit is None else f"{limit:.12g}" + (f"/{stop:.12g}" if stop else ""))
                    for name, limit, stop in changes)


def named(text: str, pools: dict) -> list:
    """The changes an answer or an option names, when it is nothing but changes."""
    try:
        return parse(re.split(r"[\s,]+", text.strip()), pools)
    except ValueError:
        return []


def record(old: dict | None, limit: float, stop: float | None) -> dict:
    """The user's limit after a change of theirs.

    Without a new stop line, the same limit keeps the one they had, and a lower one keeps a stop line they typed.
    """
    typed = stop is not None
    if not typed:
        same = old and old["by"] == "user" and (old["limit"] == limit or limit < old["limit"] and hard(old))
        stop, typed = (old["stop"], hard(old)) if same else (1.5 * limit, False)
    return of_user(limit, stop, typed)


def standing_for(run, name: str) -> dict | None:
    found = run.get("standing_yes", {}).get(name)
    return found if found and (not found.get("until") or time.time() < found["until"]) else None


def raised(run, name: str, old: dict, limit: float | None, stop: float | None) -> tuple[dict, dict] | None:
    """The limit after a raise that the user's standing yes covers, and that yes. None when it does not."""
    yes = standing_for(run, name)
    if not yes or limit is None:
        return None
    top = yes.get("stop") or math.inf
    wanted = stop if stop is not None else max(limit, min(1.5 * limit, top))
    if wanted > top or limit > top:
        return None
    return of_user(limit, wanted, hard(old)), yes


def loosens(old: dict | None, new: dict | None) -> bool:
    return bool(old and old["by"] == "user" and (not new or new["limit"] > old["limit"] or new["stop"] > old["stop"]
                                               or hard(old) and not hard(new)))


def loosened(before: dict, after: dict) -> bool:
    """Whether some limit or stop line was raised or taken off."""
    return any(name not in after or after[name]["limit"] > old["limit"] or after[name]["stop"] > old["stop"]
               for name, old in before.items())


def unquoted(run, changes: list) -> None:
    """Refuse a contact who quotes nothing and would loosen a limit of the user's that no standing yes covers."""
    for name, limit, stop in changes:
        old = run.get("limits", {}).get(name)
        new = None if limit is None else record(old, limit, stop)
        if loosens(old, new) and not raised(run, name, old, limit, stop):
            raise ValueError(f"This loosens the {name} limit of the user, {shown(run.config['pools'][name]['agent'], old)}. "
                             'Say what they told you: --said "their words".')


def answered(run, answer: str, changes: list) -> None:
    """The user's own answer must name exactly these changes, and be newer than their last word on each limit."""
    item = run.get("decisions", {}).get(answer) or {}
    if ((item.get("kind"), item.get("state"), item.get("by"), item.get("direct")) != ("spending", "settled", "user", True)
            or sorted(named(item["answer"], run.config["pools"])) != sorted(changes)):
        raise ValueError(f"{answer} does not allow this: it must be a question of kind spending that the user answered "
                         f"themself, with exactly this change as the answer, such as {spec_of(changes)}. The user can also "
                         "run `cortex orch limit` in their own terminal.")
    said = run.get("limits_said", {})
    for name, _, _ in changes:
        last = said.get(name)
        order = "seq" if item.get("seq") and last and last.get("seq") else "at"
        if last and item[order] <= last[order]:
            entry = run.get("limits", {}).get(name)
            raise ValueError(f"{answer} is older than the user's last change to {name}, made "
                             f"{time.strftime('%H:%M:%S', time.localtime(last['at']))}: it is now "
                             f"{shown(run.config['pools'][name]['agent'], entry)} (limit/stop line). The old answer no longer "
                             "applies. Keep to theirs.")


def change(run, changes: list, who: str = "user", by_user: bool = False, answer: str | None = None, said: str = "",
           start: bool = False, question: str | None = None) -> list[str]:
    """Apply parsed changes, all or none, and say what to tell whoever asked.

    `who` is "user", their "contact", or the "lead". `answer` names the user's answer the lead acts on, and
    `question` the one being settled with this change right now.
    """
    with run.tx(durable=True):
        kept, told = run.get("limits", {}), run.get("limits_told", {})
        new, notes, lines, theirs, under = dict(kept), [], [], [], []
        answer = answer and answer.upper()
        if who == "contact" and not said:
            unquoted(run, changes)
        if who == "lead" and answer:
            if all((record(kept.get(name), limit, stop) if limit is not None else None) == kept.get(name)
                   for name, limit, stop in changes) and sorted(named(
                       run.get("decisions", {}).get(answer, {}).get("answer", ""), run.config["pools"])) == sorted(changes):
                return [f"Already in force: {answer} was applied when the user gave it."]
            answered(run, answer, changes)
        for name, limit, stop in changes:
            old, agent = kept.get(name), run.config["pools"][name]["agent"]
            bound = old if old and old["by"] == "user" else None
            goal = who == "lead" and by_user and not answer
            if goal and (bound or name in run.get("limits_said", {})):
                wanted = record(bound, limit, stop) if limit is not None else None
                if wanted != bound:
                    raise ValueError(f"--by user is for a figure in the goal, and the user has since set {name} themself: it "
                                     f"is now {shown(agent, bound)} (limit/stop line). Keep to theirs."
                                     + ("\n" + refused(run, name, bound, limit, stop) if bound else ""))
                continue
            yes = None
            if who != "lead" or answer or goal:
                new[name] = None if limit is None else record(old, limit, stop)
                if who == "contact" and loosens(bound, new[name]) and not said:
                    new[name], yes = raised(run, name, bound, limit, stop)
                if not yes:
                    theirs.append(name)
            elif not bound:
                new[name] = None if limit is None else {"limit": limit, "stop": stop or 1.5 * limit, "by": "lead"}
            elif limit is None:
                if "own" not in bound:
                    raise ValueError(refused(run, name, bound, limit, stop))
                new[name] = {key: value for key, value in bound.items() if key != "own"}
                lines.append(f"{name} own line off by the lead")
                continue
            elif limit <= bound["limit"] and (stop is None or stop <= bound["stop"]):
                own = {"limit": limit, "stop": stop if stop is not None else min(1.5 * limit, bound["stop"])}
                new[name] = {key: value for key, value in bound.items() if key != "own"}
                if (own["limit"], own["stop"]) != (bound["limit"], bound["stop"]):
                    new[name]["own"] = own
                    notes.append(f"{name}: the user's limit stays {amount(agent, bound['limit'], False)}, stop line "
                                 f"{amount(agent, bound['stop'], False)}. {shown(agent, own)} is a line of your own beside it, "
                                 f"which only holds new tasks; take it away with: orch limit {name}=off")
                lines.append(f"{name} own line {shown(agent, own)} by the lead, the user's stays {shown(agent, bound)}")
                continue
            else:
                covered = raised(run, name, bound, limit, stop)
                if not covered:
                    raise ValueError(refused(run, name, bound, limit, stop))
                new[name], yes = covered
            by = speaker(who, said, yes and yes["at"], answer, goal)
            lines.append(f"{name} {shown(agent, new[name])} by {by}")
            if bound and new[name] and hard(bound) and not hard(new[name]):  # Only a raise of the user's does this.
                lost = f"the stop line of {amount(agent, new[name]['stop'], False)} is not one they typed, so it no longer shuts a lead"
                lines[-1] += f" ({lost})"
                notes.append(f"{name}: {lost}.")
            if yes:
                under.append(f"{name} raised from {shown(agent, bound)} to {shown(agent, new[name])} by {by}")
        new = {name: entry for name, entry in new.items() if entry}
        for name, _, _ in changes:
            old = kept.get(name)
            if not old or name not in new or lower(old) != lower(new[name]):
                told.pop(name, None)
        run.set("limits", new)
        run.set("limits_told", told)
        run.set("limits_changed", time.time())  # The supervisor reads again at its next tick.
        seq = run.log("limit", ", ".join(lines) or "unchanged")
        if theirs:
            through = "answer" if answer else "goal" if who == "lead" else who
            run.set("limits_said", {**run.get("limits_said", {}),
                                    **{name: {"seq": seq, "at": time.time(), "through": through} for name in theirs}})
            run.set("standing_yes", {name: yes for name, yes in run.get("standing_yes", {}).items() if name not in theirs})
            if who != "lead" and not start and not question:
                run.send("orch", "supervisor", f"{speaker(who, said).capitalize()} changed: {', '.join(lines)}. What was "
                                               "said about these limits before this no longer applies.")
        for text in under:
            run.alert(text)
    return notes


USE_UP = re.compile(r"use-up (claude|codex) until reset")


def use_up(run, agent: str, who: str = "user", said: str = "", answer: str | None = None, off: bool = False,
           question: str | None = None) -> str:
    """Record, or take back, the user's word to use up what is left of one provider's week.

    It lifts what is kept free, the steps and racing, until the reset known now. A stop line still holds. Only the
    user says it: the lead acts on their answer, newer than their last word on it. `question` is the one being
    settled with this right now.
    """
    with run.tx(durable=True):
        heard = run.get("use_up_said", {}).get(agent)
        if who == "lead":
            item = run.get("decisions", {}).get((answer or "").upper()) or {}
            found = USE_UP.fullmatch(" ".join(str(item.get("answer", "")).split()).lower())
            if off or (item.get("kind"), item.get("state"), item.get("by"), item.get("direct")) != (
                    "spending", "settled", "user", True) or not found or found[1] != agent:
                raise ValueError("Only the user says use-up, and takes it back. They run `cortex orch pace --use-up "
                                 f"{agent} --until reset --run {run.name}`, or answer a spending question with exactly "
                                 f"`use-up {agent} until reset`, which applies by itself.")
            if heard and item.get("seq", 0) <= heard["seq"]:
                if (run.get("use_up") or {}).get(agent):
                    return f"Already in force: {answer.upper()} was applied when the user gave it."
                raise ValueError(f"{answer.upper()} is older than the user's last word on using {agent} up. Keep to theirs.")
        elif who == "contact" and not said and not off and not question:
            raise ValueError('Only the user says use-up. Say what they told you: --said "their words".')
        now, kept = time.time(), dict(run.get("use_up") or {})
        if off:
            kept.pop(agent, None)
            told = f"{agent}: use-up is off"
        else:
            until = policy.window(run.usage(agent), "seven_day", now)[1]
            if not until or until <= now:
                raise ValueError(f"When {agent}'s week resets is not known, so there is no telling how long this would hold. "
                                 "A reading comes with its next turn; say it again then.")
            through = "answer" if question or answer else who
            kept[agent] = {"until": until, "at": now, "through": f"said by {speaker(who, said)}", "words": said}
            told = f"{agent}: using it up until {time.strftime('%a %H:%M', time.localtime(until))}"
        run.set("use_up", kept)
        seq = run.log("limit", f"{told}, by {speaker(who, said, answer=answer or question)}")
        run.set("use_up_said", {**run.get("use_up_said", {}), agent: {"seq": seq, "at": now}})
        if who != "lead" and not question:
            run.send("orch", "supervisor", f"{speaker(who, said).capitalize()} said: {told}.")
    return told


def stand(run, specs: list[str], who: str, said: str, until: str | None) -> list[str]:
    """Record, or take back, the user's standing yes: the lead may then raise a pool up to it without asking."""
    pools, ends = run.config["pools"], None
    if who == "lead":
        raise ValueError("Only the user gives a standing yes, in their own terminal or through their contact.")
    if who == "contact" and not said:
        raise ValueError('Say what the user told you: --said "their words".')
    if until:
        try:
            ends = time.mktime(time.strptime(until, "%Y-%m-%d")) + 86400  # Through that day.
        except ValueError as exc:
            raise ValueError("--until takes a date, such as 2027-01-31.") from exc
        if ends <= time.time():
            raise ValueError(f"{until} is past.")
    found = {}
    for spec in specs:
        name, _, value = spec.partition("=")
        if name not in pools:
            raise ValueError(f"No pool '{name}'. Choose from: {', '.join(pools)}")
        found[name] = None if value == "off" else {"stop": None if value == "any" else number(value)}
    if not found:
        raise ValueError('Name what the yes covers: --standing sonnet=50M opus=any, or sonnet=off.')
    with run.tx(durable=True):
        kept = run.get("standing_yes", {})
        lines = []
        for name, yes in found.items():
            if yes is None:
                kept.pop(name, None)
                lines.append(f"no standing yes for {name}")
                continue
            top = "any figure" if yes["stop"] is None else amount(pools[name]["agent"], yes["stop"], False)
            lines.append(f"standing yes for {name} up to {top}" + (f" until {until}" if until else " for this run"))
        seq = run.log("limit", f"{', '.join(lines)} by {speaker(who, said)}")
        for name, yes in found.items():
            if yes is not None:
                kept[name] = {**yes, "until": ends, "words": said, "seq": seq, "at": time.time(), "through": who}
        run.set("standing_yes", kept)
        run.send("orch", "supervisor", f"{speaker(who, said).capitalize()}: {', '.join(lines)}. Within that, raise with "
                                       "`orch limit` and do not ask.")
    return [f"{line[0].upper()}{line[1:]}." for line in lines]


def refused(run, name: str, old: dict, limit: float | None, stop: float | None) -> str:
    agent = run.config["pools"][name]["agent"]
    was, stops = (amount(agent, old[part], False) for part in ("limit", "stop"))
    wanted = spec_of([(name, limit, stop)])
    return (f"The {name} limit ({was}, stop line {stops}) is the user's. Only they loosen it. Ask them:\n"
            f'  orch ask "Change the {name} limit of {was}: {wanted}?" --kind spending \\\n'
            f'    --option "{wanted}: for the work left fits, against it spends more" \\\n'
            '    --option "keep: for nothing more is spent, against work waits or moves" \\\n'
            f'    --pick keep --why "..." --undo "set the old limit again" --only-you "it spends more than you allowed"\n'
            f"If they answer it with {wanted}, that applies by itself.\n"
            f"They can also run `cortex orch limit {wanted}` in their own terminal, or give a standing yes there.")


# -- reading ----------------------------------------------------------------
def read(panes: list[dict], status: str, config: dict, before: dict | None = None, cache: dict | None = None) -> dict:
    """What each model of this run has used, as weighted tokens: all of it, and the lead's part.

    Each log has its own part, which a new reading of it replaces and a log that cannot be read keeps. A reading
    with anything missing keeps the time of the last whole one.
    """
    import spend

    before = before or {}
    codex = spend.codex_logs() if any(pane.get("agent") == "codex" for pane in panes) else {}
    sources = spend.sources_of(panes, codex, [])
    found = {pane["name"] for sharing in sources.values() for pane in sharing}
    # A pane with no turn yet has no log to miss: Claude reports its context after one, and Codex's ID comes from its file.
    lost = any(pane["name"] not in found and (pane.get("tokens") or pane.get("agent") == "codex" and pane.get("session"))
               for pane in panes)
    weights = config.get("spend_weights") or spend.WEIGHTS
    # For a model with no weights of its own, such as an older one of a pool's family.
    usual = {key(pool): spend.weight_of(weights, pool.get("model") or "") for pool in config["pools"].values()}
    parts, unweighted, missed, counted = dict(before.get("parts", {})), 0, Counter(), set()
    for source, sharing in sorted(sources.items()):
        part, unread = defaultdict(lambda: [0, 0]), []
        for vendor, pane, model, _, counts, _ in spend.attributed({source: sharing}, status, missed, unread,
                                                                  cache=cache, counted=counted):
            name = f"{vendor}/{family(model)}"
            weight = spend.weight_of(weights, model) or usual.get(name)
            if not weight:
                unweighted += 1
                continue
            cost = sum(w * n for w, n in zip(weight, counts))
            part[name][0] += cost
            if pane.get("role") == "orch":
                part[name][1] += cost
        if unread:
            lost = True
        else:
            parts[str(source[1])] = dict(part)
    use = defaultdict(lambda: [0, 0])
    for part in parts.values():
        for name, pair in part.items():
            use[name] = [a + b for a, b in zip(use[name], pair)]
    floor = bool(lost or unweighted or any(n for why, n in missed.items() if why != spend.OUTSIDE)
                 or not all(os.access(path, os.R_OK) for path in parts))
    now = time.time()
    return {"at": before.get("at") if floor else now, "checked": now, "use": dict(use), "parts": parts, "floor": floor}


def refresh(run, cache: dict | None = None) -> dict:
    """Read this run's logs now and keep the result in its state."""
    found = read(run.rows("SELECT * FROM panes"), run.get("status"), run.config, run.get("limits_use"), cache)
    run.set("limits_use", found)
    return found


# -- showing ----------------------------------------------------------------
def rows(config: dict, limits: dict, reading: dict | None) -> list[dict]:
    pools, found = config["pools"], []
    for name, limit in limits.items():
        pool = pools[name]
        used, lead = (units(pool["agent"], n) for n in (reading or {}).get("use", {}).get(key(pool), (0, 0)))
        most, stop = lower(limit)
        found.append({"pool": name, "agent": pool["agent"], "unit": "credits" if pool["agent"] == "codex" else "weighted tokens",
                      **limit, "limit": most, "stop": stop, "theirs": (limit["limit"], limit["stop"]),
                      "binds": limit["stop"] if hard(limit) else None,
                      "used": used if reading else None, "lead": lead if reading else None,
                      "percent": 100 * used / most if reading else None,
                      "left": max(0, most - used) if reading else None,
                      "with": [other for other, more in pools.items() if other != name and key(more) == key(pool)],
                      "read_at": (reading or {}).get("at"), "floor": bool((reading or {}).get("floor"))})
    return found


def age(at: float) -> str:
    minutes = int((time.time() - at) // 60)
    return f"read {minutes}m ago" if minutes else "read just now"


def line(row: dict) -> str:
    say = lambda name, unit=False: amount(row["agent"], row[name], unit)  # noqa: E731
    if row["used"] is None:
        return f"{row['pool']}: use not read yet; limit {say('limit', True)}, stops at {say('stop')}"
    unknown = "" if row["read_at"] else "use not known yet, at least "
    text = (f"{row['pool']}: {unknown}{say('used')} of {say('limit', True)} ({row['percent']:.0f}%), {say('left')} left, "
            f"stops at {say('stop')}; the lead's {say('lead')}")
    if row.get("own") and row["by"] == "user":
        limit, stop = (amount(row["agent"], n, False) for n in row["theirs"])
        text += f"; a line the lead set, under the user's {limit} (stop line {stop})"
    if row["with"]:
        text += f"; counted together with {', '.join(row['with'])}, which runs the same model"
    if row["floor"] and row["read_at"]:
        text += "; at least this much, as not all could be read"
    return f"{text} ({age(row['read_at']) if row['read_at'] else 'never read whole'})"


def current(run) -> list[dict]:
    return rows(run.config, run.get("limits", {}), run.get("limits_use"))


def short(run) -> str:
    """The limits in one line, for `orch capacity`."""
    found = current(run)
    said = ", ".join(f"{row['pool']} " + ("at least " if row["used"] is not None and row["floor"] else "")
                     + (f"{row['percent']:.0f}% of " if row["used"] is not None else "? of ")
                     + amount(row["agent"], row["limit"]) for row in found)
    read_at = next((row["read_at"] for row in found if row["read_at"]), None)
    return f"limits: {said} ({age(read_at) if read_at else 'not read yet'}; subagents not counted)" if found else ""


# -- warning and stopping ---------------------------------------------------
def reached(used: float, line: float) -> bool:
    """Rounded, so that exactly the line counts whatever binary fractions make of it."""
    return round(used - line, 6) >= 0


def warn(run) -> list[str]:
    """The message now owed to the lead: the highest line newly reached by each limit, and one question for them all."""
    said = []
    with run.tx():
        told = run.get("limits_told", {})
        for row in current(run):
            if row["used"] is None:
                continue
            level = (3 if reached(row["used"], row["stop"]) else 2 if round(row["used"] - row["limit"], 6) > 0
                     else 1 if reached(row["used"], 0.8 * row["limit"]) else 0)
            if level > told.get(row["pool"], 0):
                told[row["pool"]] = level
                said.append(f"Spending: {row['pool']} {WARNINGS[level]}.\n{line(row)}. {NOTE}")
        run.set("limits_told", told)
    return ["\n\n".join([*said, *filter(None, [question(run)])])] if said else []


def running_out(run) -> list[dict]:
    """The limits of the user's at 80% or more: those only they can raise."""
    return [row for row in current(run) if row["by"] == "user" and row["used"] is not None
            and reached(row["used"], 0.8 * row["theirs"][0])]


def rounded(number: float) -> float:
    """Up, to two figures."""
    step = 10 ** (math.floor(math.log10(number)) - 1)
    return math.ceil(number / step - 1e-9) * step


def to_finish(run, row: dict) -> tuple[float | None, str]:
    """What this limit would have to be to reach the end of the job, roughly, and how that was found."""
    pools, wanted = run.config["pools"], key(run.config["pools"][row["pool"]])
    say = lambda number: amount(row["agent"], number, False)  # noqa: E731
    tasks = [task for task in run.tasks() if task["status"] != "cancelled"
             and key(pools[task["pool"]], task["model"]) == wanted]
    waiting = [task for task in tasks if task["status"] in ("queued", "running", "parked", "blocked")]
    begun = sum(has_run(run, task["num"]) for task in tasks)
    costs_before = [units(row["agent"], cost["weighted"]) for cost in costs(run.dir.parent)
                    if family(cost["model"]) == wanted.partition("/")[2]]
    each = statistics.median_low(costs_before) if costs_before else row["used"] / begun if begun else None
    if waiting and not each:
        return None, f"{say(row['used'])} used and {len(waiting)} open task(s) of unknown cost: judge the figure yourself"
    needs = 1.2 * (row["used"] + len(waiting) * (each or 0))  # A fifth to spare: reviews and reworks cost too.
    figure = max(rounded(needs) if needs else 0, row["theirs"][0])
    how = f"{say(row['used'])} used" + (f", {len(waiting)} open task(s) at about {say(each)} each" if waiting else "")
    return figure, f"about {say(figure)} to the end of the job ({how}, and a fifth to spare)"


def question(run) -> str:
    """One question for every limit of the user's that is running out, with the figures filled in."""
    found = running_out(run)
    if not found:
        return ""
    lines, specs = [], []
    for row in found:
        figure, how = to_finish(run, row)
        lines.append(f"  {row['pool']}: {how}")
        specs.append(f"{row['pool']}=" + (amount(row["agent"], figure, False) if figure else "?"))
    wanted = " ".join(specs)
    covered = [row["pool"] for row in found if standing_for(run, row["pool"])]
    if len(covered) == len(found):
        return "\n".join([f"The user's standing yes covers {', '.join(covered)}: raise with `orch limit {wanted}`, and do "
                          "not ask.", *lines])
    return "\n".join([
        "One question for all limits that are running out, not one each. Judge these figures, then ask once:", *lines,
        f'  orch ask "Raise the limits to finish: {wanted}?" --kind spending --option "{wanted}: for the job can finish, '
        'against it spends more" --option "keep: for nothing more is spent, against work waits or moves" --pick ... '
        '--why "..." --undo "set the old limits again" --only-you "it spends more than you allowed"'])


def check_question(run, options: list[str]) -> str:
    """Why a spending question about limits should not be asked as it is, or ''."""
    pools = run.config["pools"]
    changes_of = lambda option: named(option.partition(": ")[0], pools)  # noqa: E731 - an option's name, not its case.
    proposed = [found for found in map(changes_of, options) if found]
    if not proposed:
        return ""
    pending = [key_ for key_, item in run.get("decisions", {}).items() if item["state"] == "open"
               and item.get("kind") == "spending"
               and any(map(changes_of, item.get("options", [])))]
    if pending:
        return (f"{pending[0]} already asks about limits, and the user gets one question for all of them. Wait for it, or "
                f'take it back (orch settle {pending[0]} --by moot --why "...") and ask again with every limit.')
    names = {name for found in proposed for name, _, _ in found}
    missing = [row["pool"] for row in running_out(run) if row["pool"] not in names]
    if missing:
        return f"One question for all limits that are running out. Also name {', '.join(missing)}.\n{question(run)}"
    held = run.get("limits", {})
    raises = [(name, limit, stop) for found in proposed for name, limit, stop in found
              if limit is not None and name in held and limit > held[name]["limit"]]
    if raises and all(raised(run, name, held[name], limit, stop) for name, limit, stop in raises):
        return f"The user's standing yes covers this, so do not ask: orch limit {spec_of(raises)}"
    return ""


def shut(run, share: float = 1.0) -> dict[str, str]:
    """Model key to the pool whose stop line, given by the user, its use has reached (or that share of it)."""
    return {key(run.config["pools"][row["pool"]]): row["pool"] for row in current(run)
            if row["binds"] and row["used"] is not None and reached(row["used"], share * row["binds"])}


# -- the plan's own allowance ---------------------------------------------
WINDOWS = (("five_hour", "5-hour"), ("seven_day", "weekly"))


def note_plan(run, agent: str, reading: dict) -> None:
    """Keep what the plan's windows read at the run's first reading and last, so their use since then can be said."""
    now = time.time()
    with run.tx():
        kept = run.get("plan_use") or {}
        mine = dict(kept.get(agent, {}))
        for window, _ in WINDOWS:
            found = reading.get(window) or {}
            percent, resets = found.get("used_percentage"), found.get("resets_at")
            if percent is None or (resets and now >= resets):
                continue  # Unknown, or an old pane's reading of a window that is over.
            before = mine.get(window)
            if not before:
                mine[window] = {"base": percent, "last": percent, "resets_at": resets, "carried": 0, "reset": False}
            elif resets and before["resets_at"] and resets > before["resets_at"] + 600:  # A new window.
                mine[window] = {"base": 0, "last": percent, "resets_at": resets, "reset": True,
                                "carried": before["carried"] + before["last"] - before["base"]}
            elif not resets or not before["resets_at"] or resets > before["resets_at"] - 600:
                # An idle pane repeats an old, lower figure, and within a window use only grows.
                mine[window] = {**before, "last": max(before["last"], percent), "resets_at": before["resets_at"] or resets}
        if mine != kept.get(agent, {}):
            run.set("plan_use", {**kept, agent: mine})


def others(panes: list[dict], reading: dict | None, agent: str) -> bool:
    """Whether a session on this machine that is not this run's has been active since the run began."""
    import spend

    mine = [pane for pane in panes if pane.get("agent") == agent]
    if not mine:
        return False
    since = min(pane["started"] for pane in panes)
    if agent == "claude":
        own = {Path(pane["transcript"]).resolve() for pane in mine if pane.get("transcript")}
        own |= {Path(path).resolve() for path in (reading or {}).get("parts", {})}
        if any(not pane.get("transcript") and pane.get("tokens") for pane in mine):
            return False  # One of ours cannot be told from a stranger's.
        root = Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude") / "projects"
        logs = [path for path in root.glob("*/*.jsonl") if path.resolve() not in own]
    else:
        own = {pane.get("session") for pane in mine}
        if None in own or "" in own:
            return False
        logs = [path for ident, paths in spend.codex_logs().items() if ident not in own for path in paths]
    for path in logs:
        try:
            if path.stat().st_mtime < since:
                continue
            with path.open(encoding="utf-8", errors="replace") as handle:
                if agent != "codex" or '"subagent"' not in handle.readline():  # A helper of one of our own.
                    return True
        except OSError:
            continue
    return False


def plan_text(plan: dict, panes: list[dict], reading: dict | None, limited: set[str] = frozenset()) -> list[str]:
    """For each provider the run used or limits: the share of its plan's two windows used since the run began."""
    found = []
    for agent in sorted(({pane["agent"] for pane in panes} | limited) & {"claude", "codex"}):
        mine, parts, reset = plan.get(agent, {}), [], False
        for window, label in WINDOWS:
            if window in mine:
                entry = mine[window]
                parts.append((f"{entry['carried'] + entry['last'] - entry['base']:.0f}%", label))
                reset = reset or entry["reset"]
        if not parts:
            found.append(f"{agent}: plan usage not known yet")
            continue
        (first, label), *rest = parts
        text = f"{agent}: since the run began, {first} of the plan's {label} allowance"
        text += f" and {rest[0][0]} of its {rest[0][1]} one" if rest else "; the other window is not known yet"
        if reset:
            text += " (a window reset since, so at least this much)"
        if others(panes, reading, agent):
            text += "; other sessions on this machine used it too"
        found.append(text)
    return found


def plan_lines(run) -> list[str]:
    return plan_text(run.get("plan_use") or {}, run.rows("SELECT * FROM panes"), run.get("limits_use"),
                     {run.config["pools"][name]["agent"] for name in run.get("limits", {})})


def stopped(run) -> dict[str, str]:
    """Model key to the limited pool whose stop line its use has reached."""
    return {key(run.config["pools"][row["pool"]]): row["pool"] for row in current(run)
            if row["used"] is not None and reached(row["used"], row["stop"])}


def stopped_pools(run) -> set[str]:
    at = stopped(run)
    return {name for name, pool in run.config["pools"].items() if key(pool) in at} if at else set()


def has_run(run, num: int, since: float = 0.0) -> bool:
    """Whether a pane was really opened for the task since then: not one that tmux could not place."""
    return bool(run.row("SELECT 1 AS found FROM panes WHERE task=? AND started>=? AND NOT (pane_id='' AND status='dead')",
                        num, since))


def started_here(run, num: int) -> bool:
    """Whether it has started where it is now: what ran before a move away from a decline or refusal does not count."""
    import refusal

    return has_run(run, num, max((stop.get("moved", 0) for stop in refusal.stops(run.get, num)), default=0))


def waits(run, task: dict) -> str | None:
    """The pool at its stop line that keeps this task from a first start, or None."""
    at = stopped(run)
    if not at or started_here(run, task["num"]):
        return None  # What has started before may go on.
    return at.get(key(run.config["pools"][task["pool"]], task["model"]))


# -- what work cost before --------------------------------------------------
def costs(folder) -> list[dict]:
    """The rows of `costs.json` in the folder of all runs. A missing or broken file means nothing known."""
    try:
        found = json.loads((folder / "costs.json").read_text(encoding="utf-8"))
        return [row for row in found if isinstance(row, dict) and isinstance(row.get("weighted"), (int, float))
                and all(isinstance(row.get(name), str) for name in ("run", "task", "kind", "model"))]
    except (OSError, ValueError, TypeError, RecursionError):
        return []


def keep_costs(folder, ledger_rows: list[dict]) -> None:
    """Put the accepted tasks of these ledger rows into `costs.json`, over what it had of them."""
    from store import write_atomic

    new = [{"run": row["run"], "task": row["task"], "kind": row["work_kind"], "model": row["model"],
            "weighted": row["weighted"]} for row in ledger_rows
           if row["status"] == "accepted" and row.get("work_kind") and row.get("model") and row.get("weighted") is not None]
    if new:
        kept = {(row["run"], row["task"]): row for row in [*costs(folder), *new]}
        write_atomic(folder / "costs.json", json.dumps(list(kept.values())))


def record_costs(run) -> None:
    """The rows of one run, as `orch finish` writes them."""
    import ledger
    import spend

    data = ledger.read_run(run.dir)
    used, _ = ledger.usage(data, spend.codex_logs())
    keep_costs(run.dir.parent, [ledger.build_row(data, num, used) for num in sorted(data["tasks"])])


def before_text(run, agent: str, model: str, kind: str) -> str:
    found = [units(agent, row["weighted"]) for row in costs(run.dir.parent)
             if row["kind"] == kind and family(row["model"]) == family(model)]
    if not found:
        return f"Nothing is known of what {kind} tasks on {family(model)} cost before."
    return (f"{kind} tasks on {family(model)} before: {len(found)}, the middle one "
            f"{amount(agent, statistics.median_low(found), False)}, lowest {amount(agent, min(found), False)}, "
            f"highest {amount(agent, max(found))}.")


def before_queue(run, name: str, model: str | None, kind: str, num: int | None = None) -> str:
    """What `add` and `move` say first when the pool has a limit. No forecast. It reads no logs."""
    pool = run.config["pools"][name]
    said = [f"{line(row)}. {NOTE}\n{before_text(run, pool['agent'], model or pool.get('model'), kind)}"
            for row in current(run) if row["pool"] == name]
    at = stopped(run).get(key(pool, model))
    if at and not (num and started_here(run, num)):
        said.append(f"{at} is at its stop line: the task will wait.")
    return "\n".join(said)


def table(run, reading: dict | None) -> str:
    """`orch limit` with nothing to set."""
    found, plan = rows(run.config, run.get("limits", {}), reading), plan_lines(run)
    yes = [f"Standing yes: {name} up to " + ("any figure" if not entry["stop"] else
                                             amount(run.config["pools"][name]["agent"], entry["stop"], False))
           + (f', in the words "{entry["words"]}"' if entry["words"] else "")
           for name in run.get("standing_yes", {}) if (entry := standing_for(run, name))]
    if not found:
        return "\n".join(["No limits are set. Set one with: orch limit astra=40 sonnet=2.5M", *yes, *plan])
    out = [*plan, NOTE]
    for row in found:
        pool = run.config["pools"][row["pool"]]
        kinds = sorted({item["kind"] for item in costs(run.dir.parent) if family(item["model"]) == family(pool["model"])})
        out.append(f"{line(row)}; set by the {row['by']}")
        out += [f"  {before_text(run, pool['agent'], pool['model'], kind)}" for kind in kinds] or ["  No past costs are known."]
    return "\n".join([*out, *yes])
