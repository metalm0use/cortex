"""Decisions: what was chosen, by whom, why, and how to undo it.

The orch settles whatever evidence or a cheap experiment can settle, and records it.
Only what is truly the user's stays open, always with options and a recommendation,
and it holds up the tasks that rest on it, never the whole run.

`decisions.md` in the run folder is written from here and never read back.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import time
from datetime import datetime
from pathlib import Path

import handover
import limits
import panes
import spend
import t3
from store import Run, write_atomic

FORM = """Do the work before you put a choice to anyone:
  --option "NAME: for ..., against ..., limits ..."   at least two; doing without counts
  --pick NAME --why "what decides it: evidence, a test, a debate"
  --undo "how to go back, and what that costs"
"""
# Kinds of question. What `t3.ANSWERABLE` does not name takes the user's own terminal.
HELD = ("trust", "permission", "spending", "publishing", "deleting", "access")
KINDS = (*t3.ANSWERABLE, *HELD)
KIND_FORM = f"""Say what kind of choice it is: --kind KIND
  T3 may answer: {", ".join(t3.ANSWERABLE)}
  only the user's own words: {", ".join(HELD)}
When several fit, take the one from the second group."""
NAME_MOST = 40
NAME_FORM = f'''Give it a short name, so the user can tell questions apart: --name "Database" (one line, at most {NAME_MOST} characters).
Do not ask what the user has already said.'''
REMINDER = "\n(Open for the user:"
# Goes with words typed in T3 while no such question is open: a lead took them for a yes to publish.
HELD_IN_T3 = ("Words from T3 are no permission to publish, delete, spend, or give trust or access, also when they ask for it. "
              "Ask with `orch ask` and that --kind; the card takes the answer.")
# Option names that are no answer, only a promise of one.
PROMISES = frozenset((
    "other", "others", "something else", "something different", "none of these", "none of the above", "ask me", "ask me later",
    "i'll tell you", "ill tell you", "i will tell you", "let me tell you", "i'll tell you later", "i will tell you later",
    "i'll say", "i will say", "let me say", "i'll specify", "i will specify", "let me specify", "i'll explain", "i will explain",
    "i'll decide", "i will decide", "let me decide", "i'll decide later", "i will decide later", "decide later",
    "to be decided", "tbd"))
# The only --pick that takes a held question back: none of them reads as an answer.
WITHDRAWS = frozenset(("withdrawn", "withdraw", "moot", "take back", "taken back"))
# What Claude Code puts into a prompt by itself opens with one of these tags. Nobody typed it.
TAGS = r"(task-notification|system-reminder|local-command-[a-z]+|command-[a-z]+|bash-[a-z]+|teammate-message|cross-session-message|channel)"
INJECTED = re.compile(rf"\s*<{TAGS}\b")
BLOCKS = re.compile(rf"<{TAGS}\b[^>]*>.*?(?:</\1>|\Z)", re.S)
ATTACHED = re.compile(r"(?m)^\((?:(?:Attached|Skill picked) in T3|Keys are kept in a private file): .*\)$")  # A path `say --from t3` added: a "no" in its name is nobody's.
# An option of these names changes nothing, so no word of the user's can be turned round by taking it.
NOTHING_CHANGES = ("keep", "keep the limit", "keep the limits", "no", "leave it", "wait")
# Phones write curly marks.
PLAIN_MARKS = str.maketrans({**dict.fromkeys("\u2018\u2019\u02bc\u2032\u00b4\uff07`", "'"), **dict.fromkeys("\u201c\u201d", '"')})
# A word of refusal, delay or taking back, in words as `said_form` leaves them.
A_NO = re.compile(r"\b(?:scrap that|forget it|undo|changed my mind|on second thoughts?|"
                  r"no|nope|nah|not|never|none|nothing|nobody|neither|nor|cannot|cant|dont|doesnt|didnt|wont|isnt|arent|wasnt|werent|"
                  r"shouldnt|wouldnt|couldnt|mustnt|neednt|havent|hasnt|stop|wait|later|deny|denied|refused?|rejected?|declined?|"
                  r"cancel(?:led)?|veto|forbid|forbidden|negative|hold (?:off|on)|leave it)\b|n't\b")
# What asks, doubts or sets a condition.
A_DOUBT = re.compile(r"\?|\b(?:maybe|perhaps|possibly|probably|unsure|not sure|depend(?:s|ing)?|if|unless|i think)\b")
# A yes that words may open with, and the one longer phrase that takes the advice.
A_YES = re.compile(r"(?:allowed|allow|yes|yep|yeah|okay|ok|sure|go ahead|do it|approved|agreed|fine|all right)(?![\w'])")
TAKE_THE_ADVICE = "do what you suggest"
FIGURE = re.compile(r"\d+(?:[.,]\d+)*")
# A word that speaks of every question at once.
EVERY_ONE = re.compile(r"\b(?:all(?![ -]right\b)|everything|every ?one|every single|each|both|the lot)\b")
# The number of a question, and several of them written as one list: "Q1, Q3 and Q4".
NUMBER = re.compile(r"(?<!\w)[qd]\d+(?!\w)")
NUMBERS = re.compile(r"(?<!\w)[qd]\d+(?:(?:\s*,\s*and\s+|\s*[,&/+]\s*|\s+and\s+)[qd]\d+)*(?!\w)")


def injected(prompt: str) -> bool:
    """Whether a prompt is the program's own doing and not typed."""
    return bool(INJECTED.match(prompt))


