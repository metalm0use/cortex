"""Who leads the run, and how that changes.

One record on disk names the lead. Only the supervisor and `orch ack` change it,
in one step each, so there are never two leads. A new lead's name is written
down before its pane opens, so a crash at any point leaves something to go on.
"""

from __future__ import annotations

import time
from pathlib import Path

import limits
import panes
import policy
from store import LIVE, Run

ACK_TIMEOUT = 240       # a successor that has gone quiet must have taken over within this time
ACK_CAP = 900           # and a busy one within this
PROVE = 600             # the old lead stays open this long, unless the new one closes it sooner
MAX_FAILURES = 3        # lost leads and failed handovers in an hour before asking the user
CLOSE_GRACE = 15
STOP_WAIT = 300         # a lead that is shut and whose turn goes on is closed after this
WAIT_IN_PANE = 600      # a shut lead with nowhere to go waits in its pane this long at most; longer means sleep
SETTLED = 60            # a candidate must have been fit this long before a sleeping run wakes
SETTLED_AGAIN = 1800    # and this long if it went back to sleep within QUICK of waking
QUICK = 600
FOLLOW_UP = 600         # a run the user called stays called this long after their last word, or its answer
NEAR = 0.9              # of a stop line: hand over while there is still something to do it with


def lead(run: Run) -> dict | None:
    pane = run.pane(run.get("orch"))
    return pane if pane and pane["status"] in LIVE else None


def marker(run: Run, name: str) -> str:
    """Opens an orch's first prompt, so its Codex session file can be recognised."""
    return f"You are {name} of run {run.name}."


def take_lead(run: Run, name: str, why: str) -> None:
    with run.tx():
        old = run.get("orch")
        run.set("orch", name)
        run.set("term", run.get("term", 0) + 1)
        run.set("pace", None)  # Each lead sets its own.
        run.set("advised", 0)
        run.set("warm", None)  # Rings to keep a session cached count for one lead.
        run.release_mail()
        run.log("lead", f"{old or 'nobody'} -> {name}: {why}")


# -- which provider ---------------------------------------------------------
def avoided(run: Run) -> dict:
    """Until when each provider that keeps failing is left alone. An older run has one on disk, as agent and until."""
    found = run.get("avoid") or {}
    return {found["agent"]: found["until"]} if "agent" in found else found


def avoid(run: Run, agent: str, now: float) -> None:
    """Leave a provider alone for an hour. A running hour stays as it is, since one stall is seen at every pass."""
    with run.tx():
        found = avoided(run)
        if now >= found.get(agent, 0):
            run.set("avoid", {**found, agent: now + 3600})


def lead_worked(run: Run, pane: dict) -> None:
    """A lead turn that ended well shows its provider works, so it must not be told to leave once another frees up."""
    with run.tx():
        found = avoided(run)
        if run.get("orch") == pane["name"] and found.pop(pane["agent"], None):
            run.set("avoid", found)


def standing(run: Run, agent: str, now: float) -> int:
    """2 is fit to lead, 1 is racing through its window, 0 cannot."""
    if now < avoided(run).get(agent, 0):
        return 0
    return policy.standing(run.usage(agent), now)


def chosen(run: Run) -> dict:
    """The orch the run was started with."""
    choice = dict(run.config["orch"])
    return {**run.config["pools"][choice.pop("pool")], **choice}


def lead_spec(run: Run, agent: str) -> dict:
    """What the lead on this provider really runs: its pane's model, else the likeliest one."""
    pane, own = lead(run), chosen(run)
    if pane and pane["agent"] == agent and pane.get("model"):
        return {"agent": agent, "model": pane["model"]}
    if own["agent"] == agent:
        return own
    return next((pool for pool in run.config["pools"].values() if pool["agent"] == agent), {"agent": agent})


