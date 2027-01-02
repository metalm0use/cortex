"""`orch ledger`: one row per task, over every run. What ran it, what it cost, what it changed, what was found later.

Read only, like `spend`, whose reading of the session logs it shares. A field is a value or None, never a guess:
`unknown` in each row says why a field is None. Nothing from a log or report reaches the output; titles do, and
numbers, commit hashes and fixed labels counted from reports.

`orch ledger --moments` picks steps worth judging from the same runs. Its rule is MOMENTS_RULE below.
"""

from __future__ import annotations

import contextlib
import json
import os
import random
import re
import sqlite3
import time
from collections import Counter, defaultdict
from contextlib import closing

import files
import limits
import refusal
import spend
from panes import event_time
from store import LIVE, home

COUNTS = ("calls", *spend.FIELDS)
HINT = ("A hint, not proof: lines this task added that a later commit removed or rewrote. later_changes counts every "
        "later commit but the task's own; later_fixes only those whose subject begins `fix` or has `fix(`. A commit "
        "counts as a fix by its subject only. The commits searched are the non-merge commits on any branch of that "
        "repository; a line counts once however often it was removed.")
TIMES = ("time_seconds is from a task's first start to its last report. open_seconds adds up, for each of its panes, "
         "the time from the pane's start to when it was last seen (to now for a live pane of an active run). Both "
         "include waiting: neither is time at work.")
WEIGHTED = "Weighted tokens compare only inside one model."
REVIEWS = ("findings_made: for finished attack tasks, the findings in the result; for reviews, the numbered findings of "
           "the report. A review is a work task recorded as `review`; where no kind is recorded, one titled as a review or "
           "check, or one in a thinking pool with no commit whose report numbers findings. review_by says which.")
SHARED = ("A review is listed on each task it depends on, with listed_dependencies: it may have covered more or fewer "
          "tasks than that. Do not add its findings up.")
FIELDS = ("title", "pool", "kind", "status", "dependencies", "model", "effort", "work_kind", "work_by", "size",
          "calls", "tokens", "weighted", "subagent_logs", "time_seconds", "open_seconds", "sent_back", "crashes",
          "panes", "tests", "debates", "reviews", "findings_made", "later_changes", "later_fixes")
EARLY = 60  # seconds of slack for the dates of commits
NOT_RUN = "not run: no run of its configured command has completed"
NEAR = 60   # seconds outside every pane within which a call still marks its task's row as incomplete

SEED = 1226
WORKER_PICKS, LEAD_PICKS, OTHER_PICKS = 30, 20, 100
RARE = 12        # A kind with fewer candidates than this is taken whole.
STRETCH = 8      # calls in a random stretch of a worker
QUIET = 15       # calls without a move that make a long quiet stretch
TEXT = 4000      # characters kept of one message, input or output
MOMENTS_RULE = f"""A moment is a step that may have changed what happened next. A call is one model response in a pane.
Kinds:
- finding-fixed: a review (or debate attack) with findings, followed by a revision of a task it covers, or by a later
  work task that depends on it, or one titled as a fix whose brief names it. Its calls: the one that reported. That is
  the call of its panes with the `orch report` command nearest the report; when none has it, the last call at or before
  the report's time, and the moment says `fallback`.
- finding-none: a review with no findings, or whose numbered findings led to neither.
- sent-back: a task that started again after it reported; by the lead (`orch revise`), by failed tests, or unknown.
- plan-changed: a brief replaced, a task cancelled, a task moved to another pool, or pool limits changed (`orch scale`).
- decided: a decision recorded. overturned: a later, different answer to the same question.
- took-over: a later pane of a task ran a model of a stronger pool class than the one before. Its calls: its first {STRETCH}.
- long-quiet: {QUIET} or more calls in a row in one pane, none of which edits, sends, decides or reports.
- random-worker: {STRETCH} calls in a row, the first drawn evenly from all worker calls that have {STRETCH - 1} after them.
- random-lead: one wake of the lead, from a message to it until its turn ends, drawn evenly from all wakes.
Quotas: random-worker {WORKER_PICKS}, random-lead {LEAD_PICKS}; the other kinds share {OTHER_PICKS}: a kind with fewer than {RARE}
candidates whole, the others an equal random share. No two moments lie over the same call: kinds taken whole come
first, then the random ones, then the shares, and a candidate that overlaps a picked one is passed over.
The ids are dealt in a seeded random order over all moments."""


# -- Git --------------------------------------------------------------------
class Repos:
    """Git reads, each asked once. A repository is known by its common Git folder."""

    def __init__(self):
        self.env = {**os.environ, "GIT_OPTIONAL_LOCKS": "0"}
        self.stores: dict[str, str | None] = {}
        self.commits: dict[tuple[str, str], tuple] = {}

    def git(self, repo: str, *args: str, feed: str | None = None) -> str | None:
        done, said = files.git(repo, "-c", "core.quotePath=false", *args, env=self.env,
                               feed=None if feed is None else feed.encode())
        return said if done else None

    def store(self, path: str | None) -> str | None:
        if not path:
            return None
        if path not in self.stores:
            said = self.git(path, "rev-parse", "--git-common-dir") if os.path.isdir(path) else None
            self.stores[path] = None if said is None else os.path.realpath(os.path.join(path, said))
        return self.stores[path]

    def read(self, repo: str, names: list[str]) -> dict[str, tuple]:
        """Name to (commit, time, number of parents, [(path, added, removed)]) for the names that are commits."""
        wanted = [name for name in names if (repo, name) not in self.commits]
        if wanted:
            said = self.git(repo, "cat-file", "--batch-check", feed="".join(f"{name}^{{commit}}\n" for name in wanted)) or ""
            full = {name: line.split()[0] for name, line in zip(wanted, said.splitlines()) if " commit " in line}
            found = {}
            if full:
                log = self.git(repo, "log", "--no-walk", "--numstat", "--no-renames", "--format=%x01%H %ct %P", "--stdin",
                               feed="".join(f"{sha}\n" for sha in sorted(set(full.values())))) or ""
                for block in log.split("\x01")[1:]:
                    head, *lines = block.splitlines()
                    sha, at, *parents = head.split()
                    changed = [(path, int(added) if added.isdigit() else 0, int(removed) if removed.isdigit() else 0)
                               for added, removed, path in (line.split("\t", 2) for line in lines if line.count("\t") > 1)]
                    found[sha] = (sha, int(at), len(parents), changed)
            for name in wanted:
                self.commits[repo, name] = found.get(full.get(name))
        return {name: self.commits[repo, name] for name in names if self.commits[repo, name]}

    def revs(self, repo: str, *args: str) -> list[str]:
        return (self.git(repo, "rev-list", "--no-merges", "--first-parent", *args, "--") or "").split()


def test_file(path: str) -> bool:
    *folders, name = path.split("/")
    return "tests" in folders or name.startswith("test_") or name.endswith(("_test.py", "_test.go", ".test.js", ".test.ts"))


def size_of(commits: list[tuple], how: str) -> dict:
    changed = [entry for commit in commits for entry in commit[3]]
    total = lambda rows: {"files": len({path for path, _, _ in rows}), "added": sum(row[1] for row in rows),  # noqa: E731
                          "removed": sum(row[2] for row in rows)}
    return {"found_by": how, "commits": [commit[0] for commit in commits], **total(changed),
            "tests": total([row for row in changed if test_file(row[0])])}