def line(text: str) -> str:
    """An answer inside a page or a prompt: on one line, so it cannot pass for a part of it."""
    return " ".join(str(text).split())


def said_form(text: str) -> str:
    """Words as they are compared: on one line, in no case, with plain marks, without those around them."""
    return line(text).casefold().translate(PLAIN_MARKS).strip(" \"'.!")


def names(said: str, key: str) -> bool:
    return key.casefold() in NUMBER.findall(said.casefold())


def speaks_of_all(said: str) -> bool:
    return bool(EVERY_ONE.search(said_form(said)))


def allows(answer: str) -> bool:
    """Whether an answer allows or changes something, so that words may be turned against the user by taking it."""
    return said_form(answer) not in ("don't allow", "dont allow", *NOTHING_CHANGES)


def hedge(words: str) -> str:
    """The first no, doubt or condition in words as `said_form` leaves them, or ""."""
    found = A_NO.search(words) or A_DOUBT.search(words)
    return found[0] if found else ""


def a_no_in(key: str, item: dict, answer: str, said: str) -> str:
    """The no or doubt that keeps `said` from recording `answer`, or "". Code cannot read meaning, so an answer that allows
    or changes something takes no words with one in them, but where those words are themself the answer."""
    if not allows(answer):
        return ""
    taken = said_form(answer)
    bare = taken in ("allow", "yes") or bool(scope(item)) and taken.startswith("allow:")
    if not bare and taken == said_form(re.sub(rf"^\s*{key}\b\s*[:,.)-]*", "", said, flags=re.I)):
        return ""
    return hedge(said_form(said))


def says_it(key: str, item: dict, answer: str, said: str) -> bool:
    """Whether `said` says `answer`. A list of refusals is never complete, so an answer that allows or changes something
    needs words that are it, name its option, or say yes to it."""
    if not allows(answer):
        return True
    taken, words = said_form(answer), said_form(said)
    lead = NUMBERS.match(words)
    named = bool(lead) and key.casefold() in NUMBER.findall(lead[0])
    if named:
        words = words[lead.end():].lstrip(" :,.)-")
    words = said_form(re.sub(r"^please\b[\s,]*", "", words))
    if taken in (words, said_form(said)):
        return True
    if set(FIGURE.findall(NUMBERS.sub(" ", words))) - set(FIGURE.findall(taken)):
        return False
    options = [said_form(t3.split_option(option)[0]) for option in item.get("options") or []]
    holds = lambda name: bool(re.search(rf"(?<!\w){re.escape(name)}(?!\w)", words))
    if any(holds(name) for name in options if name != taken):
        return False
    if taken in options and holds(taken):
        return True
    # A yes alone says what was recommended, or the one thing a question without options can allow.
    # That is exactly what was asked: "allow" says nothing for another amount or folder, nor for one in another case.
    value = scope(item)
    asked = bool(value) and line(answer) == line(f"Allow: {value}")
    bare = not options and (taken in ("allow", "yes") or asked)
    advised = (asked or not value) and taken == said_form(item.get("pick") or "")
    if not (bare or advised):
        return False
    return bool(A_YES.match(words)) or named and advised and words == TAKE_THE_ADVICE


def scope(item: dict) -> str:
    """What a question of a held kind says exactly it would allow, or ''."""
    return str(item.get(t3.SCOPE_FIELDS.get(item.get("kind"), ""), "") or "")


def full_answer(item: dict, text: str) -> str:
    """A bare "allow" or "don't allow" to a question that says what exactly, as the record should name it."""
    if value := scope(item):
        said = line(text).casefold().replace("\u2019", "'").strip(" \"'.!")
        if said == "allow":
            return f"Allow: {value}"
        if said in ("don't allow", "dont allow"):
            return t3.DENY
    return text


def promises(name: str) -> bool:
    """Whether an option's whole name only says that an answer will come."""
    said = line(name).casefold().replace("\u2019", "'").strip(" \"'.!\u2026")
    return said in PROMISES