def may_lead(run: Run, spec: dict, now: float, called: bool | None = None) -> tuple[str, str]:
    """The one place that says who may lead: "fit", "tight" or "shut", and why.

    A lead counts against the model it runs, `spec`. Shut cannot take over, and no lead is started or kept. Tight
    stays only while nobody is fit. While the user has called, tight counts as fit and what is kept free for their
    own chats is open to the lead, as talking to one's own run is what it is for.
    """
    if pool := past_stop(run, spec):
        return "shut", f"the user's stop line on {pool} is reached"
    agent, called = spec["agent"], run.get("called") if called is None else called
    usage = run.usage(agent)
    state, why = policy.lead_state({**usage, "reserve": 0} if called else usage, now)
    if state == "shut":
        return state, f"{agent}: {why}"
    if now < avoided(run).get(agent, 0):
        state, why = "tight", f"{agent} keeps failing"
    elif pool := limits.shut(run, NEAR).get(limits.key(spec)):
        state, why = "tight", f"{pool} is at {NEAR:.0%} of the user's stop line"
    elif state == "tight":
        why = f"{agent}: {why}"
    return ("fit", "") if called or state == "fit" else (state, why)


def past_stop(run: Run, spec: dict) -> str | None:
    """The pool whose stop line, given by the user, keeps this model from leading."""
    return limits.shut(run).get(limits.key(spec))


def shut(run: Run, pane: dict) -> bool:
    """Whether this lead gets no more turns. A sign-out is left to whoever watches the sign-ins."""
    return not run.get(f"signed_out.{pane['agent']}") and may_lead(run, pane, time.time())[0] == "shut"


def staying(run: Run, pane: dict) -> bool:
    """Whether this lead is open only for the user's follow-up, so the engine asks nothing of it."""
    return bool(run.get("called")) and may_lead(run, pane, time.time(), called=False)[0] == "shut"


def has_room(run: Run, who: str | dict, now: float) -> bool:
    """Whether a lead may move there, or stay: a provider's name stands for the lead's own model on it."""
    return may_lead(run, lead_spec(run, who) if isinstance(who, str) else who, now)[0] == "fit"


def candidates(run: Run) -> list[dict]:
    """The chosen orch, then the pools that judge. They come without the chosen one's own model or effort settings."""
    own, pools = chosen(run), run.config["pools"]
    others = [pools[name] for name in run.config["judges"] if not pools[name].get("off")]
    if run.config.get("one_vendor"):
        others = [pool for pool in others if pool["agent"] == own["agent"]]
    # A Codex lead would sit at a trust question that only the user can answer, until a worker's answer or theirs settles it.
    if run.config.get("codex_untrusted") and not panes.codex_trusts(Path(run.config["cwd"])):
        others = [pool for pool in others if pool["agent"] != "codex"]
    return [own, *others]


def spec_for_lead(run: Run, now: float) -> dict | None:
    """Who should lead now: the chosen orch while it is fit, else the best of the others. None when nobody can."""
    found = candidates(run)
    states = [may_lead(run, spec, now)[0] for spec in found]
    if states[0] == "fit":
        return found[0]
    fit = [spec for spec, state in zip(found, states) if state == "fit"]
    if fit:  # Not one that races through its window, if another does not.
        return max(fit, key=lambda spec: standing(run, spec["agent"], now))
    return next((spec for spec, state in zip(found, states) if state == "tight"), None)


def way_out(run: Run, agent: str, now: float) -> dict | None:
    """Where a lead on this provider should hand over to, if anywhere.

    A lead that is not fit leaves for one that is. One that only stands in for the chosen orch also goes back
    once the chosen one is fresh. Racing alone moves nobody.
    """
    mine, spec = lead_spec(run, agent), spec_for_lead(run, now)
    if not spec or limits.key(spec) == limits.key(mine) or may_lead(run, spec, now)[0] != "fit":
        return None
    if not has_room(run, mine, now):
        return spec
    own = chosen(run)
    fresh = standing(run, own["agent"], now) == 2 and policy.fresh(run.usage(own["agent"]), now)
    return spec if limits.key(spec) == limits.key(own) and fresh else None