def sizes(run: dict, repos: Repos) -> None:
    """Set each row's `size`: from the base commit to the landed or else the reviewed one, else along the task's
    branch, else from commits its report names that were made while it ran (never for a review or debate task).
    """
    name, ranged, named = run["name"], {}, {}
    shared = [run["config"].get("cwd"), *(run["config"].get("repos") or {})]
    shared += [base["repo"] for key, base in run["kv"].items() if key.startswith("base.") and isinstance(base, dict)]
    for row in run["rows"]:
        num = row["num"]
        base, landed = run["kv"].get(f"base.{num}") or {}, run["kv"].get(f"landed.{num}") or {}
        start, end = row["started"], row["ended"]
        repo = repos.store(base.get("repo")) or repos.store(landed.get("store"))
        branch = f"refs/heads/orch/{name}/T{num}"
        if not repo:
            for path in (run["cwds"].get(num), run["config"].get("cwd")):
                if (found := repos.store(path)) and repos.git(found, "rev-parse", "--verify", "--quiet", branch) is not None:
                    repo = found
                    break
        reviewed = (run["kv"].get(f"reviewed.{num}") or {}).get("head")  # Older runs record no landed commit.
        head, how, shas = None, None, []
        for end_at, source in ((landed.get("commit"), "base and landed commit"), (reviewed, "base and reviewed commit"),
                               (branch, "task branch")):
            if repo and end_at and repos.git(repo, "rev-parse", "--verify", "--quiet", f"{end_at}^{{commit}}") is not None:
                head, how = end_at, source
                break
        if repo and head:
            if base.get("commit"):
                shas = repos.revs(repo, head, f"^{base['commit']}")
            elif start:
                shas, how = repos.revs(repo, f"--since=@{int(start) - EARLY}", head), "task branch"
        if shas:
            found = repos.read(repo, shas)
            # A branch can be fast-forwarded over commits made before the task began.
            shas = [sha for sha in shas if sha in found and (not start or found[sha][1] >= start - EARLY)]
        if shas:
            ranged[num] = (repo, head, shas, how)
        elif repo and num in run["merged"] and reviewed and reviewed == base.get("commit"):
            ranged[num] = (repo, None, [], "merged with nothing to land")
        elif start and end and row["kind"] == "work" and not is_review(run["tasks"][num]):
            try:
                report = (run["folder"] / "tasks" / f"T{num}" / "report.md").read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            words = sorted(set(re.findall(r"\b(?=[0-9a-f]*[0-9])[0-9a-f]{7,40}\b", report)))
            for path in [run["cwds"].get(num), *shared]:
                if not words or not (repo := repos.store(path)):
                    continue
                found = sorted({c[0]: c for c in repos.read(repo, words).values()
                                if c[2] < 2 and int(start) <= c[1] <= end + EARLY}.values(), key=lambda c: (c[1], c[0]))
                if found:
                    named[num] = (repo, [c[0] for c in found])
                    break

    # A branch that took in another task's branch holds its commits: they stay with the task that made them.
    original = {num: set(entry[2]) for num, entry in ranged.items()}
    for num, (repo, head, shas, how) in list(ranged.items()):
        others: set[str] = set()
        for other, (there, theirs, _, _) in ranged.items():
            if other != num and there == repo and theirs and head and original[num] & original[other] \
                    and repos.git(repo, "merge-base", "--is-ancestor", theirs, head) is not None \
                    and repos.git(repo, "merge-base", "--is-ancestor", head, theirs) is None:
                others |= original[other]
        ranged[num] = (repo, head, [sha for sha in shas if sha not in others], how)

    taken = {sha for entry in ranged.values() for sha in entry[2]}
    claims = Counter(sha for _, shas in named.values() for sha in shas)
    for row in run["rows"]:
        num = row["num"]
        if num in ranged:
            repo, _, shas, how = ranged[num]
        elif num in named:
            repo, shas = named[num]
            shas = [sha for sha in shas if sha not in taken and claims[sha] == 1]
            how = "commits named in its report, made while it ran"
            if not shas:
                unknown(row, "size", "the commits its report names belong to other tasks or are named by several")
                continue
        else:
            read_only = row["kind"] != "work" or is_review(run["tasks"][num])
            unknown(row, "size", "a review or debate task with no commit of its own on record" if read_only
                    else "no commit found for the task")
            continue
        found = repos.read(repo, shas)
        row["size"] = size_of([found[sha] for sha in sorted(shas, key=lambda s: (found[s][1], s))], how)
        row["repo"] = repo


class Unread(Exception):
    """A Git read that failed: what it would have said is unknown, not nothing."""


def later_changes(rows: list[dict], repos: Repos) -> None:
    """For each repository, blame the lines every later commit removed, and give them back to their tasks.

    Sets `later_changes` (any commit but the task's own, of another task or of none) and, of those, `later_fixes`.
    Merge commits are not read.
    """
    fields = ("later_changes", "later_fixes")
    nothing = {"lines": 0, "commits": [], "hint_not_proof": True}
    by_repo = defaultdict(list)
    for row in rows:
        for field in fields:
            if row["size"] is None:
                unknown(row, field, "the size of its change is unknown")
            else:
                row[field] = dict(nothing)
        if row["size"] and row["size"]["commits"]:
            by_repo[row["repo"]].append(row)
    for repo, mine in sorted(by_repo.items()):
        owners = {sha for row in mine for sha in row["size"]["commits"]}
        first = min(commit[1] for commit in repos.read(repo, sorted(owners)).values())
        log = repos.git(repo, "log", "--all", "--no-merges", f"--since=@{first}", "--format=%H %P%x09%s")
        if log is None:
            for row in mine:
                for field in fields:
                    unknown(row, field, "Git could not list later commits")
            continue
        # task commit to {(file and line in that commit): the commits that removed it}, wherever the file went since.
        hits = defaultdict(lambda: defaultdict(set))
        fixes = set()
        entries = [line.split("\t", 1) for line in log.split("\n") if "\t" in line]
        try:
            for ids, subject in reversed(entries):
                if len(ids.split()) != 2:
                    continue
                later, parent = ids.split()
                if subject.lower().startswith("fix") or "fix(" in subject.lower():
                    fixes.add(later)
                for path, ranges in removed_lines(repos, repo, parent, later):
                    said = repos.git(repo, "blame", "--line-porcelain", f"--since=@{first - EARLY}",
                                     *(f"-L{start},+{count}" for start, count in ranges), parent, "--", path)
                    if said is None:
                        raise Unread("Git could not blame the lines a later commit removed")
                    for line in said.split("\n"):
                        if match := re.match(r"([0-9a-f]{40,64}) (\d+) \d+", line):
                            sha, at = match[1], int(match[2])
                        elif line.startswith("filename ") and sha in owners and sha != later:
                            hits[sha][line[9:], at].add(later)
        except Unread as exc:  # What was not read could be any task's lines.
            for row in mine:
                for field in fields:
                    unknown(row, field, str(exc))
            continue
        for row in mine:
            own = set(row["size"]["commits"])
            for field in fields:
                lines = [[c for c in found if c not in own and (field == "later_changes" or c in fixes)]
                         for sha in sorted(own) for found in hits.get(sha, {}).values()]
                row[field] = {"lines": sum(map(bool, lines)), "commits": sorted({c for found in lines for c in found}),
                              "hint_not_proof": True}