def name_of(item: dict) -> str:
    """The question's short name. A question of an older run has none, so its first words stand in."""
    if item.get("name"):
        return item["name"]
    words = line(item.get("question", "")).split()
    short = " ".join(words[:6])[:NAME_MOST].rstrip(" ,;:.?")
    return short + ("\u2026" if len(words) > 6 or len(" ".join(words)) > NAME_MOST else "")


def place(items: dict, key: str) -> str:
    """"3 of 7 in Release" for a question of a group, in the order of asking, else ""."""
    group = items.get(key, {}).get("group")
    if not group:
        return ""
    found = sorted((name for name, item in items.items() if item.get("group") == group),
                   key=lambda name: (items[name].get("asked", 0), int(name[1:])))
    return f"{found.index(key) + 1} of {len(found)} in {group}"


def how_to_answer(run: Run, key: str, item: dict) -> str:
    """What a person can do, in plain words. Only a choice T3 can show is said to have a card."""
    pick = line(item.get("pick") or "")
    if pick and scope(item):
        pick = "don't allow" if pick == t3.DENY else "allow"
    example = f'"{key}: {pick}"' if pick else f'"{key}:" and your answer'
    card = (item.get("options") or item.get("free_text") if item.get("kind") in t3.ANSWERABLE
            else t3.held_choices(item))
    where = "Answer on its card in T3, or tell" if card else "Tell"
    return f"{where} the agent you talk to, for example: {example}"


def settled_line(key: str, item: dict, tell: str = "just say so") -> str:
    """One line to repeat to the user: what was settled, and how to change it in plain words."""
    answer, was = line(item["answer"]), line(item.get("was") or "")
    names = [t3.split_option(option)[0] for option in item.get("options") or []]
    if scope(item):
        names = ["don't allow" if answer.startswith("Allow") or answer == "allow" else "allow"]
    other = next((name for name in [was, *names] if name and line(name) != answer), "")
    example = f"change {key} to {line(other)}" if other else f"change {key}"
    said = f"is now settled: {answer} (it was {was})" if was and was != answer else f"is settled: {answer}"
    stop = "" if said.endswith((".", "!", "?")) else "."
    called = f"{key} ({name_of(item)})" if key.startswith("Q") else key  # A split verdict has no name of its own.
    return f'{called} {said}{stop} To change it, {tell}, for example "{example}".'


def every(run: Run) -> dict[str, dict]:
    return run.get("decisions", {})


def still_open(run: Run) -> list[str]:
    return [key for key, item in every(run).items() if item["state"] == "open"]


def questions(run: Run) -> list[str]:
    """The lead's own open questions. A split verdict does not hold a run open: it is named in the result."""
    return [key for key in still_open(run) if key.startswith("Q")]


# A run that finishes with a question in its last message leaves the user to answer something closed.
ASK_FIRST = """\
Not finished yet. Is there anything you want to ask or offer the user: apply it, commit, push, delete, go on with more?
- Yes: say the result in your message, ask with `orch ask` (publishing, deleting, spending and access with their own \
`--kind`), and end your turn. The run stays open, a card shows the question, and the answer wakes you.
- No: run `orch finish` again with --no-question."""
LAST_WORDS = ("Your next message is the last one, and the user reads it as the result. Ask and offer nothing in it: the run "
              "is closed, so an answer would not reach you.")


# The heading some users have agents close with, over what they have to do; it stands on a line of its own.
CLOSING = re.compile(r"^[\W_]*(?:needs you|do this)[\W_]*$", re.I | re.M)


def asked_in_words(run: Run, said: str) -> str:
    """What a lead in the user's own thread hears, once for each message, when it ends its turn on a question that no
    card shows: /needs-me would answer that nothing needs them."""
    wanted = CLOSING.split(said)[1:]
    last = said.strip().rpartition("\n")[2].rstrip("*_ )\"'")
    if not (wanted and "?" in wanted[-1] or last.endswith("?")) or questions(run) or not t3.started_here(str(run.dir)):
        return ""
    mark = hashlib.sha1(said.encode("utf-8", "replace")).hexdigest()
    if run.get("asked_in_words") == mark:
        return ""
    run.set("asked_in_words", mark)
    return ("Your message asks the user something in words only. No card shows it and /needs-me says that nothing needs them. "
            "If it is theirs to decide, ask it now with `orch ask` and the right --kind, then end your turn. If it is yours, "
            "decide it. Do not repeat your message.")


def still_asked(keys: list[str]) -> str:
    return (f"Still with the user: {', '.join(keys)}. End your turn: the run stays open and the answer wakes you. If it no "
            f"longer matters, take it back first: orch settle {keys[0]} --by moot --why \"...\"")