# -- changing the lead ------------------------------------------------------
def too_many(run: Run, now: float) -> bool:
    recent = [at for at in run.get("orch_crashes", []) if now - at < 3600] + [now]
    run.set("orch_crashes", recent)
    return len(recent) > MAX_FAILURES


def replace(watch, why: str, counted: bool = True) -> None:
    """Take the job from the lead, then close its pane, then arrange the next one. In that order."""
    run, now = watch.run, watch.now
    with run.tx():
        old, proving = run.pane(run.get("orch")), run.get("proving") or {}
        rotation = run.get("rotation") or {}
        run.set("orch", None)
        run.set("proving", None)
        run.log("lead", f"{old['name'] if old else 'the orch'} lost the job: {why}")
        previous = run.pane(proving.get("old"))
        successor = run.pane(rotation.get("to"))
        if successor and successor["status"] in LIVE:
            pass  # Already on its way, and it will take over by itself.
        elif counted and too_many(run, now):
            run.set("want_orch", None)
            run.set("rotation", None)
            run.need("orch", "The orch keeps failing. Tell the agent you talk to to resume the run; panes/*/last-screen.txt "
                             "says why. Last resort: `cortex orch resume`.")
        elif previous and previous["status"] in LIVE and proving.get("fit") and has_room(run, previous, now):
            run.set("rotation", None)
            run.set_pane(previous["name"], status="idle", seen=now, blocks=0, warned=0, rang=0)
            take_lead(run, previous["name"], "the new orch failed before it had proved itself")
            watch.tell(f"You are the orch again, because your successor failed: {why}. Run `orch brief`, carry on, and hand "
                       "over again at the next clean boundary.")
        else:
            run.set("rotation", None)
            run.set("want_orch", {"why": why})
    if old and old["status"] in LIVE:
        if old["pane_id"]:
            watch.save_screen(old)
        watch.close(old, "dead")


def rotation_failed(watch, why: str) -> None:
    run = watch.run
    run.set("rotation", None)
    run.log("rotate", f"failed: {why}")
    if not lead(run):
        return  # The next pass starts a fresh one from disk.
    watch.tell(f"Rotation failed: {why}. You are still the orch. Carry on, and try again at the next boundary.")
    if too_many(run, watch.now):
        run.need("orch", f"Handing over to a new orch keeps failing: {why}. The current one carries on. Tell the agent you talk "
                        "to if it stops. To look yourself: cortex orch attach")


def ended(watch, pane: dict) -> None:
    """An orch pane closed."""
    run, rotation = watch.run, watch.run.get("rotation") or {}
    if pane["name"] != run.get("orch"):
        if rotation.get("to") == pane["name"]:
            rotation_failed(watch, "the successor exited before taking over")
        return
    if pane["exit_code"] == 0 and not rotation and not run.get("proving"):
        # A clean exit was somebody's choice. Workers finish, nothing new is decided.
        run.need("orch", "The orch was closed, so nothing new is decided. Tell the agent you talk to to resume the run, "
                         "which starts a new one. Last resort: `cortex orch resume`.")
        return
    replace(watch, "the previous orch crashed")


def open_orch(watch, name: str, prompt: str) -> None:
    run = watch.run
    if not (found := spec_for_lead(run, watch.now)):
        raise RuntimeError("no pool can lead now")
    spec = {**found, "role": "orch"}
    panes.launch(run, name, spec, f"{marker(run, name)} {prompt}", run.config["cwd"])


def new_name(run: Run) -> str:
    generation = run.get("generation", 0) + 1
    run.set("generation", generation)
    return f"orch-g{generation}"