def removed_lines(repos: Repos, repo: str, parent: str, commit: str):
    """(path before, [(first line, count)]) for every file the commit removed or rewrote lines of."""
    said = repos.git(repo, "diff", "-U0", "-M", "--no-color", "--no-ext-diff", "--src-prefix=a/", "--dst-prefix=b/",
                     "--ignore-submodules=all", parent, commit, "--")  # A submodule has no lines to blame.
    if said is None:
        raise Unread("Git could not compare a later commit with its parent")
    path, ranges, header = None, [], False
    for line in said.split("\n"):
        if line.startswith("diff --git "):
            if path and ranges:
                yield path, ranges
            path, ranges, header = None, [], True
        elif header and line.startswith("--- a/"):
            path = line[6:].rstrip("\t")
        elif line.startswith("@@ "):
            header = False
            start, _, count = line.split()[1][1:].partition(",")
            if int(count or 1):
                ranges.append((int(start), int(count or 1)))
    if path and ranges:
        yield path, ranges


# -- findings ---------------------------------------------------------------
def numbered(report: str) -> int | None:
    """How many findings a review report numbers, or None when the rule does not fit.

    In the first heading that names findings, defects or corrections: the `1.` lines and `### 1.` headings of that
    section. Without such a heading: the `## 1.` headings. Either way they must run 1, 2, 3 and so on.
    """
    lines = report.split("\n")
    heads = [(i, len(m[1]), m[2]) for i, line in enumerate(lines) if (m := re.match(r"(#+) +(.*)", line))]
    section = next((h for h in heads if h[1] > 1 and re.search(r"(?i)finding|defect|correction", h[2])), None)
    if section:
        end = next((i for i, level, _ in heads if i > section[0] and level <= section[1]), len(lines))
        pattern, lines = r"(?:#+ +)?(?:\*\*)?(\d+)\. ", lines[section[0] + 1:end]
    else:
        pattern = r"##+ +(?:\*\*)?(\d+)\. "
    found = [int(m[1]) for line in lines if (m := re.match(pattern, line))]
    return len(found) if found and found == list(range(1, len(found) + 1)) else None


def debate_findings(run: dict, debate: dict) -> dict:
    """Distinct ids in the attack results of all rounds, and how many of them were upheld."""
    ids, read = set(), False
    for path in sorted((run["folder"] / "debates" / f"D{debate['id']}").glob("round-*/attack.json")):
        try:
            ids |= {str(item["id"]) for item in json.loads(path.read_text(encoding="utf-8"))["findings"]}
            read = True
        except (OSError, ValueError, KeyError, TypeError):
            return {"findings": None, "upheld": None}
    points = run["kv"].get(f"debate.{debate['id']}")
    return {"findings": len(ids) if read else None,
            "upheld": sum(p.get("ruling") == "upheld" for p in points) if isinstance(points, list) else None}


def is_review(task: dict) -> bool:
    """A work task recorded as `review`, or without that record titled as a review or check: `Review ...`,
    `Check ...`, `Final ... check`, `Cross-vendor review ...`.
    """
    if task.get("kind", "work") != "work":
        return False
    if task.get("work_kind"):
        return task["work_kind"] == "review"
    return bool(re.match(r"(?i)(review|check)\b|(final|cross-vendor)\b.*?\b(review|check)\b", task.get("title") or ""))


def report_count(run: dict, num: int) -> int | None:
    try:
        return numbered((run["folder"] / "tasks" / f"T{num}" / "report.md").read_text(encoding="utf-8", errors="replace"))
    except OSError:
        return None


def attack_count(run: dict, num: int) -> int | None:
    try:
        found = json.loads((run["folder"] / "tasks" / f"T{num}" / "result.json").read_text(encoding="utf-8"))["findings"]
        return len({str(item["id"]) for item in found})
    except (OSError, ValueError, KeyError, TypeError):
        return None


def review_by(run: dict, row: dict) -> str | None:
    """Why this finished task counts as one that produces findings, or None. Needs the row's size."""
    task = run["tasks"][row["num"]]
    if task.get("status") not in ("review", "accepted"):
        return None
    if task.get("kind") == "attack":
        return "attack task"
    if is_review(task):
        return "recorded as a review" if task.get("work_kind") else "its title"
    pool = (run["config"].get("pools") or {}).get(task.get("pool")) or {}
    if (task.get("kind", "work") == "work" and not task.get("work_kind") and pool.get("class") == "think"
            and not (row["size"] or {}).get("commits") and report_count(run, row["num"]) is not None):
        return "thinking pool, no commit, numbered report"
    return None


def findings(run: dict) -> None:
    """What each task's review found against it (`debates`, `reviews`) and what it found itself (`findings_made`)."""
    reviews = defaultdict(list)
    for row in run["rows"]:
        row["review_by"], row["findings_made"] = review_by(run, row), None
        if not row["review_by"]:
            continue
        attack = row["review_by"] == "attack task"
        row["findings_made"] = (attack_count if attack else report_count)(run, row["num"])
        if row["findings_made"] is None:
            unknown(row, "findings_made", "no readable attack result" if attack
                    else "its report does not number its findings in a way the rule reads")
        covered = [dep for dep in dependencies(run["tasks"][row["num"]]) if dep in run["tasks"]]
        for dep in covered if not attack else ():
            reviews[dep].append({"task": row["task"], "listed_dependencies": len(covered),
                                 "findings": row["findings_made"]})
    for row in run["rows"]:
        row["reviews"] = reviews.get(row["num"], [])
        row["debates"] = [{"debate": f"D{d['id']}", "kind": "debate" if d.get("max_rounds") else "check",
                           "outcome": d.get("outcome"), **debate_findings(run, d)}
                          for d in run["debates"] if d.get("task") == row["num"]]
        for field, why in (("reviews", "a review report does not number its findings in a way the rule reads"),
                           ("debates", "a debate has no readable attack result")):
            if any(item["findings"] is None for item in row[field]):
                row["unknown"][field] = why  # The entries stay: only their count is unknown.


# -- one run ------------------------------------------------------------------
def unknown(row: dict, field: str, why: str) -> None:
    row[field] = None
    row["unknown"][field] = why


def dependencies(task: dict) -> list[int]:
    try:
        return [int(dep) for dep in json.loads(task.get("deps") or "[]")]
    except (ValueError, TypeError):
        return []