def save(run: Run, key: str, item: dict) -> None:
    with run.tx(durable=True):
        run.set("decisions", {**every(run), key: item})
    write(run)


def new_key(run: Run) -> str:
    with run.tx():
        number = run.get("questions", 0) + 1
        run.set("questions", number)
    return f"Q{number}"


def withdrawn(key: str) -> str:
    return f"{key} was withdrawn: nothing was allowed by it, and it asks nothing now. If it was asked anew, answer that one."


def withdraw(run: Run, key: str, why: str) -> None:
    """Take back a held question nobody answered. It settles nothing, so what rests on it stays waiting."""
    with run.tx():
        item = every(run)[key]
        seq = run.log("decided", f"{key} withdrawn by the orch, not answered: {line(why)}")
        save(run, key, {**item, "state": "withdrawn", "by": "the orch", "answer": "withdrawn", "withdrawn": line(why),
                        "at": time.time(), "seq": seq})
        run.met(key)


def not_from_t3(run: Run, key: str) -> str:
    """Why an answer from T3 may not settle this, or ''. Read it in the transaction that settles."""
    item = every(run).get(key)
    if item and item["state"] == "withdrawn":
        return withdrawn(key)
    if item and item["state"] != "open":
        who = "you in T3" if item.get("via") else "you" if item["by"] == "user" else item["by"]
        return f"{key} was already settled by {who}: {line(item['answer'])}"
    if not item and key not in run.get("needs", {}):
        return f"Nothing called {key} is waiting for you."
    if not key.startswith("Q") or not item or item.get("kind") not in t3.ANSWERABLE:
        return (f'T3 may not answer {key}. Tell the agent you talk to, for example: "{key}: your answer". '
                f'(For scripts: cortex orch decide {key} --run {run.name} "...")')
    return ""


def incomplete(options: list[str], pick: str | None, why: str | None, undo: str | None, free: bool = False,
               scoped: bool = False) -> str:
    """What is missing before a choice is worth anyone's time, or ''. A free-text question may have no options, and
    one that says exactly what it allows has none."""
    thin = [option for option in options if len(option.split()) < 6]
    lacks = [name for name, there in (
        ("two options", len(options) >= 2 or (free or scoped) and not options), (f"for and against in: {'; '.join(thin)}", not thin),
        ("--pick", pick or free), ("--why", why), ("--undo", undo or free)) if not there]
    return f"Still missing: {', '.join(lacks)}.\n{FORM}" if lacks else ""


# -- tasks that rest on a decision ----------------------------------------------
def hold(run: Run, num: int, keys: list[str]) -> None:
    run.set(f"rests.{num}", sorted({*run.get(f"rests.{num}", []), *keys}))


def resting(run: Run, key: str) -> list[str]:
    return [f"T{task['num']}" for task in run.tasks() if task["status"] not in ("accepted", "cancelled")
            and key in run.get(f"rests.{task['num']}", [])]


def for_worker(run: Run, num: int) -> str:
    known = every(run)
    if not known:
        return ""
    rests = [f"{key}: {line(known[key]['answer'])}" + (" (answered in T3)" if known[key].get("via") else "")
             for key in run.get(f"rests.{num}", []) if known.get(key, {}).get("state") == "settled"]
    return f" Settled choices are in {run.dir / 'decisions.md'}; keep to them" + (f", above all {'; '.join(rests)}" if rests else "") + "."


def mention(text: str, name: str) -> bool:
    """Find a whole name, including a filename followed by a line number."""
    return bool(re.search(rf"(?<![\w./-]){re.escape(name)}(?![\w/-]|\.(?=\w))", text))


def grade(run: Run, task: dict, scope: dict, key: str, item: dict) -> int:
    """2: full details, for known ties. 1: the answer, for unknown scope. 0: the stated scope does not match."""
    if item["by"] == "user" or key in run.get(f"rests.{task['num']}", []):
        return 2
    tasks = {f"T{num}" for num in (task["num"], *json.loads(task["deps"]))}
    project = Path(run.config["cwd"])
    paths = [Path(path) for path in scope.get("paths", [])]
    touches = item.get("touches")
    if touches:
        for name in touches:
            if re.fullmatch(r"[Tt]\d+", name):
                if name.upper() in tasks:
                    return 2
            else:
                path = Path(os.path.normpath(project / name))
                if any(one.is_relative_to(path) or path.is_relative_to(one) for one in paths):
                    return 2
        return 0
    evidence = " ".join(str(item.get(field, "")) for field in
                        ("question", "answer", "why", "how", "undo", "only_you", "options"))
    names = tasks | {name.lower() for name in tasks} | set(scope.get("claims", [])) | set(scope.get("names", []))
    return 2 if any(mention(evidence, name) for name in names | {str(path) for path in paths}) else 1