def stop_lead(watch) -> None:
    """Close a lead that is shut, once its turn ends, or after a while if the turn goes on.

    One that only ran out of usage for a few minutes, with nobody to take over, waits in its pane.
    """
    run, pane = watch.run, lead(watch.run)
    if not pane or not shut(run, pane):
        run.set("shut_lead", None)
        return
    why = may_lead(run, pane, watch.now)[1]
    successor = run.pane((run.get("rotation") or {}).get("to"))
    if successor and successor["status"] in LIVE and not shut(run, successor):
        return  # It takes over by itself, and the old lead gets no more turns.
    if not past_stop(run, pane) and not spec_for_lead(run, watch.now):
        until = outlook(run, watch.now)[1]
        if until and until - watch.now <= WAIT_IN_PANE + SETTLED:
            return
    since = run.get("shut_lead") or {}
    if since.get("pane") != pane["name"]:
        since = {"pane": pane["name"], "at": watch.now}
        run.set("shut_lead", since)
    if pane["status"] not in ("starting", "busy") or watch.now - since["at"] >= STOP_WAIT:
        said = f"the user's stop line on {past_stop(run, pane)}" if past_stop(run, pane) else f"its end of usage ({why})"
        replace(watch, f"the lead before you reached {said}", counted=False)


# -- nobody may lead: sleep ---------------------------------------------------
def fit_at(run: Run, spec: dict, now: float) -> float | None:
    """When this candidate becomes fit, as far as a clock can tell. None if only the user can bring that about."""
    agent = spec["agent"]
    if past_stop(run, spec) or run.get(f"signed_out.{agent}"):
        return None
    usage = run.usage(agent)
    times = {now, usage.get("cut_off") or now, avoided(run).get(agent) or now}
    for key, length in policy.LENGTH.items():
        found = usage.get(key) or {}
        percent, resets = policy.window(usage, key, now)
        if usage.get("at"):
            times.add(usage["at"] + policy.STALE_AFTER[key])
        if found.get("resets_at") and resets:
            times |= {resets, resets - usage["free_hours"] * 3600, resets - max(0.0, 100 - percent) / 100 * length}
    return next((at for at in sorted(times) if at >= now and may_lead(run, spec, at + 1)[0] == "fit"), None)


def outlook(run: Run, now: float) -> tuple[dict, float | None]:
    """Why each candidate cannot lead, and when the first of them will have been fit long enough. None: no time."""
    why, times = {}, []
    for spec in candidates(run):
        why[past_stop(run, spec) or spec["agent"]] = may_lead(run, spec, now)[1] or f"{spec['agent']} has only just become fit again"
        times.append(fit_at(run, spec, now))
    times = [at for at in times if at is not None]
    settle = (run.get("asleep") or {}).get("settle", SETTLED)
    return why, min(times) + settle if times else None


def clock(at: float) -> str:
    return time.strftime("%a %H:%M", time.localtime(at))


def ways_to_wake(run: Run, now: float) -> str:
    """For a sleep with no end: what ends it in plain words, then the exact commands."""
    plain, found = [], []
    stops = sorted({past_stop(run, spec) for spec in candidates(run)} - {None})
    if stops:
        plain.append(f"tell the agent you talk to the new stop line for {stops[0]}")
        found.append(f"raise your stop line, as in `cortex orch limit {stops[0]}=N/STOP --run {run.name}`")
    out = sorted({spec["agent"] for spec in candidates(run) if run.get(f"signed_out.{spec['agent']}")})
    for agent in out:
        plain.append(f"sign in to {agent} yourself, then tell the agent you talk to to resume the run")
        found.append(f"sign in to {agent}, then `cortex orch resume {run.name}`")
    return (f"{', or '.join(plain) or 'tell the agent you talk to to resume the run'}. Last resort: "
            f"{', or '.join(found) or f'`cortex orch resume {run.name}`'}")


def why_text(why: dict) -> str:
    return "; ".join(dict.fromkeys(why.values()))


def announce_sleep(run: Run, why: dict, until: float | None, now: float) -> None:
    """With a time, one alert. Without one, the user is needed, and told the command."""
    if until:
        run.met("asleep")
    else:
        run.need("asleep", f"No lead, and no time will bring one: {why_text(why)}. To go on: {ways_to_wake(run, now)}.")