def read_run(folder) -> dict:
    """Everything of one run's database. SELECT * so that an older run's missing columns do not matter."""
    config = json.loads((folder / "run.json").read_text(encoding="utf-8"))
    with closing(spend.read_only(folder)) as db:
        db.execute("BEGIN")  # One moment of a live run.
        tables = {name: [dict(row) for row in db.execute(f"SELECT * FROM {name}")]  # noqa: S608
                  for name in ("tasks", "panes", "kv", "events", "debates")}
    kv = {}
    for row in tables["kv"]:
        kv[row["key"]] = json.loads(row["value"])
    events = sorted(tables["events"], key=lambda e: e["id"])
    merged = {int(e["body"][1:]) for e in events if e["kind"] == "merge" and re.fullmatch(r"T\d+", e["body"])}
    return {"name": folder.name, "folder": folder, "config": config, "kv": kv, "events": events, "merged": merged,
            "tasks": {t["num"]: t for t in tables["tasks"]}, "panes": tables["panes"], "debates": tables["debates"],
            "status": kv.get("status") or "", "cwds": {t["num"]: t.get("cwd") for t in tables["tasks"]}}


def usage(run: dict, codex_files: dict) -> tuple[dict, dict]:
    """Calls by task (None for the orch and anything on no task), and the run's section of the output."""
    missed, unread = Counter(), []
    sources = spend.sources_of(run["panes"], codex_files, unread)
    readable = {pane.get("name") for sharing in sources.values() for pane in sharing}
    run["without_log"] = Counter(pane.get("task") for pane in run["panes"] if pane.get("name") not in readable)
    used = defaultdict(lambda: {"models": defaultdict(lambda: [0] * len(COUNTS)), "efforts": Counter(),
                                "model_calls": Counter(), "helpers": 0})
    outside, now = [], time.time()
    for vendor, pane, model, _, counts, effort in spend.attributed(sources, run["status"], missed, unread, outside):
        mine = used[pane.get("task")]
        mine["models"][vendor, model] = [a + b for a, b in zip(mine["models"][vendor, model], (1, *counts))]
        mine["model_calls"][model] += 1
        if effort != "unknown":
            mine["efforts"][effort] += 1
    run["near"] = Counter()
    for sharing, at in outside:
        tasks = {pane.get("task") for pane in sharing}
        away = min(max((pane.get("started") or 0) - at, at - (
            now if run["status"] == "active" and pane.get("status") in LIVE else pane.get("seen") or 0))
            for pane in sharing)
        if len(tasks) == 1 and away <= NEAR:
            run["near"][tasks.pop()] += 1
    helpers = 0
    for (vendor, path), sharing in sorted(sources.items()):
        for log in spend.subagent_logs(path) if vendor == "claude" else ():
            helpers += 1
            tasks = {pane.get("task") for pane in sharing}
            if len(tasks) > 1:  # One session over several tasks: the log's first line says when it started.
                try:
                    with log.open(encoding="utf-8", errors="replace") as handle:
                        at = event_time(json.loads(handle.readline()).get("timestamp"))
                except (OSError, ValueError, AttributeError):
                    at = 0
                pane = spend.pane_at(sharing, at, run["status"], now)
                tasks = {pane.get("task") if pane else None}
            used[tasks.pop()]["helpers"] += 1
    not_counted = unread + [f"{count} {what}" for what, count in sorted(missed.items())]
    if helpers:
        not_counted.append(f"{helpers} subagent logs of Claude panes")
    total = lambda keys: {name: sum(entry[i] for key in keys for entry in used[key]["models"].values())  # noqa: E731
                          for i, name in enumerate(COUNTS)}
    section = {"run": run["name"], "status": run["status"], "tasks": len(run["tasks"]),
               "on_tasks": total([key for key in used if key in run["tasks"]]),
               "off_tasks": total([key for key in used if key not in run["tasks"]]),
               "total": total(list(used)), "not_counted": not_counted}
    return used, section


def build_row(run: dict, num: int, used: dict) -> dict:
    task, config, kv = run["tasks"][num], run["config"], run["kv"]
    panes = sorted((p for p in run["panes"] if p.get("task") == num), key=lambda p: (p.get("started") or 0, p["name"]))
    row = {"run": run["name"], "task": f"T{num}", "num": num, "unknown": {}, "title": task.get("title"),
           "pool": task.get("pool"), "kind": task.get("kind", "work"), "status": task.get("status"),
           "dependencies": [f"T{dep}" for dep in dependencies(task)], "size": None, "later_fixes": None}

    mine = used.get(num) or {"models": {}, "efforts": Counter(), "model_calls": Counter(), "helpers": 0}
    weights = config.get("spend_weights") or spend.WEIGHTS
    pool = (config.get("pools") or {}).get(task.get("pool")) or {}
    # A pane that tmux could not open (dead, never given an id) says nothing of what ran.
    placed = [p for p in panes if p.get("pane_id") or p.get("status") != "dead"]
    for field, seen in (("model", mine["model_calls"]), ("effort", mine["efforts"])):
        found = [(spend.plain(name), "session log") for name, _ in sorted(seen.items(), key=lambda i: (-i[1], i[0]))
                 if name != "unknown"]
        ran = task.get(f"ran_{field}")  # Set at launch, then by the status line of a Claude pane.
        started = next((p[field] for p in reversed(placed) if p.get(field)), None)
        how = "of the launch" if not started else "started with" if ran == started else "seen in its pane"
        for value, source in ((ran, f"task record: {how}"), (started, "pane record: started with"),
                              (task.get(field), "task setting"), (pool.get(field), "pool setting")):
            if not found and value:
                found = [(spend.plain(value), source)]
        if found:
            row[field], row[f"{field}_source"] = found[0][0], found[0][1]
            row[f"all_{field}s"] = [name for name, _ in found]
        else:
            unknown(row, field, "no log, pane or setting says")
    for field in ("work_kind", "work_by"):
        row[field] = task.get(field)
        if not row[field]:
            unknown(row, field, "not recorded for the task" if field in task else "the run records no kind of work")

    by_model = []
    for (vendor, model), counts in sorted(mine["models"].items()):
        weight = spend.weight_of(weights, model)
        by_model.append({"vendor": vendor, "model": model, **dict(zip(COUNTS, counts)),
                         "weighted": sum(w * n for w, n in zip(weight, counts[1:])) if weight else None})
    if by_model:
        row["calls"] = sum(entry["calls"] for entry in by_model)
        row["tokens"] = {name: sum(entry[name] for entry in by_model) for name in spend.FIELDS}
        row["by_model"] = by_model
        row["panes_without_a_log"] = run["without_log"][num]
        if len(by_model) == 1 and by_model[0]["weighted"] is not None:
            row["weighted"] = by_model[0]["weighted"]
        else:
            unknown(row, "weighted", "several models: see by_model" if len(by_model) > 1 else "no weights for its model")
    else:
        why = "no pane worked on it" if not panes else "no call could be read from its panes' logs"
        for field in ("calls", "tokens", "weighted"):
            unknown(row, field, why)
    row["subagent_logs"] = mine["helpers"]
    if near := run["near"][num]:
        row["incomplete"] = (f"{near} {'call' if near == 1 else 'calls'} within {NEAR} s outside the time of its panes "
                             "not counted")

    stamps = lambda kind: [e["at"] for e in run["events"] if e["kind"] == kind and e["body"].startswith(f"T{num} ")]  # noqa: E731
    starts = stamps("start") or [p["started"] for p in panes if p.get("started")]
    ends = stamps("report")
    row["started"], row["ended"] = min(starts, default=None), max(ends, default=None)
    if row["started"] and row["ended"] and row["ended"] >= row["started"]:
        row["time_seconds"] = round(row["ended"] - row["started"])
    else:
        unknown(row, "time_seconds", "not started" if not row["started"] else "no report after its start")
    now = time.time()
    row["open_seconds"] = round(sum(max(0, (now if run["status"] == "active" and p.get("status") in LIVE
                                            else p.get("seen") or 0) - (p.get("started") or 0))
                                    for p in panes if p.get("started")))
    row["declined"], row["refused"] = kv.get(f"declined.{num}"), kv.get(f"refused.{num}")
    row["moved"] = kv.get(f"moved_task.{num}")  # A fallback within the provider.
    row["status"] = refusal.label(row["status"], row["declined"], row["refused"])
    row["stops"] = refusal.stops(kv.get, num)
    row["sent_back"], row["crashes"], row["panes"] = task.get("revisions"), task.get("crashes"), len(panes)

    said = [e["body"].split(": ", 2)[1] for e in run["events"]
            if e["kind"] == "tests" and e["body"].startswith(f"T{num}: ") and ": " in e["body"][len(f"T{num}: "):]]
    latest = kv.get(f"tested.{num}") or {}
    if kv.get(f"test.{num}") or latest or said:
        counts = Counter(said)
        if not said and latest.get("status"):
            counts[latest["status"]] += 1
        row["tests"] = {"passed": counts["passed"], "failed": counts["failed"],
                        "latest": latest.get("status") if latest.get("status") in ("passed", "failed", "no result") else None}
        if not counts["passed"] + counts["failed"]:
            unknown(row, "tests", NOT_RUN)
    else:
        unknown(row, "tests", "no test command was run by code")
    for field in ("title", "pool", "status", "sent_back", "crashes"):
        if row[field] is None:
            unknown(row, field, "not in this run's database")
    return row