def worker_choice(run: Run, task: dict, scope: dict, key: str, item: dict) -> str:
    level = grade(run, task, scope, key, item)
    via = ", answered in T3" if item.get("via") == "t3" else ""
    author = f" (the user's choice{via})" if item["by"] == "user" else ""
    text = f"{key} · {line(item['question'])} — {line(item['answer'])}{author}"
    if level == 2:
        for name, label in (("why", "Why"), ("how", "Settled by"), ("undo", "To undo")):
            if item.get(name):
                text += f"\n  - {label} · {line(item[name])}"
    return text if level else f"{text} (scope: {line(', '.join(item['touches']))})"


def worker_section(run: Run, task: dict, scope: dict) -> str:
    known = [(key, item) for key, item in every(run).items() if item["state"] == "settled"]
    page = run.dir / "decisions.md"
    link = f"[Full decisions](<{page}>)\n"
    if not known:
        return link
    rows = [f"- {worker_choice(run, task, scope, key, item)}" for key, item in known]
    return f"{link}\n### Settled choices\n\nKeep to these.\n\n" + "\n".join(rows) + "\n"


def tell_workers(run: Run, key: str, item: dict, changed: bool) -> None:
    """Use task mail so a late choice also survives a lost pane. All get it: code cannot tell who it is not for."""
    if run.config.get("brief_parts") != "on":
        return
    for task in run.tasks("running"):
        if task["kind"] != "work" or task["debate"]:
            continue
        num = task["num"]
        scope = run.get(f"brief_scope.{num}") or {}
        choice = worker_choice(run, task, scope, key, item)
        change = "changed" if changed else "settled"
        run.send(f"T{num}", "supervisor", f"Choice {change}\n{choice}\nFull decisions · {run.dir / 'decisions.md'}")


# -- making them -------------------------------------------------------------------
def ask(run: Run, question: str, only_you: str, **item) -> str:
    key = new_key(run)
    save(run, key, {"question": question, "only_you": only_you, "state": "open", "asked": time.time(), **item})
    return key


def announce(run: Run, key: str) -> None:
    """Tell the user about the question."""
    run.need(key, need_text(run, key, every(run)[key]))


def need_text(run: Run, key: str, item: dict) -> str:
    advice = f"Recommended: {item['pick']}, because {item['why']}" if item.get("pick") else f"Why it is asked: {item['why']}"
    wanted = f" A useful answer says: {item['free_text']}" if item.get("free_text") else ""
    if value := scope(item):
        wanted = f" It would allow: {value}." + (f" Not included: {item['not_included']}." if item.get("not_included") else "")
        wanted += f" Who uses it now: {item['used_by']}." if item.get("used_by") else ""
        wanted += f" Your yes runs exactly this, once, in {item['folder_run']}: {item['command']}" if item.get("command") else ""
    # How to answer comes early: a notification is cut off.
    return (f"{key} ({name_of(item)}): {item['question']}{wanted} {how_to_answer(run, key, item)}. {advice} "
            f"What rests on it waits; other work goes on. Details: {run.dir / 'decisions.md'}")


def plain_need(run: Run, key: str, text: str) -> str:
    """A need that an older version stored opens with a command to paste. Say instead how to answer in plain words."""
    item = every(run).get(key)
    if item and item["state"] == "open" and "Take the advice: cortex orch decide" in text:
        return need_text(run, key, item)
    return re.sub(r'Settle it with `cortex orch decide (D\d+) "\.\.\."`', r'Tell the agent you talk to which way, for example "\1: your answer"',
                  text)


def who_answered(item: dict) -> str:
    """Who really answered, where it was not the user themself or the lead on its own."""
    if item.get("standing"):
        return f"by the user's contact, under the user's standing yes of {limits.day(item['standing'])}"
    if item.get("through") == "contact":
        return "by the user's contact" + (f', who quotes: "{line(item["said"])}"' if item.get("said") else "")
    if item.get("through") == "lead":
        return "recorded by the lead from what the user said" + (f', who quotes: "{line(item["said"])}"' if item.get("said") else "")
    return ""


