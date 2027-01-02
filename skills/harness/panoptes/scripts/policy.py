"""Pure decisions: how wide to fan out, what to start next, when to rotate.

Nothing here touches tmux, disk or the clock, so every rule is easy to test.
"""

from __future__ import annotations

import math

SIZES = {"small": 2, "medium": 6, "large": 10}
WORK_KINDS = ("plan", "build", "fix", "review", "judge", "find", "try", "write")


def work_kind(pool: dict, stage: str, after: bool) -> str:
    """Classify work from its debate stage, pool and prerequisites."""
    if stage == "judge":
        return "judge"
    if stage in ("attack", "defend"):
        return "review"
    if pool.get("class") == "think":
        return "review" if after else "plan"
    if pool.get("class") == "do" and pool.get("effort") == "low":
        return "find"
    return "build"

# (usage percent reached, share of the worker cap still allowed), while usage runs ahead of the clock.
FIVE_HOUR_STEPS = ((90, 0.0), (75, 0.25), (50, 0.5))
SEVEN_DAY_STEPS = ((90, 0.25), (80, 0.5))
WINDOWS = (("five_hour", "5h", FIVE_HOUR_STEPS), ("seven_day", "7d", SEVEN_DAY_STEPS))
LENGTH = {"five_hour": 5 * 3600, "seven_day": 168 * 3600}
# How long a figure without a known reset stands, and how far a reading may be from this clock.
STALE_AFTER = {"five_hour": 3600, "seven_day": 6 * 3600}
SKEW = 300

# Percent of the week left to the user's own chats, until this many hours before its reset.
WEEK_RESERVE = 10
FREE_HOURS = 12
# What a typical task takes, in points of the 5-hour and weekly windows. A place needs that much room.
TASK = {"claude": (5, 1), "codex": (10, 2)}

# From here a lead hands over to the other provider, while it can still write a good handoff: percent of the
# 5-hour window, the same when usage is no faster than the clock, and how far short of the week's line.
TIGHT_FIVE = (85, 95)
TIGHT_WEEK = 3
SHUT = 98               # no lead starts or stays past this, whatever the line

# A 5-hour window is racing once it is this full (percent) and this many times as full as its clock has run.
# At that pace it is empty by half time, and then the provider is gone for hours.
RACE = (25, 2)
FIVE_HOURS = 5 * 3600

# A lead goes back to the run's chosen orch only when that provider is this unused (percent of its
# 5-hour and 7-day windows). Well under LEAD_SPENT, so a lead near the limit does not go back and forth.
FRESH = (50, 80)

# Before the first usage reading arrives, start gently.
UNKNOWN_USAGE_LIMIT = 2


# An idle lead is rung to keep its session cached: shortly before the provider forgets it, only when
# reading it all back would cost more than the rings, and only so many times in a row.
WARM_BEFORE = 5 * 60
WARM_TOKENS = 40_000
WARM_WEEK = 80          # percent of the 7-day window
WARM_RINGS = 6


def live_percent(window: dict | None, now: float) -> float | None:
    """Usage percent of one window, or None if unknown. A window past its reset is empty."""
    if not window or window.get("used_percentage") is None:
        return None
    resets_at = window.get("resets_at")
    if resets_at and now >= resets_at:
        return 0.0
    return float(window["used_percentage"])


def window(usage: dict | None, key: str, now: float) -> tuple[float | None, float | None]:
    """(percent used, when it resets) of one window, each None if unknown.

    A reset further off than the window is long, or a reading from the future, is a clock that moved. A figure with
    no reset to end it only stands for a while after it was read.
    """
    found = (usage or {}).get(key) or {}
    at, resets = (usage or {}).get("at"), found.get("resets_at")
    if at and at > now + SKEW:
        return None, None
    if resets and resets - now > LENGTH[key] + SKEW:
        resets = None
    if not resets and at and now - at >= STALE_AFTER[key]:
        return None, None
    return live_percent({**found, "resets_at": resets}, now), resets


def use_up(usage: dict | None, now: float) -> bool:
    """Whether the user said to use up what is left of this week."""
    return now < ((usage or {}).get("use_up") or 0)