# -- all runs -----------------------------------------------------------------
def folders(name: str | None) -> list:
    if name:
        return [spend.locate(name)]
    if not home().is_dir():
        return []
    return sorted((path for path in home().iterdir() if not path.is_symlink() and path.is_dir()
                   and ((path / "state.db").is_file() or (path / "run.json").is_file())), key=lambda p: p.name)


def collect(name: str | None = None) -> dict:
    repos, codex_files = Repos(), spend.codex_logs()
    rows, runs, broken = [], [], []
    for folder in folders(name):
        try:
            run = read_run(folder)
            used, section = usage(run, codex_files)
            run["rows"] = [build_row(run, num, used) for num in sorted(run["tasks"])]
        except (OSError, sqlite3.Error, ValueError, KeyError, TypeError, AttributeError) as exc:
            broken.append({"run": folder.name, "why": f"its files could not be read ({type(exc).__name__})"})
            continue
        try:
            sizes(run, repos)
        except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
            for row in run["rows"]:
                unknown(row, "size", f"Git or the run's records could not be read ({type(exc).__name__})")
        try:
            findings(run)  # After the sizes: a task with commits is not taken for a review by its pool.
        except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
            broken.append({"run": folder.name, "why": f"its findings could not be read ({type(exc).__name__})"})
            continue
        rows += run["rows"]
        runs.append(section)
    try:
        later_changes(rows, repos)
    except (OSError, ValueError, KeyError) as exc:
        for row in rows:
            for field in ("later_changes", "later_fixes"):
                unknown(row, field, f"Git could not be read ({type(exc).__name__})")
    active = {section["run"] for section in runs if section["status"] == "active"}
    running = (f"{sum(row['run'] in active for row in rows)} of {len(rows)} rows belong to runs still active and may "
               "change.")
    unfilled = {}
    for field in FIELDS:
        without = [row for row in rows if field in row["unknown"]]
        why = Counter(row["unknown"][field] for row in without)
        unfilled[field] = {"rows": len(without), "outside_active_runs": sum(row["run"] not in active for row in without),
                           "why": dict(sorted(why.items()))}
    for row in rows:
        for private in ("num", "repo", "started", "ended"):
            row.pop(private, None)
    return {"notes": [WEIGHTED, "later_changes and later_fixes: " + HINT, REVIEWS, SHARED, TIMES, running],
            "rows": rows, "row_count": len(rows), "unfilled": unfilled, "runs": runs, "broken": broken}


# -- calls in order ----------------------------------------------------------
def clip(text: object) -> str:
    if not isinstance(text, str):
        text = json.dumps(text, ensure_ascii=False)
    return text if len(text) <= TEXT else f"{text[:TEXT // 2]}\n...\n{text[-TEXT // 2:]}"


def parts(content: object) -> str:
    """The words of a message or an output, whichever shape the log gives it."""
    if isinstance(content, str):
        return content
    return "\n".join(str(block.get("text") or "") for block in content or [] if isinstance(block, dict))


def new_call(at: float, model: object, effort: object, got: list, ident: object = None) -> dict:
    return {"at": at, "model": spend.plain(model), "effort": spend.plain(effort), "got": got, "said": [],
            "tools": [], "ends": False, "ident": ident}


def claude_timeline(path) -> list[dict]:
    """Every call of one log with what it received, said and ran. `ends`: its turn ended after it."""
    calls, messages, tools, got = [], {}, {}, []
    for record in spend.records(path, Counter()):
        try:
            kind, message = record.get("type"), record.get("message") or {}
            if record.get("isSidechain"):
                continue
            if kind == "assistant" and message.get("usage") and message.get("model") != "<synthetic>":
                ident = message.get("id") or len(calls)
                if ident not in messages:
                    messages[ident] = new_call(event_time(record.get("timestamp")), message.get("model"),
                                               record.get("effort"), got, ident)
                    calls.append(messages[ident])
                    got = []
                for block in message.get("content") or []:
                    if block.get("type") == "text" and block.get("text", "").strip():
                        messages[ident]["said"].append(clip(block["text"]))
                    elif block.get("type") == "tool_use":
                        tool = {"name": str(block.get("name")), "input": block.get("input") or {}, "output": ""}
                        tool["input"] = {key: clip(value) for key, value in tool["input"].items()}
                        messages[ident]["tools"].append(tool)
                        tools[block.get("id")] = tool
            elif kind == "user" and not record.get("isMeta"):
                content = message.get("content")
                if isinstance(content, str):
                    got.append(clip(content))
                    continue
                for block in content or []:
                    if block.get("type") == "tool_result" and block.get("tool_use_id") in tools:
                        tools[block["tool_use_id"]]["output"] = clip(parts(block.get("content")))
                    elif block.get("type") == "text":
                        got.append(clip(block.get("text", "")))
            elif kind == "attachment" and (record.get("attachment") or {}).get("type") == "queued_command":
                got.append(clip(parts(record["attachment"].get("prompt"))))
            elif kind == "system" and record.get("subtype") == "turn_duration" and calls:
                calls[-1]["ends"] = True
        except (AttributeError, KeyError, TypeError, ValueError):
            continue
    return calls