def settle(run: Run, key: str, by: str, answer: str, via: str | None = None, direct: bool = False,
           through: str | None = None, said: str = "", standing: float | None = None,
           touches: list[str] | None = None, **item) -> dict:
    before = every(run).get(key) or {"question": run.get("needs", {}).get(key, key), "asked": time.time()}
    who = "answered in T3" if before.get("via") else before.get("by")
    changed = [*before.get("changed", []), f"{before['answer']} ({who})"] if before.get("answer") else before.get("changed", [])
    # These were the last answer's, not this one's.
    kept = {name: value for name, value in before.items() if name not in ("via", "through", "said", "standing", "was", "proof", "keys",
                                                                           "done", "done_at", "ran", "blocked", "told", "reminded")}
    if before.get("answer"):
        kept["was"] = before["answer"]
    if touches is not None:
        kept["touches"] = touches
    spoke = {name: value for name, value in (("via", via), ("through", through), ("said", said), ("standing", standing)) if value}
    with run.tx():
        if through == "contact":
            quoted = f" ({who_answered(spoke).removeprefix('by the user' + chr(39) + 's contact, ')})" if said or standing else ""
            seq = run.log("decided", f"{key} by the user's contact: {answer}{quoted}")
        else:
            quoted = f' (recorded by the lead, who quotes: "{line(said)}")' if through == "lead" and said else ""
            seq = run.log("decided", f"{key} by {by}{', answered in T3' if via else ''}: {answer}{quoted}")
        settled = {**kept, **{name: value for name, value in item.items() if value}, "state": "settled", "by": by,
                   "answer": answer, "at": time.time(), "seq": seq, "direct": direct, "changed": changed, **spoke}
        save(run, key, settled)
        tell_workers(run, key, settled, bool(before.get("answer")))
        run.met(key)
    return settled


def others_waiting(run: Run, key: str, at: float) -> list[str]:
    """The other questions that waited for the user at that moment. Where the record does not tell, one counts."""
    items = every(run)
    # A split has no time of asking: what stands there is when it was settled.
    found = [name for name, item in items.items() if name != key and (name.startswith("D") or item.get("asked", 0) <= at)
             and (item["state"] == "open" or item.get("at", at) >= at)]
    return found + [name for name in run.get("needs", {}) if name != key and name not in items and re.fullmatch(r"D\d+", name)]


def numbers_in(run: Run, words: str) -> set[str]:
    """The questions that words as `said_form` leaves them name. A "d2" is one only where there is such a split."""
    splits = {name.casefold() for name in (*every(run), *run.get("needs", {})) if name.startswith("D")}
    return {one for one in NUMBER.findall(words) if one.startswith("q") or one in splits}


def unclear(run: Run, key: str, words: str, at: float) -> str:
    """Why words the user typed at that moment may not be about `key`, or ""."""
    words = said_form(words)
    numbers = numbers_in(run, words)
    if key.casefold() not in numbers:
        if numbers:
            return f"Those words name {', '.join(sorted(numbers)).upper()}, not {key}."
        if others_waiting(run, key, at):
            return (f"Other questions were waiting when they typed that, and it does not name {key}. Ask them to say it with "
                    f'the number, such as "{key}: allow" or "{key}:" and their answer.')
    elif len(numbers) > 1 and len(NUMBERS.findall(words)) > 1:  # Each number with words of its own.
        return f"That line answers several questions. Ask them to say {key} alone, on a line of its own."
    return ""


def overruled(run: Run, key: str, answer: str, wanted: str, text: str, at: float, typed: list) -> str:
    """Why something else the user typed stands against the quoted line `wanted` of their message `text`, or ""."""
    mine, after = key.casefold(), []
    if said_form(text) != wanted:  # One line of a longer message.
        lines = [said_form(one) for one in text.splitlines()]
        for one in lines:
            if one != wanted and allows(answer) and hedge(one) and (mine in numbers_in(run, one) or not numbers_in(run, one)):
                return (f'Another line of that message holds "{hedge(one)}", so this line alone cannot record {line(answer)!r} '
                        f"for {key}. Quote the whole message, or ask them again.")
        after = lines[len(lines) - lines[::-1].index(wanted):]
    later = [said_form(message) for message, when in typed if when > at]
    if (any(mine in numbers_in(run, one) for one in after) or
            any(mine in numbers_in(run, one) or not numbers_in(run, one) and hedge(one) for one in later)):
        return (f"They typed something after that which may be about {key}. Their last word on it is the one to record: quote "
                "that, or ask them again.")
    return ""