def line(usage: dict | None, key: str, resets: float | None, now: float) -> float:
    """Where the use of a window has to end: all of it, less what is kept free of the week."""
    usage = usage or {}
    if key != "seven_day" or use_up(usage, now) or resets and resets - now <= usage.get("free_hours", FREE_HOURS) * 3600:
        return 100.0
    return 100.0 - usage.get("reserve", WEEK_RESERVE)


def on_time(usage: dict | None, key: str, percent: float, resets: float | None, now: float) -> bool:
    """Whether no more is used than the clock allows, so there is no reason to hold back."""
    if use_up(usage, now):
        return True
    if not resets:
        return False
    left = resets - now
    if key == "seven_day" and left <= (usage or {}).get("free_hours", FREE_HOURS) * 3600:
        return True
    return line(usage, key, resets, now) - percent >= 100 * left / LENGTH[key]


def places(cap: int, usage: dict, key: str, percent: float, resets: float | None, now: float) -> int:
    """How many workers one window has room for. What runs already counts among them."""
    room = line(usage, key, resets, now) - percent
    share = 1.0
    if not on_time(usage, key, percent, resets, now):
        steps = next(steps for name, _, steps in WINDOWS if name == key)
        share = next((allowed for reached, allowed in steps if percent >= reached), 1.0)
    task = (usage.get("task") or TASK["claude"])[0 if key == "five_hour" else 1]
    if room <= 0 or not share:
        return 0
    return min(math.ceil(cap * share), int(room // task))


def racing(usage: dict | None, now: float) -> str:
    """What says that a provider's 5-hour window fills far faster than its clock runs, or nothing."""
    percent, resets = window(usage, "five_hour", now)
    if percent is None or not resets or use_up(usage, now):
        return ""
    gone = max(0.0, now - (resets - FIVE_HOURS))
    if percent < RACE[0] or percent < RACE[1] * 100 * gone / FIVE_HOURS:
        return ""
    return f"{percent:.0f}% of the 5h window gone after {gone / 60:.0f} minutes"


def lead_state(usage: dict | None, now: float) -> tuple[str, str]:
    """Whether a provider's usage lets it lead: "fit", "tight" (only while nobody is fit) or "shut", and why."""
    usage = usage or {}
    if usage.get("signed_out"):
        return "shut", "signed out"
    if now < (usage.get("cut_off") or 0):
        return "shut", "refused more for usage"
    tight = ""
    for key, label, _steps in WINDOWS:
        percent, resets = window(usage, key, now)
        if percent is None:
            continue
        end = line(usage, key, resets, now)
        said = f"{label} window at {percent:.0f}%" + (f", {100 - end:.0f}% is kept free" if percent < SHUT and end < 100 else "")
        if percent >= min(end, SHUT):
            return "shut", said
        near = end - TIGHT_WEEK if key == "seven_day" else TIGHT_FIVE[on_time(usage, key, percent, resets, now)]
        if percent >= near:
            tight = tight or said
    return ("tight", tight) if tight else ("fit", "")


def standing(usage: dict | None, now: float) -> int:
    """How fit a provider is to lead: 2 is fine, 1 is racing through its window, 0 is not fit."""
    return 0 if not headroom(usage, now) else 1 if racing(usage, now) else 2


def worker_limit(cap: int, usage: dict | None, now: float) -> tuple[int, str]:
    """How many workers one provider may run right now, and why."""
    usage = usage or {}
    if usage.get("signed_out"):
        return 0, "signed out"
    if now < (usage.get("cut_off") or 0):
        return 0, "it refused more for usage"
    most, reasons, known = cap, [], False
    for key, label, _steps in WINDOWS:
        percent, resets = window(usage, key, now)
        if percent is None:
            continue
        known = True
        found = places(cap, usage, key, percent, resets, now)
        if found < cap:
            end = line(usage, key, resets, now)
            reasons.append(f"{label} window at {percent:.0f}%" + (f", {100 - end:.0f}% is kept free" if found == 0 and end < 100 else ""))
        most = min(most, found)
    if not known:
        return min(cap, UNKNOWN_USAGE_LIMIT), "usage not known yet"
    if not most:
        return 0, ", ".join(reasons)
    fast = racing(usage, now)
    if fast:
        return 1, f"{fast}, so one at a time until the clock catches up"
    return most, ", ".join(reasons) or "plenty of headroom"


def headroom(usage: dict | None, now: float) -> bool:
    """Whether a provider has enough usage left to take over a run. Unknown counts as yes."""
    return lead_state(usage, now)[0] == "fit"


def fresh(usage: dict | None, now: float) -> bool:
    """Whether a provider has so much left that a lead should return to it. Unknown counts as yes."""
    five = window(usage, "five_hour", now)[0] or 0
    week = window(usage, "seven_day", now)[0] or 0
    return standing(usage, now) == 2 and five < FRESH[0] and week < FRESH[1]


def keep_warm(quiet: float, cache_life: float, tokens: int, standing: int, usage: dict | None, now: float, rings: int) -> bool:
    """Whether to ring an idle lead so that its session stays cached.

    Past its cache life it is cold already. A provider that forgets within WARM_BEFORE leaves no time to ring in.
    """
    week = window(usage, "seven_day", now)[0] or 0
    return (cache_life > WARM_BEFORE and cache_life - WARM_BEFORE <= quiet < cache_life and tokens >= WARM_TOKENS
            and standing == 2 and week < WARM_WEEK and rings < WARM_RINGS)


def next_reset(usage: dict | None, now: float) -> float | None:
    """When the windows that leave no place for a worker will all have opened again.

    A week held only by what is kept free opens before its reset, when the free hours begin.
    """
    usage = usage or {}
    if usage.get("signed_out"):
        return None  # No clock brings that back.
    times = [usage["cut_off"]] if now < (usage.get("cut_off") or 0) else []
    for key, _label, _steps in WINDOWS:
        percent, resets = window(usage, key, now)
        if percent is None or not resets or places(1, usage, key, percent, resets, now):
            continue
        opens = resets - usage.get("free_hours", FREE_HOURS) * 3600
        task = (usage.get("task") or TASK["claude"])[1]
        times.append(opens if key == "seven_day" and opens > now and 100 - percent >= task else resets)
    return max(times) if times else None


def full_until(usage: dict | None, now: float) -> float | None:
    """When a provider that just refused will take work again, if a window that is all but full says so."""
    times = []
    for key, full in (("five_hour", FIVE_HOUR_STEPS[0][0]), ("seven_day", SHUT)):
        percent, resets = window(usage, key, now)
        if percent is not None and percent >= full and resets:
            times.append(resets)
    return max(times) if times else None


def memory_slots(free: int, reserve: int, pane: int, growing: int) -> int:
    """How many more panes fit. `growing` is memory already promised but not yet taken: to new panes, or set aside by workers."""
    return max(0, (free - reserve - growing) // max(1, pane))


def reopen(tokens: int, idle: float, cache_life: float, limits: dict, handoff: bool) -> bool:
    """Whether returning work should reopen the old session or start fresh from its handoff.

    While the provider still caches a session, reading it back is cheap even
    though its pane is long gone. After that the whole context is paid for
    again, so anything large is better continued by a fresh pane. Without a
    handoff, rereading once costs less than losing what the session knew.
    """
    if not handoff:
        return True
    return tokens < (limits["warm"] if idle < cache_life else limits["cold"])


def choose_tasks(queued: list[dict], running: list[dict], pools: dict, cap: int, limits: dict[str, int]) -> list[dict]:
    """Pick queued tasks that fit under the overall, provider and pool caps, in order."""
    total = len(running)
    by_pool: dict[str, int] = {}
    by_agent: dict[str, int] = {}
    for task in running:
        by_pool[task["pool"]] = by_pool.get(task["pool"], 0) + 1
        agent = pools[task["pool"]]["agent"]
        by_agent[agent] = by_agent.get(agent, 0) + 1
    chosen = []
    for task in queued:
        pool = pools[task["pool"]]
        agent = pool["agent"]
        if total >= cap:
            break
        if by_pool.get(task["pool"], 0) >= pool["max"] or by_agent.get(agent, 0) >= limits.get(agent, 0):
            continue
        chosen.append(task)
        total += 1
        by_pool[task["pool"]] = by_pool.get(task["pool"], 0) + 1
        by_agent[agent] = by_agent.get(agent, 0) + 1
    return chosen


def stand_in(task: dict, running: list[dict], pools: dict, limits: dict[str, int],
             barred: set[str] | frozenset[str] = frozenset(), allowed: set[str] | None = None,
             own_stopped: bool = False) -> str | None:
    """Pick an allowed stand-in when the current pool has no place."""

    def free(name: str) -> bool:
        pool = pools[name]
        return (sum(other["pool"] == name for other in running) < pool["max"]
                and sum(pools[other["pool"]]["agent"] == pool["agent"] for other in running) < limits.get(pool["agent"], 0))

    own = pools[task["pool"]]
    if ((allowed is None and not own.get("default")) or task["debate"] or task["model"] or task["effort"]
            or not own_stopped and free(task["pool"])):
        return None
    if task["session"] and limits.get(own["agent"], 0):
        return None  # Its session is worth a short wait, but not one for a whole usage window.
    return next((name for name, pool in pools.items()
                 if name != task["pool"] and name not in barred and free(name)
                 and (name in allowed if allowed is not None else pool.get("default") and pool["agent"] != own["agent"])), None)


def keep_building(ready: list[dict], running: list[dict]) -> list[dict]:
    """Reviews go first, since they unblock work, but never take every place while something waits to be built."""
    reviewing = any(task["debate"] for task in running) and all(task["debate"] for task in running)
    return sorted(ready, key=lambda task: bool(task["debate"])) if reviewing else ready


KINDS = {"cpu": "processor", "io": "disk", "memory": "memory"}
DEFAULT_PRESSURE = {"tight": {"cpu": 40, "io": 40, "memory": 10}, "strained": {"cpu": 75, "io": 65, "memory": 25}}


def strain(found: dict[str, float], limits: dict, before: str = "easy") -> tuple[str, str]:
    """'easy', 'tight' (start nothing more) or 'strained' (too much is running), and which resource says so."""
    for level in ("strained", "tight"):
        # Easing off takes a clear drop, so the state does not flap around a limit.
        ease = 0.75 if before == level or before == "strained" else 1
        over = [kind for kind in KINDS if found.get(kind, 0) >= limits[level][kind] * ease]
        if over:
            worst = max(over, key=lambda kind: found[kind] / limits[level][kind])
            return level, worst
    return "easy", ""


def park_order(workers: list[dict], kind: str) -> list[dict]:
    """Which lane to pause first: one nothing waits for, at a safe point, that uses most of what is short."""
    return sorted(workers, key=lambda lane: (lane["needed"], lane["tool"], -lane.get(kind, 0)))


def full_pools(waiting: list[dict], running: list[dict], pools: dict) -> list[str]:
    """Pools whose own limit is all that keeps queued work from starting."""
    count = {name: sum(task["pool"] == name for task in running) for name in pools}
    names = sorted({task["pool"] for task in waiting if count[task["pool"]] >= pools[task["pool"]]["max"]})
    return [f"{name} pool is full at {pools[name]['max']}, {sum(task['pool'] == name for task in waiting)} waiting" for name in names]


def doing_pool(pools: dict, usage: dict, now: float) -> str | None:
    """Where ordinary work goes when nobody chose: a doing model, on the provider with more of its 5-hour window left."""
    names = [name for name, pool in pools.items() if pool.get("default")]
    def strained(name: str) -> tuple:
        known = usage.get(pools[name]["agent"]) or {}
        used = (window(known, "five_hour", now)[0] or 0) // 25
        return bool(known.get("signed_out")), used + bool(racing(known, now))
    # The first one listed wins unless another provider is clearly less used.
    return min(names, key=lambda name: (strained(name), names.index(name)), default=None)


def rotation_advice(tokens: int, window: int, soft: float, hard: float, pinned: bool) -> str:
    """'ok', 'soft' (rotate at the next clean boundary) or 'hard' (rotate now)."""
    if pinned or not window:
        return "ok"
    used = tokens / window
    return "hard" if used >= hard else "soft" if used >= soft else "ok"


def backoff(failures: int) -> int:
    """Seconds to wait before retrying a turn that failed for a passing reason."""
    return min(60 * 2 ** max(0, failures - 1), 1800)