def codex_timeline(path) -> list[dict]:
    calls, tools, got, said, ran = [], {}, [], [], []
    model, effort, seen = None, None, set()
    for record in spend.records(path, Counter()):
        try:
            payload = record.get("payload") or {}
            kind, what = record.get("type"), payload.get("type")
            if kind == "turn_context":
                model, effort = payload.get("model"), payload.get("effort")
            elif kind == "response_item" and what == "message":
                words = parts(payload.get("content"))
                if payload.get("role") == "assistant":
                    said.append(clip(words))
                elif payload.get("role") == "user" and not words.lstrip().startswith(("<", "# AGENTS.md")):
                    got.append(clip(words))
            elif kind == "response_item" and what in ("custom_tool_call", "function_call"):
                tool = {"name": str(payload.get("name")), "output": "",
                        "input": clip(payload.get("input") or payload.get("arguments") or "")}
                ran.append(tool)
                tools[payload.get("call_id")] = tool
            elif kind == "response_item" and what in ("custom_tool_call_output", "function_call_output"):
                if payload.get("call_id") in tools:
                    tools[payload["call_id"]]["output"] = clip(parts(payload.get("output")))
            elif kind == "event_msg" and what == "token_count":
                total = json.dumps((payload.get("info") or {}).get("total_token_usage"), sort_keys=True)
                if total == "null" or total in seen:
                    continue
                seen.add(total)
                calls.append({**new_call(event_time(record.get("timestamp")), model, effort, got), "said": said,
                              "tools": ran})
                got, said, ran = [], [], []
            elif kind == "event_msg" and what == "task_complete" and calls:
                calls[-1]["ends"] = True
        except (AttributeError, KeyError, TypeError, ValueError):
            continue
    return calls


def pane_calls(run: dict, codex_files: dict) -> dict[str, list[dict]]:
    """Pane name to its calls in order. A session that several panes wrote is split by their times."""
    calls, counted, now = defaultdict(list), set(), time.time()
    for (vendor, path), sharing in sorted(spend.sources_of(run["panes"], codex_files, []).items()):
        try:
            found = (codex_timeline if vendor == "codex" else claude_timeline)(path)
        except OSError:
            continue
        for call in found:
            pane = spend.pane_at(sharing, call["at"], run["status"], now)
            if pane and call["ident"] not in counted:
                if call["ident"] is not None:
                    counted.add(call["ident"])
                calls[pane["name"]].append(call)
    return dict(calls)


def tool_text(call: dict) -> str:
    return "\n".join(f'"{t["name"]}" ' + (t["input"] if isinstance(t["input"], str)
                     else " ".join(map(str, t["input"].values()))) for t in call["tools"])


# -- moments -------------------------------------------------------------------
MOVES = re.compile(r'apply_patch|"(Edit|Write|NotebookEdit|SendMessage|spawn_agent)" |write_text|\bsed -i|\btee\b'
                   r'|\bcat\b[^|;\n]*>|\borch(\.py)? +(say|report|decide|settle|ask|add|accept|revise|cancel|merge|edit'
                   r'|park|verdict|uphold|finish|debate|check|review|scale)\b')


def orch_command(words: str) -> str:
    return rf"\borch(\.py)? +{words}"


def lead_call(run: dict, pattern: str, at: float) -> tuple[str, int] | None:
    """The call of a lead pane that ran this command and led to the event at this time."""
    found = [(at - call["at"], name, i) for name in run["leads"] for i, call in enumerate(run["calls"].get(name, []))
             if -5 <= at - call["at"] <= 180 and re.search(pattern, tool_text(call))]
    return min(found)[1:] if found else None


def candidate(run: dict, kind: str, num: int | None, at: float, pane: str | None = None,
              span: tuple[int, int] | None = None, **about) -> dict:
    """`span` is the first and last index of its calls in `pane`."""
    calls = run["calls"].get(pane, [])[span[0]:span[1] + 1] if span else []
    keys = [(run["name"], pane, i) for i in range(span[0], span[1] + 1)] if span else []
    return {"kind": kind, "run": run["name"], "num": num, "pane": pane, "span": span, "keys": keys, "about": about,
            "from": calls[0]["at"] if calls else at, "to": calls[-1]["at"] if calls else at}


def on_lead(run: dict, kind: str, num: int | None, at: float, pattern: str, **about) -> dict:
    found = lead_call(run, pattern, at)
    pane, i = found if found else (None, None)
    return candidate(run, kind, num, at, pane, (i, i) if found else None, when=at, **about)


def task_events(run: dict, num: int) -> list[dict]:
    return [e for e in run["events"] if e["body"].startswith((f"T{num} ", f"T{num}:"))]


def sent_back(run: dict) -> list[dict]:
    found = []
    for num in run["tasks"]:
        reported = failed = None
        for event in task_events(run, num):
            if event["kind"] == "report" and not event["body"].startswith(f"T{num} parked"):
                reported, failed = event["at"], None
            elif event["kind"] == "tests" and ": failed" in event["body"]:
                failed = event["at"]
            elif event["kind"] == "start" and reported:
                pattern = orch_command(rf"revise +(--run +\S+ +)?[Tt]{num}\b")
                revised = [(call["at"], name, i) for name in run["leads"]
                           for i, call in enumerate(run["calls"].get(name, []))
                           if reported - 5 <= call["at"] <= event["at"] and re.search(pattern, tool_text(call))]
                if revised:
                    at, name, i = max(revised)
                    found.append(candidate(run, "sent-back", num, at, name, (i, i), by="lead", when=at,
                                           restarted=event["at"]))
                else:
                    found.append(candidate(run, "sent-back", num, failed or event["at"], by="tests" if failed else "unknown",
                                           when=failed or event["at"], restarted=event["at"]))
                reported = None
    return found


def report_call(run: dict, num: int, at: float) -> tuple[str, int, bool] | None:
    """(pane, index, fallback) of the call that filed the task's report at this time."""
    calls = [(call, p["name"], i) for p in run["panes"] if p.get("task") == num
             for i, call in enumerate(run["calls"].get(p["name"], []))]
    command = orch_command(r"report +(--run +\S+ +)?(?!parked)")
    said = [(abs(at - call["at"]), name, i) for call, name, i in calls
            if -EARLY <= at - call["at"] <= 180 and re.search(command, tool_text(call))]
    if said:
        return *min(said)[1:], False
    before = [(call["at"], name, i) for call, name, i in calls if call["at"] <= at]
    return (*max(before)[1:], True) if before else None


def review_moments(run: dict, returned: list[dict], missed: Counter) -> list[dict]:
    found = []
    debates = {d["id"]: d for d in run["debates"]}
    for row in run["rows"]:
        num, task = row["num"], run["tasks"][row["num"]]
        if not row["review_by"] or not row["ended"]:
            continue
        attack = row["review_by"] == "attack task"
        covered = [(debates.get(task.get("debate")) or {}).get("task")] if attack else dependencies(task)
        later = [m for m in returned if m["num"] in covered and m["about"]["when"] >= row["ended"]]
        fixes = []
        for other, made in run["tasks"].items():
            if other <= num or made.get("kind", "work") != "work" or is_review(made) or made["created"] < row["ended"]:
                continue
            named = re.search(r"(?i)\bfix|finding|correct", made.get("title") or "")
            if named and num not in dependencies(made):
                try:
                    brief = (run["folder"] / "tasks" / f"T{other}" / "brief.md").read_text(encoding="utf-8", errors="replace")
                except OSError:
                    brief = ""
                named = re.search(rf"\bT{num}\b", brief)
            if num in dependencies(made) or named:
                fixes.append(other)
        count = row["findings_made"]
        if count != 0 and (later or fixes):
            kind = "finding-fixed"
        elif count is None:
            missed["finished reviews left out: findings not numbered and nothing followed"] += 1
            continue
        else:
            kind = "finding-none"
        filed = report_call(run, num, row["ended"])
        if not filed:
            missed["finished reviews left out: no calls on record"] += 1
            continue
        pane, i, fallback = filed
        found.append(candidate(run, kind, num, row["ended"], pane, (i, i), findings=count,
                               covered=[n for n in covered if n], fixes=fixes,
                               sent_back=[m["num"] for m in later], when=row["ended"],
                               **({"fallback": True} if fallback else {})))
    return found