def quotes(run: Run, key: str, said: str, answer: str = "allow") -> str | None:
    """Why `said` cannot record an answer to `key`, or "" where it can. None: nothing the user typed is on disk.

    It can when it is a whole message or a whole line that they typed themself since `key` was asked, that line names
    `key` or no other question was waiting then, and nothing else they typed stands against it. A part of a line may turn
    what they said round. Of a line typed more than once, the last time counts."""
    asked = every(run)[key]["asked"]
    # A contact's `orch say` is filed as the user's message too, and is not their typing.
    relayed = set(run.get("relayed", []))
    rows = run.rows("SELECT id, body, created FROM messages WHERE dest='orch' AND sender='user' AND created>?", asked)
    # What `say` adds about the open questions is not theirs either.
    typed = [(BLOCKS.sub(" ", row["body"].split(REMINDER)[0]), row["created"])
             for row in rows if row["id"] not in relayed]
    typed += codex_typed(run, asked)
    # Typed in T3: never to be quoted, as it is in `relayed` too, but what was said there later still stands.
    in_t3 = set(run.get("t3.typed", []))
    from_t3 = [(ATTACHED.sub("", row["body"].split(REMINDER)[0]), row["created"]) for row in rows if row["id"] in in_t3]
    wanted = said_form(said)
    found = [(at, text, piece) for text, at in typed for piece in (text, *text.splitlines()) if wanted and said_form(piece) == wanted]
    lines_in_t3 = (piece for text, _ in from_t3 for piece in (text, *text.splitlines()))
    if not found and wanted and any(said_form(piece) == wanted for piece in lines_in_t3):
        return f"Those words were typed in T3, which never settles {key}. Its card there takes the tap."
    if not typed:
        return None
    if not found:
        return (f"Those words are not in anything the user typed to this run since {key} was asked, as a whole line or a whole "
                "message. --said takes their exact words, all of the line, not a part or your summary. If they told their "
                "contact, the contact records it.")
    at, text, piece = max(found, key=lambda one: one[0])
    return unclear(run, key, piece, at) or overruled(run, key, answer, wanted, text, at, typed + from_t3)


def codex_typed(run: Run, since: float) -> list[tuple[str, float]]:
    """What was typed to a Codex lead. It has no prompt hook, so only its own session log holds the words."""
    pane = run.pane(run.get("orch"))
    if not pane or pane["agent"] != "codex" or not pane["session"]:
        return []
    found = []
    for path in spend.codex_logs().get(pane["session"], []):
        for row in path.read_text(encoding="utf-8", errors="replace").splitlines():
            try:
                record = json.loads(row)
                payload = record["payload"]
                if payload.get("type") != "message" or payload.get("role") != "user":
                    continue
                at = datetime.fromisoformat(record["timestamp"].replace("Z", "+00:00")).timestamp()
                text = "\n".join(part.get("text", "") for part in payload["content"])
            except (ValueError, KeyError, TypeError, AttributeError):
                continue
            # Not what Codex puts there itself, nor the engine's bell and opening line.
            if at > since and not text.lstrip().startswith(("<", "# AGENTS.md", panes.BELL, handover.marker(run, pane["name"]))):
                found.append((text, at))
    return found


def heard_since(run: Run, key: str) -> bool:
    """Whether the user has said anything to the orch since this was asked."""
    asked = every(run)[key]["asked"]
    said = run.row("SELECT max(created) AS at FROM messages WHERE dest='orch' AND sender='user'")["at"] or 0
    return max(said, run.get("user_typed", 0)) > asked


def reminder(run: Run, from_t3: bool = False) -> str:
    """Goes with whatever the user says, since it may be an answer. Words from T3 are offered for light ones only."""
    found = still_open(run)
    if not found:
        return f"\n({HELD_IN_T3})" if from_t3 else ""
    listed = "; ".join(f"{key}: {item['question']}" + (f" (would allow: {scope(item)})" if scope(item) else "")
                       for key, item in every(run).items() if key in found)
    if from_t3:
        items = every(run)
        held = [key for key in found if items[key].get("kind") in HELD]
        said = [f"{REMINDER} {listed}."]
        if light := [key for key in found if key not in held]:
            said.append(f"If this answers {', '.join(light)}, record it in their words: orch settle {light[0]} "
                        "--by user --pick \"...\" --said \"the whole line they typed\", then repeat to them the line "
                        "it prints.")
        if carded := [key for key in held if t3.held_choices(items[key])]:
            said.append(f"Words from T3 never settle {', '.join(carded)}: its card settles it.")
        if bare := [key for key in held if key not in carded]:
            said.append(f"Words from T3 never settle {', '.join(bare)}: they tell their contact, or use their own "
                        "terminal.")
        if not held:
            said.append(HELD_IN_T3)
        return " ".join(said) + ")"
    return (f"{REMINDER} {listed}. If this answers one, record it in their words: "
            f"orch settle {found[0]} --by user --pick \"...\" --said \"the whole line they typed\", "
            "then repeat to them the line it prints.)")


def carry_on(run: Run) -> str:
    """For an idle orch whose only excuse is an open question."""
    found = still_open(run)
    light = next((key for key in found if every(run)[key].get("kind") not in HELD), "")
    cheap = f"- Is it cheap to undo after all? Then it was yours: orch settle {light} --by moot --pick \"...\" --why \"...\"\n" if light else ""
    return (f"Nothing is queued or running, and {', '.join(found)} waits for the user. That stops what rests on it, not the run. "
            "Grill your plan (guide, \"Grill yourself\"):\n"
            "- Which parts of the goal do not rest on it? Queue them now.\n"
            f"- What is needed whichever way it goes: tests, the shared part, a trial of each option? Queue that.\n{cheap}"
            "Do not invent work outside the goal. If truly nothing is left, end your turn in one short line and do not ask again; the answer will wake you.")