def rest(watch) -> None:
    """Nobody may lead. Wind down first, and sleep once nothing is left that could go on without a lead."""
    run, now = watch.run, watch.now
    stamp_readings(run, now)  # Before asking when: a reading with no time of its own would never end.
    why, until = outlook(run, now)
    if run.panes() or "orch" in run.get("needs", {}) or run.get("compare") or watch.under_way():
        if not until:
            announce_sleep(run, why, until, now)
        return
    settle = SETTLED_AGAIN if now - run.get("woke", -QUICK) < QUICK else SETTLED
    asleep = {"since": now, "why": why, "settle": settle, "until": until and until + settle - SETTLED}
    with run.tx(durable=True):
        run.set("asleep", asleep)
        run.log("sleep", f"nobody may lead: {why_text(why)}. " +
                (f"Wakes {clock(asleep['until'])}." if until else "No time to wake at."))
        announce_sleep(run, why, until, now)
        if until:
            run.alert(f"the run sleeps until {clock(asleep['until'])}, then goes on by itself: {why_text(why)}")


def stamp_readings(run: Run, now: float) -> None:
    """A reading with no time of its own would stand for ever. From here on it ages."""
    for agent in {spec["agent"] for spec in candidates(run)}:
        reading = run.get(f"usage.{agent}")
        if reading and not reading.get("at"):
            run.set(f"usage.{agent}", {**reading, "at": now})