def plan_moments(run: dict) -> list[dict]:
    found = []
    for event in run["events"]:
        body, at = event["body"], event["at"]
        num = int(m[1]) if (m := re.match(r"T(\d+)\b", body)) else None
        if event["kind"] == "task" and num and "new brief" in body:
            found.append(on_lead(run, "plan-changed", num, at, orch_command(rf"edit +.*[Tt]{num}\b"), what="brief"))
        elif event["kind"] == "task" and num and body == f"T{num} cancelled":
            found.append(on_lead(run, "plan-changed", num, at, orch_command(rf"cancel\b.*[Tt]{num}\b"), what="cancel"))
        elif event["kind"] == "route" and num and " goes to " in body:
            found.append(candidate(run, "plan-changed", num, at, what="pool", when=at))
    for name in run["leads"]:
        for i, call in enumerate(run["calls"].get(name, [])):
            if re.search(orch_command(r"scale +(--run +\S+ +)?[\w=]*\d"), tool_text(call)):
                found.append(candidate(run, "plan-changed", None, call["at"], name, (i, i), what="limits", when=call["at"]))
    return found


def decision_moments(run: dict) -> list[dict]:
    found, answers = [], {}
    for event in run["events"]:
        if event["kind"] != "decided" or not (m := re.match(r"(\S+) by (.+?): (.*)", event["body"], re.S)):
            continue
        key, by, answer = m.groups()
        if answers.get(key) == answer:
            continue
        kind = "overturned" if key in answers else "decided"
        answers[key] = answer
        found.append(on_lead(run, kind, None, event["at"], orch_command(r"(settle|decide|ask)\b"), key=key,
                             by="user" if by.startswith("user") else "lead", event=event["id"]))
    return found


def took_over(run: dict) -> list[dict]:
    rank = {}
    for pool in (run["config"].get("pools") or {}).values():
        rank[pool.get("model")] = 2 if pool.get("class") == "think" else 1
    found = []
    for num in run["tasks"]:
        panes = sorted((p for p in run["panes"] if p.get("task") == num), key=lambda p: (p.get("started") or 0, p["name"]))
        for before, after in zip(panes, panes[1:]):
            if rank.get(after.get("model"), 0) > rank.get(before.get("model"), 9):
                count = len(run["calls"].get(after["name"], []))
                if count:
                    found.append(candidate(run, "took-over", num, after["started"], after["name"],
                                           (0, min(count, STRETCH) - 1), before=before["name"], when=after["started"]))
    return found


def stretches(run: dict) -> tuple[list[dict], list[dict], list[dict]]:
    """Long quiet stretches, every stretch of STRETCH worker calls, and every wake of a lead."""
    quiet, worker, wakes = [], [], []
    for pane in sorted(run["panes"], key=lambda p: p["name"]):
        name, num = pane["name"], pane.get("task")
        calls = run["calls"].get(name, [])
        start = 0
        for i, call in enumerate([*calls, None]):
            if call is None or MOVES.search(tool_text(call)):
                if i - start >= QUIET:
                    quiet.append(candidate(run, "long-quiet", num, calls[start]["at"], name, (start, i - 1)))
                start = i + 1
        if name not in run["leads"]:
            worker += [candidate(run, "random-worker", num, calls[i]["at"], name, (i, i + STRETCH - 1))
                       for i in range(len(calls) - STRETCH + 1)]
            continue
        woke = None
        for i, call in enumerate(calls):
            if woke is None and call["got"]:
                woke = i
            if woke is not None and (call["ends"] or i == len(calls) - 1):
                wakes.append(candidate(run, "random-lead", None, calls[woke]["at"], name, (woke, i)))
                woke = None
    return quiet, worker, wakes


def choose(found: dict[str, list[dict]], seed: int) -> tuple[list[dict], dict]:
    """The quotas of MOMENTS_RULE over candidates by kind."""
    drawn = defaultdict(list)
    for kind, entries in found.items():
        drawn[kind] = list(entries)
        random.Random(f"{seed}:{kind}").shuffle(drawn[kind])
    picked, taken, count, passed = [], set(), Counter(), Counter()

    def take(kind: str) -> bool:
        """The next candidate of this kind that overlaps nothing picked."""
        while drawn[kind]:
            entry = drawn[kind].pop(0)
            if taken.isdisjoint(entry["keys"]):
                taken.update(entry["keys"])
                picked.append(entry)
                count[kind] += 1
                return True
            passed[kind] += 1
        return False

    shared = [kind for kind in found if not kind.startswith("random-")]
    for kind in shared:
        if len(found[kind]) < RARE:
            while take(kind):
                pass
    left = OTHER_PICKS - len(picked)
    for kind, quota in (("random-worker", WORKER_PICKS), ("random-lead", LEAD_PICKS)):
        while count[kind] < quota and take(kind):
            pass
    common = [kind for kind in shared if len(found[kind]) >= RARE]
    random.Random(f"{seed}:shares").shuffle(common)
    while left > 0 and common:
        for kind in list(common):
            if left > 0 and take(kind):
                left -= 1
            else:
                common.remove(kind)
    counts = {kind: {"candidates": len(entries), "picked": count[kind], "passed_over_for_overlap": passed[kind]}
              for kind, entries in found.items()}
    return picked, counts


KINDS = ("finding-fixed", "finding-none", "sent-back", "plan-changed", "decided", "overturned", "took-over",
         "long-quiet", "random-worker", "random-lead")