# -- the page ------------------------------------------------------------------------
def write(run: Run) -> None:
    """Once what it shows is committed, or a kill leaves the page saying what the run does not."""
    run.after(lambda: page(run))


def page(run: Run) -> None:
    with run.tx():  # One writer at a time, each from what is committed by then.
        items = every(run)
        text = shown(run, items)
        write_atomic(run.dir / "decisions.md", text)


def shown(run: Run, items: dict) -> str:
    groups = (("Waiting for you", [key for key in items if items[key]["state"] == "open"]),
              ("Decided by you", [key for key in items if items[key].get("by") == "user"]),
              ("Decided for you", [key for key in items if items[key]["state"] == "settled" and items[key]["by"] != "user"]),
              ("Withdrawn: nothing was allowed", [key for key in items if items[key]["state"] == "withdrawn"]))
    lines = [f"# Decisions: {run.name}", "", "Change any of these, at any time: just say so to the agent you talk to, for example "
             "\"change Q1 to ...\".", "For scripts: `cortex orch decide Q1 \"...\"`."
             + (" One answered in T3 also takes `--change`." if any(item.get("via") for item in items.values()) else ""), ""]
    for title, keys in groups:
        if not keys:
            continue
        lines += [f"## {title}", ""]
        for key in keys:
            item = items[key]
            lines += [f"### {key}: {item['question']}", ""]
            if item.get("name"):
                lines.append(f"- Name: {item['name']}")
            if item.get("group"):
                lines.append(f"- Group: {place(items, key)}")
            if scope(item):
                lines.append(f"- Would allow exactly: {scope(item)}")
                if item.get("not_included"):
                    lines.append(f"- Not included: {item['not_included']}")
                if item.get("used_by"):
                    lines.append(f"- Who uses it now: {item['used_by']}")
                if item.get("command"):
                    lines.append(f"- Your yes runs exactly this, once, in {item['folder_run']}: {item['command']}")
            if item["state"] == "open":
                if item.get("pick"):
                    lines.append(f"- Recommended: **{item['pick']}**")
                if item.get("free_text"):
                    lines.append(f"- A useful answer says: {item['free_text']}")
                lines += [f"- Why it is yours: {item['only_you']}",
                          f"- Waiting for it: {', '.join(resting(run, key)) or 'nothing yet'}",
                          f"- Kind: {item.get('kind') or 'none given'}",
                          f"- To answer: {how_to_answer(run, key, item)}."]
            elif item["state"] == "withdrawn":
                lines.append(f"- Not answered. Withdrawn by the orch ({time.strftime('%Y-%m-%d %H:%M', time.localtime(item['at']))}): "
                             f"{item['withdrawn']}")
            else:
                lines.append(f"- Decided: **{line(item['answer'])}** ({time.strftime('%Y-%m-%d %H:%M', time.localtime(item['at']))})"
                             + (", answered in T3" if item.get("via") else ""))
                if proof := item.get("proof"):
                    tapped = ", then ".join(f'"{line(one["text"].rsplit(chr(10), 1)[-1])}"' for one in proof)
                    lines.append(f"- Tapped by you on its card in T3 ({' and '.join(sorted({one['source'] for one in proof}))}): {tapped}")
                    lines.append(f"- T3's request: {', '.join(one['request'] for one in proof)}")
                if item.get("done") or item.get("blocked"):
                    lines.append(f"- Done: {line(item['done'])}" if item.get("done") else f"- Not done, blocked: {line(item['blocked'])}")
                if who_answered(item):
                    spoke = who_answered(item)
                    lines.append(f"- Answered {spoke}" if spoke.startswith("by ") else f"- {spoke[0].upper()}{spoke[1:]}")
                if item["by"] == "user" and item.get("pick") not in (None, item["answer"]):
                    lines.append(f"- Recommended had been: {item['pick']}")
            lines += [f"- {label}: {item[name]}" for name, label in (("why", "Why"), ("how", "Settled by"), ("undo", "To undo")) if item.get(name)]
            if item.get("touches"):
                lines.append(f"- Scope: {line(', '.join(item['touches']))}")
            lines += [f"- Before that: {line(was)}" for was in item.get("changed", [])]
            if item.get("options"):
                lines += ["", "Options:", "", *(f"- {option}" for option in item["options"])]
            lines.append("")
    return "\n".join(lines)
