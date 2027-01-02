"""`orch ledger` on made-up runs, logs and a small Git repository. It only reads, and quotes nothing it read."""

import json
import os
import re
import sqlite3
import subprocess
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from test_spend import SECRET, SKILL, claude_line, codex_call, codex_count, codex_turn

import ledger  # noqa: E402
import store  # noqa: E402

T0 = 1_700_000_000


class LedgerTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        env = patch.dict(os.environ, {"CORTEX_ORCH_HOME": str(self.root / "runs"),
                                      "CODEX_HOME": str(self.root / "codex"), "GIT_CONFIG_GLOBAL": os.devnull,
                                      "GIT_CONFIG_NOSYSTEM": "1"})
        env.start()
        self.addCleanup(env.stop)
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self.git("init", "-q", "-b", "main")
        self.base = self.commit("start", T0 - 1000, {"old.py": "keep\n"})

    # -- made-up data ---------------------------------------------------
    def git(self, *args, at=None):
        env = {**os.environ, "GIT_AUTHOR_NAME": "a", "GIT_AUTHOR_EMAIL": "a@b", "GIT_COMMITTER_NAME": "a",
               "GIT_COMMITTER_EMAIL": "a@b"}
        if at:
            env["GIT_AUTHOR_DATE"] = env["GIT_COMMITTER_DATE"] = f"@{at} +0000"
        return subprocess.run(["git", "-C", str(self.repo), *args], check=True, capture_output=True, text=True,
                              env=env).stdout.strip()

    def commit(self, subject, at, files):
        for name, content in files.items():
            (self.repo / name).parent.mkdir(exist_ok=True)
            (self.repo / name).write_text(content)
        self.git("add", "-A")
        self.git("commit", "-qm", f"{subject} {SECRET}", at=at)
        return self.git("rev-parse", "HEAD")

    def run_folder(self, name="one", tasks=(), panes=(), events=(), kv=None, debates=(), columns=True, status="finished"):
        folder = store.home() / name
        folder.mkdir(parents=True)
        (folder / "run.json").write_text(json.dumps({"cwd": str(self.repo), "pools": {
            "sonnet": {"model": "sonnet", "effort": "medium"}, "sol": {"model": "gpt-6.2-sol", "effort": "low"}}}))
        with closing(sqlite3.connect(folder / "state.db")) as db, db:
            db.executescript(store.SCHEMA)
            have = {row[1] for row in db.execute("PRAGMA table_info(tasks)")}
            for column in ("work_kind", "work_by"):
                if columns and column not in have:
                    db.execute(f"ALTER TABLE tasks ADD COLUMN {column} TEXT")
                elif not columns and column in have:
                    db.execute(f"ALTER TABLE tasks DROP COLUMN {column}")
            for table, rows in (("tasks", tasks), ("panes", panes), ("debates", debates)):
                for row in rows:
                    row = {**{"tasks": {"pool": "sonnet", "status": "accepted", "cwd": str(self.repo), "created": T0,
                                        "changed": T0},
                              "panes": {"pane_id": "%1", "role": "worker", "agent": "claude", "status": "reaped"},
                              "debates": {"subject": SECRET, "max_rounds": 0, "created": T0}}[table], **row}
                    db.execute(f"INSERT INTO {table} ({','.join(row)}) VALUES ({','.join('?' * len(row))})",
                               tuple(row.values()))
            for at, kind, body in events:
                db.execute("INSERT INTO events (at,kind,body) VALUES (?,?,?)", (at, kind, body))
            for key, value in {"status": status, **(kv or {})}.items():
                db.execute("INSERT INTO kv VALUES (?,?)", (key, json.dumps(value)))
        return folder

    def log(self, name, *lines):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("\n".join(lines) + "\n")
        return str(path)

    def report(self, folder, num, text):
        task = folder / "tasks" / f"T{num}"
        task.mkdir(parents=True, exist_ok=True)
        (task / "report.md").write_text(text)

    def pane(self, name, task, start, end, *lines):
        return {"name": name, "task": task, "started": start, "seen": end, "model": "sonnet", "effort": "medium",
                "transcript": self.log(f"{name}.jsonl", *lines)}

    def full_run(self):
        # T1 works on a branch and takes in a commit from main. T2 commits straight to main. T3 reviews both.
        self.git("checkout", "-qb", "orch/one/T1")
        first = self.commit("work", T0 + 100, {"code.py": "one\ntwo\nthree\nfour\n", "tests/test_code.py": "check\n"})
        self.git("checkout", "-q", "main")
        other = self.commit("someone else", T0 + 150, {"other.py": "x\n"})
        self.git("checkout", "-q", "orch/one/T1")
        self.git("merge", "-q", "--no-ff", "-m", "Merge main", "main", at=T0 + 200)
        head = self.git("rev-parse", "HEAD")
        self.git("checkout", "-q", "main")
        self.git("merge", "-q", "--ff-only", head)
        second = self.commit("second", T0 + 300, {"second.py": "a\nb\n"})
        tidy = self.commit("tidy", T0 + 900, {"code.py": "one\nTWO\nthree\nfour\n"})  # Not a fix.
        fix = self.commit("fix(code): three", T0 + 1000, {"code.py": "one\nTWO\nTHREE\nfour\n"})
        self.commit("Fix elsewhere", T0 + 1100, {"old.py": "changed\n"})  # Touches no task's lines.
        folder = self.run_folder(
            tasks=[{"num": 1, "title": "Build it", "revisions": 2, "crashes": 1, "work_kind": "build", "work_by": "lead"},
                   {"num": 2, "title": "Second part", "pool": "sol"},
                   {"num": 3, "title": "Review the batch", "deps": "[1, 2]"}],
            panes=[self.pane("w1", 1, T0, T0 + 120,
                             claude_line(T0 + 10, "a", tool=("Bash", SECRET)), claude_line(T0 + 20, "b")),
                   self.pane("w2", 1, T0 + 130, T0 + 250, claude_line(T0 + 140, "c")),
                   self.pane("w3", 2, T0 + 250, T0 + 350, claude_line(T0 + 260, "d")),
                   self.pane("w4", 3, T0 + 400, T0 + 500, claude_line(T0 + 410, "e")),
                   {**self.pane("orch-g1", None, T0, T0 + 600, claude_line(T0 + 1, "f")), "role": "orch"}],
            events=[(T0, "start", "T1 started fresh"), (T0 + 130, "start", "T1 reopened its session"),
                    (T0 + 250, "report", f"T1 done: {SECRET}"), (T0 + 250, "tests", "T1: failed: exit status 1"),
                    (T0 + 260, "tests", "T1: passed: exit status 0"), (T0 + 250, "start", "T2 started fresh"),
                    (T0 + 350, "report", "T2 done"), (T0 + 400, "start", "T3 started fresh"),
                    (T0 + 500, "report", "T3 done")],
            kv={"base.1": {"repo": str(self.repo), "commit": self.base}, "landed.1": {"store": "", "commit": head},
                "test.1": {"command": SECRET}},
            debates=[{"id": 1, "task": 1, "outcome": "findings"}])
        attack = folder / "debates" / "D1" / "round-1"
        attack.mkdir(parents=True)
        (attack / "attack.json").write_text(json.dumps({"findings": [{"id": "A1", "claim": SECRET},
                                                                     {"id": "A2", "claim": SECRET}]}))
        self.report(folder, 2, f"Committed {second[:10]} on top of {first[:10]}. {SECRET}\n")
        self.report(folder, 3, f"# Review\n\n## Findings\n\n1. {SECRET}\n2. {SECRET}\n3. {SECRET}\n\n## Limits\n\n1. x\n")
        return first, other, second, fix, tidy

    def rows(self, data):
        return {(row["run"], row["task"]): row for row in data["rows"]}

    # -- tests ----------------------------------------------------------
    def test_one_row_per_task(self):
        first, other, second, fix, tidy = self.full_run()
        data = ledger.collect()
        one, two, three = (self.rows(data)["one", f"T{n}"] for n in (1, 2, 3))
        self.assertEqual((one["panes"], one["calls"], one["tokens"]["output"]), (2, 3, 60))  # Two panes, one task.
        self.assertEqual((one["model"], one["model_source"], one["effort"], one["effort_source"]),
                         ("claude-sonnet-5", "session log", "medium", "pane record: started with"))
        self.assertEqual((one["work_kind"], one["work_by"], one["sent_back"], one["crashes"]), ("build", "lead", 2, 1))
        self.assertEqual((one["time_seconds"], one["open_seconds"]), (250, 240))
        self.assertEqual((one["tests"]["passed"], one["tests"]["failed"]), (1, 1))
        # The merge commit and the commit it brought in are left out.
        self.assertEqual(one["size"]["commits"], [first])
        self.assertNotIn(other, one["size"]["commits"])
        self.assertEqual((one["size"]["added"], one["size"]["tests"]["added"]), (5, 1))
        self.assertEqual(two["size"]["commits"], [second])  # Named in its report; T1's is not made its own.
        self.assertEqual(two["size"]["found_by"], "commits named in its report, made while it ran")
        self.assertIsNone(three["size"])
        # One later fix removed a line of T1; the other commit that did is not a fix, and T2's lines stayed.
        self.assertEqual((one["later_fixes"]["lines"], one["later_fixes"]["commits"]), (1, [fix]))
        self.assertEqual(two["later_fixes"]["lines"], 0)
        # Any later commit counts as a change, named fix or not.
        self.assertEqual((one["later_changes"]["lines"], one["later_changes"]["commits"]), (2, sorted([tidy, fix])))
        self.assertEqual(two["later_changes"]["lines"], 0)
        self.assertEqual((three["findings_made"], three["review_by"], one["findings_made"], one["review_by"]),
                         (3, "its title", None, None))
        # A review of two tasks is shown as shared, never as three findings of each.
        for row in (one, two):
            self.assertEqual(row["reviews"], [{"task": "T3", "listed_dependencies": 2, "findings": 3}])
        self.assertEqual(one["debates"], [{"debate": "D1", "kind": "check", "outcome": "findings", "findings": 2,
                                           "upheld": None}])
        section = data["runs"][0]
        self.assertEqual((section["on_tasks"]["calls"], section["off_tasks"]["calls"], section["total"]["calls"]), (5, 1, 6))
        self.assertIn("3/2", ledger.text(data))
        self.assertIn("A hint, not proof", ledger.text(data))
        self.assertIn("by its subject only", " ".join(data["notes"]))
        self.assertIn("by its subject only", ledger.text(data))
        table = {line[:2]: line for line in ledger.text(data).split("\n") if re.match(r"T\d ", line)}
        self.assertTrue(table["T1"].endswith("1/2"), table["T1"])
        self.assertIn(" sonnet-5 ", table["T1"])
        self.assertEqual(ledger.collect(), data)

    def test_nothing_from_logs_reports_or_commits_is_shown(self):
        self.full_run()
        for shown in (ledger.report(None), ledger.report("one", as_json=True)):
            self.assertNotIn(SECRET, shown)

    def test_older_run_and_codex_effort(self):
        session = "0" * 8 + "-1111-2222-3333-" + "4" * 12
        self.log(f"codex/sessions/2027/01/01/rollout-{session}.jsonl", codex_turn(), codex_call(SECRET),
                 codex_count(T0 + 10, 100, 50, 10))
        self.run_folder("old", columns=False, tasks=[{"num": 1, "title": "Old", "pool": "sol"},
                                                      {"num": 2, "title": "Never started", "status": "queued"}],
                        panes=[{"name": "w1", "task": 1, "agent": "codex", "session": session, "started": T0,
                                "seen": T0 + 60}])
        data = ledger.collect()
        one, two = (self.rows(data)["old", f"T{n}"] for n in (1, 2))
        self.assertIsNone(one["work_kind"])
        self.assertEqual(data["unfilled"]["work_kind"], {"rows": 2, "outside_active_runs": 2,
                                                        "why": {"the run records no kind of work": 2}})
        self.assertEqual((one["model"], one["model_source"], one["effort"], one["effort_source"]),
                         ("gpt-6.2-sol", "session log", "low", "pool setting"))
        self.assertEqual((two["model"], two["model_source"], two["calls"]), ("sonnet", "pool setting", None))
        self.assertIsNone(one["time_seconds"])
        self.assertIsNone(one["tests"])
        self.assertIsNone(one["size"])

    def test_live_run_is_read(self):
        folder = self.run_folder("live", status="active", tasks=[{"num": 1, "title": "Now", "status": "running"}],
                                 panes=[{**self.pane("w1", 1, T0, T0, claude_line(T0 + 500, "a")), "status": "busy"}])
        writer = sqlite3.connect(folder / "state.db")
        self.addCleanup(writer.close)
        writer.execute("PRAGMA journal_mode=WAL")
        writer.execute("BEGIN IMMEDIATE")
        self.assertEqual(ledger.collect()["rows"][0]["calls"], 1)

    def test_a_broken_run_is_named_and_the_rest_still_read(self):
        self.run_folder("good", tasks=[{"num": 1, "title": "Fine"}])
        bad = store.home() / "bad"
        bad.mkdir()
        (bad / "run.json").write_text("{}")
        (bad / "state.db").write_text(SECRET * 100)
        data = ledger.collect()
        self.assertEqual([row["run"] for row in data["rows"]], ["good"])
        self.assertEqual([item["run"] for item in data["broken"]], ["bad"])
        self.assertIn("Could not read bad", ledger.text(data))
        self.assertNotIn(SECRET, json.dumps(data))

    def test_findings_are_counted_only_when_numbered_in_order(self):
        self.assertEqual(ledger.numbered("## 1. High\ntext\n## 2. Low\n## Checks"), 2)
        self.assertEqual(ledger.numbered("## Findings in order\n### 1. a\n1.5 is not one\n### 2. b\n## Limits\n1. x"), 2)
        self.assertEqual(ledger.numbered("## Findings\n1. **a**\n  1. part of it\n2. b"), 2)
        self.assertIsNone(ledger.numbered("## Findings\nNone."))
        self.assertIsNone(ledger.numbered("## Findings\n1. a\n3. b"))

    def test_findings_a_task_made(self):
        folder = self.run_folder(tasks=[
            {"num": 1, "title": "D1 attack", "kind": "attack"}, {"num": 2, "title": "D2 attack", "kind": "attack"},
            {"num": 3, "title": "Final Codex check of it", "pool": "astra"},
            {"num": 4, "title": "Cross-vendor check of it", "pool": "astra"},
            {"num": 5, "title": "Look into it", "pool": "astra"}, {"num": 6, "title": "Look again", "pool": "astra"},
            {"num": 7, "title": "Live re-check of it"}, {"num": 8, "title": "Check it", "status": "cancelled"}])
        config = json.loads((folder / "run.json").read_text())
        config["pools"]["astra"] = {"class": "think", "model": "gpt-6.3-astra"}
        (folder / "run.json").write_text(json.dumps(config))
        self.report(folder, 1, "no result beside it")
        (folder / "tasks" / "T2").mkdir(parents=True)
        (folder / "tasks" / "T2" / "result.json").write_text(json.dumps({"findings": [{"id": "A1", "claim": SECRET}]}))
        for num, text in ((3, "1. not under a heading"), (4, "## Findings\n1. a\n2. b"), (5, "## Findings\n1. a"),
                          (6, "nothing numbered"), (7, "## Findings\n1. a")):
            self.report(folder, num, text)
        rows = self.rows(ledger.collect())
        said = {n: (rows["one", f"T{n}"]["findings_made"], rows["one", f"T{n}"]["review_by"],
                    "findings_made" in rows["one", f"T{n}"]["unknown"]) for n in range(1, 9)}
        self.assertEqual(said, {
            1: (None, "attack task", True), 2: (1, "attack task", False), 3: (None, "its title", True),
            4: (2, "its title", False), 5: (1, "thinking pool, no commit, numbered report", False),
            6: (None, None, False), 7: (None, None, False), 8: (None, None, False)})

    def test_long_model_names_are_whole(self):
        self.run_folder(tasks=[{"num": 1, "title": "Fine"}],
                        panes=[self.pane("w1", 1, T0, T0 + 10, claude_line(T0 + 1, "a", model="claude-sonnet-5-6"))])
        self.assertIn(" sonnet-5-6 ", ledger.report(None))

    def test_ledger_is_in_the_help(self):
        done = subprocess.run(["python3", str(SKILL / "scripts" / "orch.py"), "--help"], capture_output=True, text=True,
                              env=os.environ)
        self.assertIn("one row per task over all runs", done.stdout, done.stderr)

    def test_command(self):
        self.run_folder("good", tasks=[{"num": 1, "title": "Fine"}])
        done = subprocess.run(["python3", str(SKILL / "scripts" / "orch.py"), "ledger", "good", "--json"],
                              capture_output=True, text=True, env=os.environ)
        self.assertEqual(json.loads(done.stdout)["row_count"], 1, done.stderr)

    # -- moments ----------------------------------------------------------
    def said(self, at, ident, command=None, got=None, ends=False):
        """The log lines of one made-up call."""
        lines = [json.dumps({"type": "user", "message": {"content": f"{got} {SECRET}"}})] if got else []
        lines.append(claude_line(at, ident, tool=("Bash", command or f"ls {SECRET}")))
        if ends:
            lines.append(json.dumps({"type": "system", "subtype": "turn_duration"}))
        return "\n".join(lines)

    def moment_run(self, name="one", status="finished"):
        # T1 is reviewed by T2, which finds two things; the lead sends T1 back. T3 reviews and finds nothing.
        build = [self.said(T0 + 10 + i, f"{name}b{i}", "apply_patch" if i == 0 else None) for i in range(20)]
        lead = [self.said(T0 + 1, f"{name}l0", "orch add", got="start", ends=True),
                self.said(T0 + 300, f"{name}l1", "orch revise T1 'do it'", got="T2 done"),
                self.said(T0 + 310, f"{name}l2", "orch settle --by orch", ends=True),
                self.said(T0 + 600, f"{name}l3", "orch cancel T4", got="T3 done", ends=True)]
        folder = self.run_folder(
            name, status=status,
            tasks=[{"num": 1, "title": "Build", "revisions": 1}, {"num": 2, "title": "Review it", "deps": "[1]"},
                   {"num": 3, "title": "Check again", "deps": "[1]"},
                   {"num": 4, "title": "Spare", "status": "cancelled"}],
            panes=[{**self.pane(f"{name}-w1", 1, T0, T0 + 100, *build), "name": "w1"},
                   {**self.pane(f"{name}-w2", 2, T0 + 150, T0 + 250, self.said(T0 + 200, f"{name}r", "orch report")),
                    "name": "w2"},
                   {**self.pane(f"{name}-w3", 3, T0 + 400, T0 + 500, self.said(T0 + 450, f"{name}c", "orch report")),
                    "name": "w3"},
                   {**self.pane(f"{name}-orch", None, T0, T0 + 900, *lead), "name": "orch-g1", "role": "orch"}],
            events=[(T0 + 5, "start", "T1 started fresh"), (T0 + 120, "report", "T1 done"),
                    (T0 + 210, "report", "T2 done"), (T0 + 320, "start", "T1 reopened its session"),
                    (T0 + 310, "decided", "Q1 by the orch: left"), (T0 + 460, "report", "T3 done"),
                    (T0 + 600, "task", "T4 cancelled"), (T0 + 700, "decided", "Q1 by user: right")])
        self.report(folder, 2, f"## Findings\n\n1. {SECRET}\n2. {SECRET}\n")
        self.report(folder, 3, "## Findings\n\nNone.")
        return folder

    def test_moments_of_each_kind(self):
        self.moment_run()
        shown, picked, _ = ledger.pick_moments()
        counts = {kind: entry["candidates"] for kind, entry in shown["kinds"].items()}
        # T3 numbers nothing and nothing followed it, so it is no candidate.
        self.assertEqual(counts, {"finding-fixed": 1, "finding-none": 0, "sent-back": 1, "plan-changed": 1,
                                  "decided": 1, "overturned": 1, "took-over": 0, "long-quiet": 1,
                                  "random-worker": 13, "random-lead": 3})
        self.assertEqual(sum(shown["not_candidates"].values()), 1)
        by_kind = {m["kind"]: m for m in picked}
        self.assertEqual(by_kind["sent-back"]["about"]["by"], "lead")
        self.assertEqual(by_kind["finding-fixed"]["about"]["findings"], 2)
        self.assertEqual(by_kind["long-quiet"]["span"], (1, 19))
        self.assertIsNone(by_kind["overturned"]["pane"])  # Settled from the terminal: no call of the lead.
        keys = [key for m in picked for key in m["keys"]]
        self.assertEqual(len(keys), len(set(keys)))
        ids = [m["id"] for m in shown["moments"]]
        self.assertEqual(ids, [f"M{i:03}" for i in range(1, len(ids) + 1)])
        times = [m["from"] for m in shown["moments"]]
        self.assertNotEqual(times, sorted(times))  # Ids are dealt in a shuffled order.
        self.assertNotIn(SECRET, json.dumps(shown))
        self.assertEqual(ledger.pick_moments()[0], shown)

    def test_a_review_with_no_findings(self):
        folder = self.moment_run()
        self.report(folder, 3, "## Findings\n1. a\n")  # Numbered, but nothing was sent back after it.
        self.assertEqual(ledger.pick_moments()[0]["kinds"]["finding-none"]["candidates"], 1)

    def test_a_stronger_model_took_over(self):
        folder = self.run_folder(tasks=[{"num": 1, "title": "Hard"}], panes=[
            self.pane("w1", 1, T0, T0 + 10, claude_line(T0 + 1, "a")),
            {**self.pane("w2", 1, T0 + 20, T0 + 30, claude_line(T0 + 21, "b")), "model": "opus"}])
        config = json.loads((folder / "run.json").read_text())
        config["pools"] = {"sonnet": {"class": "do", "model": "sonnet"}, "opus": {"class": "think", "model": "opus"}}
        (folder / "run.json").write_text(json.dumps(config))
        self.assertEqual([m["reason"] for m in ledger.pick_moments()[0]["moments"]], ["took-over"])

    def test_quotas_and_no_call_twice(self):
        def entries(kind, count, first=0):
            return [{"kind": kind, "keys": [("r", kind, first + i)]} for i in range(count)]
        found = {"sent-back": entries("sent-back", 5), "decided": entries("decided", 200),
                 "long-quiet": entries("long-quiet", 30), "finding-fixed": entries("finding-fixed", 200),
                 "random-worker": entries("random-worker", 90), "random-lead": entries("random-lead", 8)}
        picked, counts = ledger.choose(found, 1)
        # 5 rare in full; 95 for the other three: the 30 there are of one, the rest evenly over two.
        got = {kind: entry["picked"] for kind, entry in counts.items()}
        self.assertEqual((got.pop("decided") + got.pop("finding-fixed"), len(picked)), (65, 138))
        self.assertEqual(got, {"sent-back": 5, "long-quiet": 30, "random-worker": 30, "random-lead": 8})
        self.assertLessEqual(abs(counts["decided"]["picked"] - counts["finding-fixed"]["picked"]), 1)
        self.assertEqual(ledger.choose(found, 1)[0], picked)
        self.assertNotEqual(ledger.choose(found, 2)[0], picked)
        same = {"sent-back": entries("sent-back", 1), "random-worker": [{"kind": "random-worker",
                                                                        "keys": [("r", "sent-back", 0)]}]}
        picked, counts = ledger.choose(same, 1)
        self.assertEqual((len(picked), counts["random-worker"]["passed_over_for_overlap"]), (1, 1))

    def test_moments_command_leaves_runs_out(self):
        self.moment_run("one")
        self.moment_run("live", status="active")
        self.moment_run("mine")
        done = subprocess.run(["python3", str(SKILL / "scripts" / "orch.py"), "ledger", "--moments", "--exclude",
                               "active", "--exclude", "mine", "--seed", "7"], capture_output=True, text=True,
                              env=os.environ)
        shown = json.loads(done.stdout)
        self.assertEqual((shown["runs"], shown["left_out"], shown["seed"]), (["one"], ["live", "mine"], 7), done.stderr)
        self.assertNotIn(SECRET, done.stdout)

    def test_codex_calls_in_order(self):
        path = self.log("c.jsonl", codex_turn(), codex_call("orch report"), codex_count(T0 + 10, 100, 50, 10),
                        codex_count(T0 + 11, 100, 50, 10))
        calls = ledger.codex_timeline(Path(path))
        self.assertEqual((len(calls), calls[0]["model"], len(calls[0]["tools"])), (1, "gpt-6.2-sol", 1))

    # -- what a review of the ledger found ----------------------------------
    def test_a_commit_hash_of_digits_only_is_read(self):
        for attempt in range(2000):  # Fixed names and dates, so the same attempt wins every time.
            (self.repo / "n.py").write_text(f"{attempt}\n")
            self.git("add", "-A")
            tree = self.git("write-tree")
            sha = self.git("commit-tree", tree, "-p", self.base, "-m", str(attempt), at=T0 + 100)
            if sha[:7].isdigit():
                break
        self.git("reset", "-q", "--hard", sha)
        folder = self.run_folder(tasks=[{"num": 1, "title": "Build"}], events=[
            (T0, "start", "T1 started fresh"), (T0 + 200, "report", "T1 done")])
        self.report(folder, 1, f"Committed {sha[:7]}.")
        self.assertEqual(ledger.collect()["rows"][0]["size"]["commits"], [sha])

    def test_a_review_moment_is_the_call_that_reported(self):
        folder = self.moment_run()
        # A last answer follows each report within the minute; T3 reports by a way the rule does not see.
        for name, extra in (("one-w2", [self.said(T0 + 200, "oner", "orch report done -m x"),
                                        self.said(T0 + 230, "after")]),
                            ("one-w3", [self.said(T0 + 450, "onec", "true"), self.said(T0 + 500, "late")])):
            self.log(f"{name}.jsonl", *extra)
        self.report(folder, 3, "## Findings\n1. a\n")
        shown, picked, _ = ledger.pick_moments()
        moments = {m["num"]: m for m in picked if m["kind"].startswith("finding")}
        self.assertEqual((moments[2]["span"], moments[3]["span"]), ((0, 0), (0, 0)))
        public = {m["id"]: m for m in shown["moments"]}
        self.assertNotIn("fallback", public[moments[2]["id"]])
        self.assertTrue(public[moments[3]["id"]]["fallback"])

    def test_a_failed_git_read_is_unknown_not_zero(self):
        self.full_run()
        real = ledger.Repos.git
        for broken in ("blame", "diff"):
            def git(repos, repo, *args, broken=broken, **kwargs):
                return None if args[0] == broken else real(repos, repo, *args, **kwargs)
            with patch.object(ledger.Repos, "git", git):
                row = self.rows(ledger.collect())["one", "T1"]
            for field in ("later_changes", "later_fixes"):
                self.assertIsNone(row[field], broken)
                self.assertIn("Git could not", row["unknown"][field])

    def test_a_line_removed_on_two_branches_counts_once(self):
        built = self.commit("build", T0 + 100, {"x.py": "one\ntwo\nthree\nfour\n"})
        first = self.commit("fix one", T0 + 200, {"x.py": "two\nthree\nfour\n"})
        self.git("checkout", "-qb", "second", built)
        self.git("mv", "x.py", "y.py")
        self.git("commit", "-qm", "rename", at=T0 + 300)
        second = self.commit("fix two", T0 + 400, {"y.py": "two\nthree\nfour\n"})
        row = {"size": {"commits": [built]}, "repo": str(self.repo), "unknown": {}}
        ledger.later_changes([row], ledger.Repos())
        for field in ("later_changes", "later_fixes"):
            self.assertEqual((row[field]["lines"], row[field]["commits"]), (1, sorted([first, second])))
        self.assertIn("non-merge commits on any branch", ledger.HINT)

    def test_a_call_just_outside_the_panes_marks_the_row(self):
        log = [claude_line(T0 + 1, "a"), claude_line(T0 + 14, "b"), claude_line(T0 + 500, "far")]
        self.run_folder(tasks=[{"num": 1, "title": "One"}], panes=[self.pane("w1", 1, T0, T0 + 10, *log)])
        data = ledger.collect()
        row = data["rows"][0]
        self.assertEqual((row["calls"], data["runs"][0]["total"]["calls"]), (1, 1))  # As `orch spend` counts.
        self.assertIn("1 call", row["incomplete"])
        said = ledger.text(data)
        self.assertRegex(said, r"(?m)^T1 .* 1\+ ")
        self.assertIn(row["incomplete"], said)
        self.assertIn("include waiting", said)
        self.assertIn("include waiting", " ".join(data["notes"]))

    def test_a_shared_session_of_two_tasks_marks_neither(self):
        path = self.log("s.jsonl", claude_line(T0 + 1, "a"), claude_line(T0 + 14, "b"))
        self.run_folder(tasks=[{"num": 1, "title": "One"}, {"num": 2, "title": "Two"}], panes=[
            {"name": "w1", "task": 1, "started": T0, "seen": T0 + 10, "transcript": path},
            {"name": "w2", "task": 2, "started": T0 + 20, "seen": T0 + 30, "transcript": path}])
        self.assertEqual([row.get("incomplete") for row in ledger.collect()["rows"]], [None, None])

    def test_settings_when_no_log_says(self):
        pane = {"task": 1, "started": T0, "seen": T0 + 10, "model": "sonnet", "effort": "medium"}
        self.run_folder(
            tasks=[{"num": 1, "title": "Corrected", "ran_model": "sonnet", "ran_effort": "high"},
                   {"num": 2, "title": "Placement failed"}],
            panes=[{**pane, "name": "w1"}, {**pane, "name": "w2", "task": 2},
                   {**pane, "name": "w3", "task": 2, "started": T0 + 20, "seen": T0 + 20, "pane_id": "",
                    "status": "dead", "model": "opus", "effort": "max"}])
        one, two = ledger.collect()["rows"]
        self.assertEqual((one["model"], one["model_source"]), ("sonnet", "task record: started with"))
        self.assertEqual((one["effort"], one["effort_source"]), ("high", "task record: seen in its pane"))
        self.assertEqual((two["model"], two["effort"], two["model_source"]), ("sonnet", "medium", "pane record: started with"))

    def test_several_efforts_are_shown(self):
        lines = [json.dumps({**json.loads(claude_line(T0 + at, ident)), "effort": effort})
                 for at, ident, effort in ((1, "a", "medium"), (2, "b", "high"))]
        self.run_folder(tasks=[{"num": 1, "title": "Both"}],
                        panes=[self.pane("w1", 1, T0, T0 + 10, *lines)])
        data = ledger.collect()
        self.assertEqual(sorted(data["rows"][0]["all_efforts"]), ["high", "medium"])
        self.assertRegex(ledger.text(data), r"(high|medium)\+1 ")

    def test_a_test_command_that_never_completed_was_not_run(self):
        self.run_folder("live", status="active", tasks=[{"num": 1, "title": "Now"}], kv={"test.1": {"command": SECRET}})
        self.run_folder(tasks=[{"num": 1, "title": "Set"}, {"num": 2, "title": "Started"}, {"num": 3, "title": "None"}],
                        kv={"test.1": {"command": SECRET}, "test.2": {"command": SECRET}},
                        events=[(T0, "tests", "T2: started"), (T0 + 1, "tests", "T2: no result (x), so they run once more")])
        data = ledger.collect()
        rows = self.rows(data)
        for key in (("live", "T1"), ("one", "T1"), ("one", "T2")):
            self.assertIsNone(rows[key]["tests"], key)
            self.assertIn("not run", rows[key]["unknown"]["tests"])
        self.assertNotIn("not run:", rows["one", "T3"]["unknown"]["tests"])
        self.assertEqual((data["unfilled"]["tests"]["rows"], data["unfilled"]["tests"]["outside_active_runs"]), (4, 3))
        self.assertIn("1 of 4 rows belong to runs still active", " ".join(data["notes"]))
        said = ledger.text(data)
        self.assertIn("1 of 4 rows belong to runs still active", said)
        self.assertEqual(len(re.findall(r"(?m)^T\d .* not run ", said)), 3)


if __name__ == "__main__":
    unittest.main()