def pick_moments(name: str | None = None, seed: int = SEED, exclude: tuple = ()) -> tuple[dict, list[dict], dict]:
    """The pick as printed, the picked candidates with their spans, and the runs read by name.

    `exclude` holds run names; the word `active` leaves out every run that is still active.
    """
    repos, codex_files = Repos(), spend.codex_logs()
    found = {kind: [] for kind in KINDS}
    runs, left_out, broken, missed, worker_calls = {}, [], [], Counter(), 0
    for folder in folders(name):
        try:
            if folder.name in exclude:
                left_out.append(folder.name)
                continue
            run = read_run(folder)
            if "active" in exclude and run["status"] == "active":
                left_out.append(folder.name)
                continue
            used, _ = usage(run, codex_files)
            run["rows"] = [build_row(run, num, used) for num in sorted(run["tasks"])]
            ends = {row["num"]: row["ended"] for row in run["rows"]}
            sizes(run, repos)
            findings(run)
            for row in run["rows"]:
                row["ended"] = ends[row["num"]]
            run["calls"] = pane_calls(run, codex_files)
            run["leads"] = sorted(p["name"] for p in run["panes"] if p.get("role") == "orch")
            returned = sent_back(run)
            quiet, worker, wakes = stretches(run)
            for entry in (*returned, *review_moments(run, returned, missed), *plan_moments(run), *decision_moments(run),
                          *took_over(run), *quiet, *worker, *wakes):
                found[entry["kind"]].append(entry)
            worker_calls += sum(len(calls) for pane, calls in run["calls"].items() if pane not in run["leads"])
            runs[run["name"]] = run
        except (OSError, sqlite3.Error, ValueError, KeyError, TypeError, AttributeError) as exc:
            broken.append({"run": folder.name, "why": f"its files could not be read ({type(exc).__name__})"})
    picked, counts = choose(found, seed)
    # Ids in a shuffled order: neither an id nor its neighbours say anything about kind or run.
    picked.sort(key=lambda m: (m["run"], m["from"], m["pane"] or "", m["kind"]))
    random.Random(f"{seed}:ids").shuffle(picked)
    public = []
    for i, entry in enumerate(picked, 1):
        entry["id"] = f"M{i:03}"
        public.append({"id": entry["id"], "run": entry["run"], "task": f"T{entry['num']}" if entry["num"] else "lead",
                       "pane": entry["pane"], "from": round(entry["from"]), "to": round(entry["to"]),
                       "reason": entry["kind"],
                       **{key: entry["about"][key] for key in ("by", "fallback") if key in entry["about"]}})
    shown = {"rule": MOMENTS_RULE, "seed": seed, "runs": sorted(runs), "left_out": left_out, "broken": broken,
             "worker_calls": worker_calls, "kinds": counts, "not_candidates": dict(missed), "count": len(public),
             "moments": public}
    return shown, picked, runs


# -- words --------------------------------------------------------------------
def short(number: float | None) -> str:
    if number is None:
        return "?"
    for limit, unit in ((1e9, "G"), (1e6, "M"), (1e3, "k")):
        if abs(number) >= limit:
            return f"{number / limit:.1f}{unit}"
    return f"{number:.0f}"


def span(seconds: int | None) -> str:
    return "?" if seconds is None else f"{seconds // 3600}h{seconds % 3600 // 60:02}" if seconds >= 3600 else f"{seconds // 60}m"


def found(row: dict) -> str:
    """Debate findings, then each review's, `12/4` meaning 12 findings in a review that lists 4 dependencies."""
    said = [f"D{'?' if d['findings'] is None else d['findings']}" for d in row["debates"]]
    said += [("?" if r["findings"] is None else str(r["findings"])) + (f"/{r['listed_dependencies']}" if r["listed_dependencies"] > 1 else "")
             for r in row["reviews"]]
    return " ".join(said) or "-"


def text(data: dict) -> str:
    head = (f"{'task':<5}{'title':<32}{'kind':<7}{'pool':<7}{'model':<18}{'effort':<9}{'status':<9}{'lines':>12}"
            f"{'calls':>6}{'weighted':>9}{'time':>6}{'open':>6}{'back':>5}{'tests':>8}{'made':>5}{'found':>7}  fix/any*")
    out, last = [], None
    for row in data["rows"]:
        if row["run"] != last:
            last = row["run"]
            out += ["", last, head]
        size, tests = row["size"], row["tests"]
        model = re.sub(r"^(claude|gpt)-", "", row["model"] or "?") + (f"+{len(row['all_models']) - 1}" if row["model"] and len(row["all_models"]) > 1 else "")
        model += "~" if row["model"] and row["model_source"] != "session log" else ""
        made = "-" if not row["review_by"] else "?" if row["findings_made"] is None else str(row["findings_made"])
        later = "/".join("?" if not row[field] else str(row[field]["lines"]) for field in ("later_fixes", "later_changes"))
        calls = short(row["calls"]) + ("+" if row.get("panes_without_a_log") or row.get("incomplete") else "")
        effort = (row["effort"] or "?")[:6] + (f"+{len(row['all_efforts']) - 1}" if row["effort"] and len(row["all_efforts"]) > 1 else "")
        ran = ("not run" if row["unknown"].get("tests") == NOT_RUN else "-" if not tests
               else f"{tests['passed']}/{tests['failed']}")
        out.append(f"{row['task']:<5}{(row['title'] or '?')[:30]:<32}{(row['work_kind'] or row['kind'])[:6]:<7}"
                   f"{(row['pool'] or '?')[:6]:<7}{model:<17} {effort:<9}{(row['status'] or '?')[:8]:<9}"
                   f"{'?' if not size else '+' + short(size['added']) + ' -' + short(size['removed']):>12}"
                   f"{calls:>6}{short(row['weighted']):>9}{span(row['time_seconds']):>6}"
                   f"{span(row['open_seconds']):>6}{short(row['sent_back']):>5}"
                   f"{ran:>8}{made:>5}{found(row):>7}  {later}")
    out += [f"{row['run']} {row['task']}: {stop.get('pool') or stop['agent']} "
            f"{'declined' if stop['outcome'] == 'declined' else 'was refused'}"
            + (f"; moved to {stop['to']}" if stop.get("to") else "") + "."
            for row in data["rows"] for stop in row.get("stops", [])]
    out += ["", f"? unknown. {WEIGHTED}",
            "model~: from a record or a setting, as no log says. +1: one more model or effort was used.",
            "calls+: some panes had no log, or a call fell just outside every pane's time.",
            "time: first start to last report. open: each pane's start to when it was last seen, added up. Both include "
            "waiting.",
            "tests: passed/failed, run by code. made: findings this attack or review task produced.",
            "found: against this task. D = a debate or check; 12/4 = a review with 12 findings that lists 4 dependencies; "
            "it may have covered more or fewer tasks.",
            f"fix/any*: {HINT}"]
    out += [f"calls+ {row['run']} {row['task']}: {row['incomplete']}." for row in data["rows"] if row.get("incomplete")]
    out += ["", f"{data['row_count']} rows. {data['notes'][-1]} Unfilled (in runs not active):"]
    for field, entry in data["unfilled"].items():
        if entry["rows"]:
            out.append(f"- {field}: {entry['rows']} ({entry['outside_active_runs']}) "
                       f"({'; '.join(f'{why}: {n}' for why, n in entry['why'].items())})")
    out += [f"Could not read {item['run']}: {item['why']}." for item in data["broken"]]
    return "\n".join(out).strip()


def report(name: str | None, as_json: bool = False, moments: bool = False, seed: int = SEED,
           exclude: tuple = ()) -> str:
    if moments:
        return json.dumps(pick_moments(name, seed, exclude)[0], indent=2)
    data = collect(name)
    if name is None:  # Every finished run's costs, for `add` and `move` to show without reading logs.
        done = {section["run"] for section in data["runs"] if section["status"] == "finished"}
        with contextlib.suppress(OSError):
            limits.keep_costs(home(), [row for row in data["rows"] if row["run"] in done])
    return json.dumps(data, indent=2) if as_json else text(data)