def awake(watch) -> str:
    """While asleep: "" to sleep on, else why the lead that now opens was away."""
    run, now = watch.run, watch.now
    asleep = run.get("asleep")
    if not any(may_lead(run, spec, now)[0] == "fit" for spec in candidates(run)):
        why, until = outlook(run, now)
        if (why, until, None) != (asleep["why"], asleep["until"], asleep.get("fit_since")):
            if bool(until) != bool(asleep["until"]):
                announce_sleep(run, why, until, now)
            run.set("asleep", {**asleep, "why": why, "until": until, "fit_since": None})
        return ""
    since = asleep.get("fit_since") or now
    if not run.get("called") and now - since < asleep.get("settle", SETTLED):
        run.set("asleep", {**asleep, "fit_since": since})
        return ""
    minutes = int((now - asleep["since"]) // 60)
    mail = run.unread("orch")
    waiting = ", ".join(f"T{task['num']}" for task in run.tasks("review", "blocked", "failed"))
    return (f"the run slept for {minutes // 60}h {minutes % 60}m, as nobody could lead ({why_text(asleep['why'])}). "
            f"Meanwhile {mail} messages arrived" + (f", and {waiting} wait for you" if waiting else ""))


def woken(run: Run, now: float) -> None:
    with run.tx(durable=True):
        run.set("asleep", None)
        run.set("woke", now)
        run.met("asleep")
        run.log("sleep", "awake")


def call(run: Run, words: bool = False) -> None:
    """The user spoke to a run that sleeps, whose lead gets no more turns, or where nobody may become one.

    The time of their `words` to the lead is also kept, as the reserve may be reached while they talk: `tend` then
    counts them as a call. Until then they change nothing, so a lead running low still hands over.
    """
    pane = lead(run)
    if run.get("status") != "active":
        return
    if words:
        run.set("spoke", time.time())
        run.set("unanswered", True)
    if run.get("called") or run.get("asleep") or (shut(run, pane) if pane else not spec_for_lead(run, time.time())):
        run.set("called", time.time())


def answered(run: Run, pane: dict) -> None:
    """A turn of the lead ended. If it read what the user last said, the follow-up time starts again from here."""
    if run.get("orch") == pane["name"] and run.get("unanswered") and not run.unread("orch"):
        run.set("unanswered", None)
        for key in ("spoke", "called"):
            if at := run.get(key):
                run.set(key, max(at, time.time()))


def read_at(run: Run, now: float) -> str:
    """After `call`: when a sleeping run will read what was just said, or "" if right away."""
    if not run.get("asleep") or any(may_lead(run, spec, now)[0] == "fit" for spec in candidates(run)):
        return ""
    until = outlook(run, now)[1]
    return (f"The run is asleep and no lead may start yet, so it is read at about {clock(until)}." if until else
            f"The run is asleep and no lead may start: {ways_to_wake(run, now)}.")


def holding(run: Run, now: float) -> list[str]:
    """What the board says of a run that has no lead because nobody may be one."""
    if asleep := run.get("asleep"):
        until = f"wakes about {clock(asleep['until'])}" if asleep["until"] else f"to wake it: {ways_to_wake(run, now)}"
        return [f"ASLEEP since {clock(asleep['since'])}, {until}",
                *(f"  {reason}" for reason in dict.fromkeys(asleep["why"].values()))]
    if run.get("status") != "active" or not run.get("want_orch") or lead(run) or spec_for_lead(run, now):
        return []
    why, until = outlook(run, now)
    working = len(run.panes("worker"))
    return [f"no lead until {clock(until) if until else 'you act'}" + (f"; {working} workers finishing" if working else "")
            + f" ({why_text(why)})"]


def tend(watch) -> None:
    run, now = watch.run, watch.now
    guide = run.dir / "guide" / "orch.md"
    run.met("lead")  # What stood for sleep before there was sleep.
    # Whatever went wrong, an active run is never left without an orch.
    if not lead(run) and not (run.get("want_orch") or run.get("rotation") or run.get("compare") or "orch" in run.get("needs", {})):
        replace(watch, "the previous orch is gone")
    pane, spoke = lead(run), run.get("spoke")
    if pane and spoke and now - spoke < FOLLOW_UP and not run.get("called") and shut(run, pane) and may_lead(run, pane, now, called=True)[0] != "shut":
        run.set("called", spoke)  # The reserve was reached while they were talking with it.
    stop_lead(watch)
    pane = lead(run)
    if called := run.get("called"):
        if called is True:  # Stored by an earlier version, with no time: taken as said just now.
            run.set("called", now)
        elif now - called >= FOLLOW_UP and pane and pane["status"] == "idle" and not run.unread("orch"):
            run.set("called", None)  # It has heard the user out, and they had time to go on.
    if run.get("asleep") and pane:
        woken(run, now)  # Somebody else opened one.
    want = run.get("want_orch")
    if want and run.get("rotation") and not pane and not run.pane((run.get("rotation") or {}).get("to")):
        run.set("rotation", None)  # Its handoff stays in `handoff`, for the next lead.
    slept, found = "", None
    if want:
        if run.get("asleep"):
            slept = awake(watch)
        found = None if run.get("asleep") and not slept else spec_for_lead(run, now)
        if not found and not run.get("asleep"):
            rest(watch)
    if found:
        if slept:
            woken(run, now)
            want = want if want["why"] == "start" else {"why": slept}
        prompt = (
            f"You are the orch for this run. Read {guide}, then {run.dir / 'charter.md'}, and begin."
            if want["why"] == "start" else
            f"You already lead this run because {want['why']}. There is no ack step. Read {guide}, then run "
            "`orch brief` to recover the state of the run. Review anything waiting, then continue."
        )
        with run.tx():
            name = new_name(run)
            run.set("want_orch", None)
            run.set("rotation", None)
            run.set("proving", None)
            run.met("asleep")
            take_lead(run, name, want["why"])
        try:
            open_orch(watch, name, prompt)
        except RuntimeError:
            replace(watch, "its pane could not be opened")  # Counted, so a hopeless machine stops trying.
            return
        panes.tmux("select-window", "-t", f"={run.config['session']}:orch")
        return
    advance_rotation(watch, guide)
    advance_proof(watch)
    rotation, proving = run.get("rotation") or {}, run.get("proving") or {}
    known = {run.get("orch"), rotation.get("to"), proving.get("old")}
    for pane in run.panes("orch"):
        # A leftover from a crash halfway through a change must not linger.
        if pane["name"] not in known and now - pane["seen"] > CLOSE_GRACE:
            watch.close(pane, "retired")


def advance_rotation(watch, guide) -> None:
    run, now, rotation = watch.run, watch.now, watch.run.get("rotation")
    if not rotation:
        return
    successor = run.pane(rotation.get("to"))
    if (successor and past_stop(run, successor)) or (not rotation.get("to") and not spec_for_lead(run, now)):
        drop_successor(watch, successor)
        return
    if not rotation.get("to"):
        with run.tx():
            name = new_name(run)
            rotation.update(to=name, at=now)
            run.set("rotation", rotation)
        try:
            open_orch(watch, name, (
                f"You are the next generation of the orch, taking over in a rotation. Read {guide}, then "
                f"{rotation['handoff']}, then run `orch brief`. "
                "Change nothing yet: the old orch still leads. When you understand the state, take over with "
                "`orch ack --open \"T2 T5\" --next \"what you will do first and why\"`, listing every task that is still open "
                "(or `--open none`), and continue the work."))
        except RuntimeError as exc:
            rotation_failed(watch, str(exc))
        return
    age = now - rotation["at"]
    working = successor and successor["status"] == "busy" and now - successor["seen"] < 60
    if age > ACK_CAP or (age > ACK_TIMEOUT and not working):
        if successor and successor["status"] in LIVE:
            watch.save_screen(successor)
            watch.close(successor, "dead")
        rotation_failed(watch, f"the successor did not take over within {int(age)}s")


def drop_successor(watch, successor: dict | None) -> None:
    """It cannot take over. Nobody failed, so nothing is counted."""
    run = watch.run
    run.set("rotation", None)
    why = "its pool is at the user's stop line" if successor and past_stop(run, successor) else "nobody can take over now"
    run.log("rotate", f"dropped: {why}")
    if successor and successor["status"] in LIVE:
        watch.save_screen(successor)
        watch.close(successor, "dead")
    if (pane := lead(run)) and not shut(run, pane):
        watch.tell(f"Your successor was not started or was closed: {why}. You are still the orch.")


def advance_proof(watch) -> None:
    """Close the old lead once the new one asks and its turn has ended well, or after a while if it forgets."""
    run, proving = watch.run, watch.run.get("proving")
    new = lead(run)
    if not proving or not new:
        return
    asked = proving.get("asked")
    if (asked and new["status"] == "idle" and new["seen"] >= asked) or (
            watch.now - proving["at"] > PROVE and new["status"] in ("busy", "idle")):
        run.set("proving", None)
        old = run.pane(proving["old"])
        if old and old["status"] in LIVE:
            watch.close(old, "retired")
        run.log("lead", f"{new['name']} has proved itself; {proving['old']} is closed" + ("" if asked else " by the supervisor"))


def open_tasks(run: Run) -> set[int]:
    return {task["num"] for task in run.tasks() if task["status"] not in ("accepted", "cancelled")
            or task["status"] == "accepted" and task["worktree"]}


def situation(run: Run) -> str:
    """One line on the grid, for choosing a good moment to hand over."""
    now, running, owed = time.time(), run.tasks("running"), [t for t in run.tasks() if run.owner(t)[0] == "orch"]
    due = [task["due"] for task in running if task["due"]]
    usage = ", ".join(f"{agent} {found:.0f}%" for agent in sorted({pool["agent"] for pool in run.config["pools"].values()})
                      if (found := policy.live_percent(run.usage(agent).get("five_hour"), now)) is not None)
    return (f"{len(running)} running" + (f", next due in {max(0, int((min(due) - now) // 60))}m" if due else "")
            + f"; {len(owed)} waiting for you; 5h usage {usage or 'unknown'}.")
