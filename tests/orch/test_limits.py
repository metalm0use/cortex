"""Spending limits per pool: units and totals, who may change them, warnings, the stop line, and past costs. Made-up logs only."""

import json
import os
import re
import time
import unittest
from unittest.mock import patch

import test_engine  # noqa: I001  (puts the scripts on the path)
import limits
import policy
import refusal
import spend
from test_spend import claude_line, codex_count, codex_turn

EngineTest = test_engine.LimitTests.__base__


class LimitsTest(EngineTest):
    def spent(self, weighted, model="claude-sonnet-5-6", role="worker", name="x1", task=None):
        """A closed pane whose log holds calls worth `weighted` tokens (input weighs 1)."""
        path = self.temp / f"{name}.jsonl"
        now = time.time()
        with path.open("a") as handle:
            handle.write(claude_line(now - 50, f"{name}-{path.stat().st_size if path.exists() else 0}", model,
                                     usage=(weighted, 0, 0, 0)) + "\n")
        self.run_.db.execute("INSERT OR REPLACE INTO panes (name,pane_id,role,agent,task,status,transcript,started,seen) "
                             "VALUES (?,'%98',?,'claude',?,'dead',?,?,?)", (name, role, task, str(path), now - 100, now))
        return path

    def count(self):
        self.run_.set("limits_use", {**(self.run_.get("limits_use") or {}), "checked": 0})
        self.watch.now = time.time()
        self.watch.count_limits()

    def told(self):
        return [row["body"] for row in self.run_.rows("SELECT body FROM messages WHERE dest='orch' ORDER BY id")
                if row["body"].startswith("Spending:")]

    def lead(self, *args):
        return self.cli("limit", *args, pane=self.run_.get("orch"))

    def pane(self, name, task=None, pane_id="%96", tokens=0, transcript=None, started=0, status="dead"):
        self.run_.db.execute("INSERT INTO panes (name,pane_id,role,agent,task,status,tokens,transcript,started,seen) VALUES "
                             "(?,?,'worker','claude',?,?,?,?,?,?)",
                             (name, pane_id, task, status, tokens, transcript, started, time.time()))

    def reading(self, key="claude/sonnet", weighted=0.0, checked=None):
        now = time.time()
        self.run_.set("limits_use", {"at": now, "checked": checked or now, "use": {key: [weighted, 0]}})

    def used(self, pool):
        return next(row for row in limits.current(self.run_) if row["pool"] == pool)

    # -- without limits ----------------------------------------------------
    def test_without_limits_nothing_is_read_or_said(self):
        self.spent(5_000_000)
        with patch.object(spend, "attributed", side_effect=AssertionError("a log was read")), \
                patch.object(limits, "costs", side_effect=AssertionError("costs were read")):
            self.watch.now = time.time()
            self.watch.count_limits()
            self.assertNotIn("limit", self.cli("capacity"))
            added = self.cli("add", "a task", "--pool", "sonnet", "--brief", self.brief())
            self.assertTrue(added.startswith("T1 queued in sonnet"), added)
            self.assertIn("No limits are set", self.cli("limit"))
            self.cli("cancel", "T1")
            self.assertIn("Finished", self.cli("finish", "done", "--remembered", "nothing"))
        self.assertIsNone(self.run_.get("limits_use"))
        self.assertEqual(self.told(), [])
        self.assertFalse((self.run_.dir.parent / "costs.json").exists())
        self.assertNotIn("limits", spend.collect(self.run_.dir))

    def add(self, action, *extra, pool="sonnet"):
        """As the engine's `add`, which reads the task from the first line: a limit is said before it."""
        brief = self.temp / "brief.md"
        brief.write_text(f"DO: {action}\nThis brief has enough words in it to pass the check for thin briefs.\n")
        said = self.cli("add", f"{action} task", "--pool", pool, "--brief", str(brief), *extra)
        return int(re.search(r"(?m)^T(\d+) queued", said)[1])

    def brief(self):
        path = self.temp / "brief.md"
        path.write_text("DO: nothing\nThis brief has enough words in it to pass the check for thin briefs.\n")
        return str(path)

    # -- units and totals --------------------------------------------------
    def test_use_goes_to_the_pool_of_the_model_that_ran(self):
        self.lead("opus=10k", "astra=40", "sonnet=1M")
        self.spent(1000, "claude-opus-4-8")  # An older model of the family.
        self.spent(2000, "claude-opus-5-6", role="orch", name="x2")
        folder = self.temp / "codex" / "sessions"
        folder.mkdir(parents=True)
        now, ident = time.time(), "s9" * 18
        (folder / f"rollout-x-{ident}.jsonl").write_text(
            "\n".join([codex_turn("gpt-6.2-astra"), codex_count(now - 50, 1_000_000, 0, 10_000)]) + "\n")
        self.run_.db.execute("INSERT INTO panes (name,pane_id,role,agent,status,session,started,seen) VALUES "
                             "('c1','%97','worker','codex','dead',?,?,?)", (ident, now - 100, now))
        self.count()
        self.assertEqual((self.used("opus")["used"], self.used("opus")["lead"]), (3000, 2000))
        self.assertEqual(self.used("astra")["used"], 210)  # 200 credits of input and 10 of output.
        self.assertEqual(self.used("sonnet")["used"], 0)
        data = spend.collect(self.run_.dir)
        self.assertEqual({row["pool"]: row["used"] for row in data["limits"]}, {"opus": 3000, "astra": 210, "sonnet": 0})
        said = spend.text(data)
        self.assertTrue(said.startswith("claude: "), said[:200])  # The plan's shares first, these as detail.
        self.assertIn("What follows is detail.\n\nLimits. Subagents' logs are not counted.", said)
        self.assertIn("opus: 3k of 10k weighted tokens (30%), 7k left, stops at 15k; the lead's 2k", said)
        self.assertIn("astra: 210 of 40 credits (525%), 0 left, stops at 60", said)
        self.assertIn("limits: opus 30% of 10k", self.cli("capacity"))

    def test_pools_with_one_model_are_counted_together_and_said_so(self):
        self.run_.config["pools"]["haiku"]["model"] = "sonnet"
        self.lead("sonnet=10k")
        self.spent(1000)
        self.count()
        self.assertIn("counted together with haiku", limits.line(self.used("sonnet")))

    def test_what_cannot_be_read_keeps_the_last_total_and_its_age(self):
        self.lead("sonnet=10k")
        path = self.spent(4000)
        self.count()
        before = self.run_.get("limits_use")["at"]
        path.unlink()
        self.count()
        self.assertEqual(self.used("sonnet")["used"], 4000)
        self.assertEqual(self.run_.get("limits_use")["at"], before)
        self.run_.set("limits_use", {**self.run_.get("limits_use"), "at": time.time() - 600})
        self.assertIn("at least this much", limits.line(self.used("sonnet")))
        self.assertIn("read 10m ago", limits.line(self.used("sonnet")))

    def test_each_log_keeps_its_own_part_when_another_drops_out(self):
        self.lead("sonnet=10k")
        gone = self.spent(100)
        self.spent(20, name="x2")
        self.count()
        gone.unlink()
        self.spent(40, name="x2")
        self.count()
        self.assertEqual(self.used("sonnet")["used"], 160)
        for name in ("x3", "x4"):  # Messages without an id belong to their own file.
            path = self.temp / f"{name}.jsonl"
            path.write_text(claude_line(time.time() - 50, None, usage=(7, 0, 0, 0)) + "\n")
            self.pane(name, transcript=str(path), started=time.time() - 100)
        self.count()
        self.assertEqual(self.used("sonnet")["used"], 174)

    def test_a_reading_with_something_missing_is_not_taken_as_whole(self):
        self.lead("sonnet=10k")
        self.pane("young", transcript=str(self.temp / "not-yet.jsonl"), status="busy")
        self.count()
        self.assertFalse(self.used("sonnet")["floor"])  # No turn yet, so no log is missing.
        self.run_.set("limits_use", None)
        self.pane("lost", tokens=10)
        path = self.spent(4000)
        self.count()
        self.assertIsNone(self.used("sonnet")["read_at"])
        self.assertIn("use not known yet, at least 4k", limits.line(self.used("sonnet")))
        self.assertIn("at least 40% of", limits.short(self.run_))
        self.run_.db.execute("DELETE FROM panes WHERE name='lost'")
        self.count()
        whole = self.used("sonnet")["read_at"]
        with path.open("a") as handle:
            handle.write("not json\n")
        for _ in range(2):  # The second time the log comes from the cache.
            self.count()
            self.assertEqual((self.used("sonnet")["floor"], self.used("sonnet")["read_at"]), (True, whole))
        path.write_text(claude_line(time.time() - 50, "n", "mystery-1", usage=(1, 0, 0, 0)) + "\n")
        self.count()
        self.assertEqual((self.used("sonnet")["floor"], self.used("sonnet")["read_at"]), (True, whole))

    def test_only_the_supervisor_saves_a_reading_and_it_warns_at_every_tick(self):
        self.lead("sonnet=10k")
        self.spent(1000)
        self.assertIn("1k of 10k", self.lead())
        self.assertIsNone(self.run_.get("limits_use"))
        self.count()
        self.spent(1000, name="x2")
        self.lead("sonnet=2k")
        self.watch.now = time.time()
        self.watch.count_limits()  # A change of limits: it reads again at once.
        self.assertEqual(self.used("sonnet")["used"], 2000)
        self.run_.set("limits_told", {})
        with patch.object(self.watch, "tell", side_effect=OSError), self.assertRaises(OSError):
            self.watch.count_limits()
        self.assertEqual(self.run_.get("limits_told"), {})  # Not noted as told when the telling failed.
        before = len(self.told())
        with patch.object(limits, "refresh", side_effect=AssertionError("read again")):
            self.watch.count_limits()
        self.assertEqual(len(self.told()), before + 1)

    def test_exactly_a_line_counts(self):
        self.lead("astra=3")
        self.reading("codex/astra", 2.4e6)  # 0.8 * 3 is a little over 2.4 in binary.
        self.assertIn("80%", "".join(limits.warn(self.run_)))
        self.lead("astra=0.2")  # Its stop line is a little over 0.3.
        self.reading("codex/astra", 0.3e6)
        self.assertEqual(limits.stopped(self.run_), {"codex/astra": "astra"})

    def test_the_supervisor_reads_every_two_minutes_and_an_unchanged_log_once(self):
        self.lead("sonnet=10k")
        self.spent(1000)
        with patch.object(spend, "claude_calls", wraps=spend.claude_calls) as read:
            self.count()
            self.spent(1000, name="x2")
            self.watch.now = time.time()
            self.watch.count_limits()  # Too soon.
            self.assertEqual(self.used("sonnet")["used"], 1000)
            read.reset_mock()
            self.count()
            self.assertEqual([call.args[0].name for call in read.call_args_list], ["x2.jsonl"])
        self.assertEqual(self.used("sonnet")["used"], 2000)

    # -- setting -------------------------------------------------------------
    def test_limits_given_at_the_start_are_the_users(self):
        said = self.cli("start", "another goal", "--cwd", str(self.temp / "work"), "--limit", "sonnet=2.5M",
                        "--limit", "astra=40/50", "--long")
        name = said.split()[1]
        kept = json.loads(spend.read_only(self.run_.dir.parent / name).execute(
            "SELECT value FROM kv WHERE key='limits'").fetchone()[0])
        self.assertEqual(kept, {"sonnet": {"limit": 2.5e6, "stop": 3.75e6, "by": "user"},
                                "astra": {"limit": 40, "stop": 50, "by": "user", "given": True}})
        self.assertIsNone(spend.read_only(self.run_.dir.parent / name).execute(
            "SELECT value FROM kv WHERE key='limits_use'").fetchone())
        self.assertIn("No pool 'nope'", self.cli("start", "g", "--limit", "nope=1"))
        self.assertEqual(self.code, 1)

    def test_limit_run_shows_and_changes_only_the_named_run(self):
        self.lead("astra=20")
        said = self.cli("start", "another goal", "--cwd", str(self.temp / "work"), "--limit", "astra=40", "--long")
        name = said.split()[1]
        self.assertIn("of 40 credits", self.cli("limit", "--run", name))
        self.assertEqual(self.code, 0)
        self.assertIn("of 50 credits", self.cli("limit", "--run", name, "astra=50"))
        self.assertEqual(self.code, 0)
        self.assertIn("of 50 credits", self.cli("limit", "--run", name))
        self.assertEqual(self.run_.get("limits")["astra"]["limit"], 20)

    def test_limit_run_does_not_turn_another_runs_pane_into_the_user(self):
        said = self.cli("start", "another goal", "--cwd", str(self.temp / "work"), "--limit", "astra=40", "--long")
        name = said.split()[1]
        with patch.dict(os.environ, {"CORTEX_ORCH_RUN": str(self.run_.dir)}):
            said = self.cli("limit", "--run", name, "astra=80", pane="w1")
        self.assertEqual(self.code, 1)
        self.assertIn('orch ask "Change the astra limit', said)
        self.assertIn("of 40 credits", self.cli("limit", "--run", name))

    def test_bad_limits_are_refused_and_change_nothing(self):
        for bad in ("nope=4", "sonnet=0", "sonnet=-1", "sonnet=x", "sonnet=10/5", "sonnet=nan"):
            self.lead("opus=1k", bad)
            self.assertEqual(self.code, 1, bad)
        self.assertIn("named twice", self.lead("sonnet=80", "sonnet=100"))
        self.assertIsNone(self.run_.get("limits"))

    def test_only_the_user_loosens_their_limit(self):
        self.lead("astra=40", "--by", "user")
        for looser in (["astra=41"], ["astra=40/61"], ["astra=off"], ["astra=60", "--by", "user"]):
            said = self.lead(*looser)
            self.assertEqual(self.code, 1, looser)
            self.assertIn('orch ask "Change the astra limit', said)
            self.assertIn(f'--option "{looser[0]}: ', said)
            self.assertIn('--option "keep: ', said)
            self.assertIn("cortex orch limit", said)
            self.assertIn("--kind spending", said)
        self.lead("astra=30/70")
        self.assertEqual(self.code, 1)
        self.lead("astra=50/60")
        self.assertEqual(self.code, 1)
        self.lead("astra=30")  # Lower is fine, as a line of the lead's own beside theirs.
        self.assertEqual(self.run_.get("limits")["astra"],
                         {"limit": 40, "stop": 60, "by": "user", "own": {"limit": 30, "stop": 45}})
        self.cli("limit", "astra=80")  # The user's own terminal.
        self.assertEqual(self.run_.get("limits")["astra"], {"limit": 80, "stop": 120, "by": "user"})
        self.lead("opus=1k")
        self.lead("opus=5k")  # What the lead set, it may change.
        self.lead("opus=off")
        self.assertEqual(list(self.run_.get("limits")), ["astra"])

    def test_only_the_users_direct_answer_naming_the_change_allows_it(self):
        self.lead("astra=40", "--by", "user")
        lead = self.run_.get("orch")

        def question():
            said = self.cli("ask", "More for astra?", "--kind", "spending", "--option", "astra=60: for the work, against cost",
                            "--option", "keep: for nothing spent, against waiting", "--pick", "keep", "--why", "cost",
                            "--undo", "set it back", "--only-you", "it spends money", pane=lead)
            return re.match(r"Q\d+", said)[0]

        def refused(key, *specs):
            self.lead(*(specs or ("astra=60",)), "--answer", key)
            self.assertEqual((self.code, self.run_.get("limits")["astra"]["limit"]), (1, 40), (key, specs))

        recorded = question()
        time.sleep(0.01)
        self.run_.send("orch", "user", "Yes, astra=60.")
        self.cli("settle", recorded, "--by", "user", "--pick", "astra=60", "--said", "yes, astra=60", pane=lead)
        self.assertEqual(self.code, 0)
        refused(recorded)
        kept = question()
        self.cli("decide", kept)
        refused(kept)
        yes = question()
        refused(yes)  # Not answered yet.
        self.cli("decide", yes, "astra=60")  # An exact change applies by itself.
        self.assertEqual(self.run_.get("limits")["astra"]["limit"], 60)

        def refused_now(*specs):
            self.lead(*specs, "--answer", yes)
            self.assertEqual((self.code, self.run_.get("limits")["astra"]["limit"]), (1, 60), specs)

        refused_now("astra=61")
        refused_now("astra=60/100")
        refused_now("astra=60", "opus=1k")
        with patch.dict(os.environ, {"CORTEX_ORCH_RUN": str(self.run_.dir)}):  # A child that lost its pane's name.
            said = self.cli("limit", "astra=70")
        self.assertEqual(self.code, 1, said)
        self.lead("astra=60", "--answer", yes)
        self.assertEqual((self.code, self.run_.get("limits")["astra"]["limit"]), (0, 60))

    # -- warning and stopping ----------------------------------------------
    def test_each_line_is_told_once_and_only_the_highest(self):
        self.lead("sonnet=10k")
        for more, expected in ((7000, []), (1000, ["80%"]), (100, ["80%"]), (2500, ["80%", "passed"])):
            self.spent(more)
            self.count()
            said = self.told()
            self.assertEqual(len(said), len(expected), said)
            for body, words in zip(said, expected):
                self.assertIn(words, body)
        self.spent(10_000)
        self.count()
        self.count()
        self.assertIn("stop line", self.told()[-1])
        self.assertEqual(len(self.told()), 3)
        self.lead("sonnet=12k/13k")  # Changed, so the line now reached is told again, and only that.
        self.count()
        self.assertEqual(len(self.told()), 4)
        self.assertIn("stop line", self.told()[-1])

    def test_at_the_stop_line_nothing_new_starts_and_the_lead_owes_the_move(self):
        self.lead("sonnet=1k")
        self.spent(2000)
        self.count()
        num = self.add("report")
        began = self.add("report")
        self.run_.db.execute("INSERT INTO panes (name,pane_id,role,agent,task,status,started,seen) VALUES "
                             "('old','%96','worker','claude',?,'dead',0,0)", (began,))
        for _ in range(6):
            self.watch.tick()
        self.assertEqual(self.status(num), "queued")
        self.assertEqual(self.run_.task(num)["pool"], "sonnet")
        self.assertNotEqual(self.status(began), "queued")  # It had started before.
        owner, move, due = self.run_.owner(self.run_.task(num))
        self.assertEqual(owner, "orch")
        self.assertIn(f"orch move T{num} --pool", move)
        self.assertIsNotNone(due)
        self.assertIn("orch move", self.cli("board") + self.cli("status"))

    def test_a_stop_line_reached_after_the_choice_still_holds_the_task(self):
        self.lead("sonnet=1k", "sol=1")
        num = self.add("report", "--or", "sol")
        chosen = self.run_.task(num)

        def reach(*_args):
            self.reading("codex/sol", 2e6)
            return "sol"

        with patch.object(policy, "stand_in", side_effect=reach), patch.object(self.watch, "start") as start:
            self.watch.now = time.time()
            self.watch.dispatch()
        self.assertEqual((self.run_.task(num)["pool"], start.called), ("sonnet", False))  # Not routed there.
        self.reading(weighted=2000)
        with patch.object(self.watch, "take_up") as take:
            self.watch.start(chosen, self.run_.config["pools"]["sonnet"])
        self.assertEqual((take.called, self.status(num)), (False, "queued"))

    def test_only_a_pane_that_opened_where_the_task_is_now_counts_as_started(self):
        self.lead("sonnet=1k")
        self.reading(weighted=2000)
        num = self.add("report")
        self.pane("failed", task=num, pane_id="", started=time.time())  # tmux could not place it.
        self.assertEqual(limits.waits(self.run_, self.run_.task(num)), "sonnet")
        self.cli("edit", f"T{num}", "--brief", self.brief())
        self.assertEqual(self.code, 0)
        self.pane("opened", task=num, started=time.time() - 100)
        self.assertIsNone(limits.waits(self.run_, self.run_.task(num)))
        self.run_.set(f"declined.{num}", {"pool": "sol"})
        refusal.move_on(self.run_, num, "sonnet")
        self.assertEqual(limits.waits(self.run_, self.run_.task(num)), "sonnet")

    def test_a_run_with_only_waiting_tasks_does_not_sit_silent(self):
        self.lead("sonnet=1k")
        self.spent(2000)
        self.count()
        num = self.add("report")
        self.until(lambda: "waits at a spending stop line" in self.heard(self.run_.get("orch")), "the lead is told")
        self.assertEqual(self.status(num), "queued")

    def test_a_stopped_pool_is_never_a_stand_in(self):
        self.lead("sol=1")
        self.run_.set("limits_use", {"at": time.time(), "checked": time.time(), "use": {"codex/sol": [2e6, 0]}, "logs": []})
        self.run_.set("usage.claude", {"five_hour": {"used_percentage": 100, "resets_at": time.time() + 3600}})
        num = self.add("report", "--or", "sol")
        for _ in range(3):
            self.watch.now = time.time()
            self.watch.dispatch()
        self.assertEqual((self.run_.task(num)["pool"], self.status(num)), ("sonnet", "queued"))

    # -- before a task is queued ---------------------------------------------
    def test_add_and_move_say_what_is_left_and_what_such_work_cost(self):
        self.lead("sonnet=10k", "sol=40")
        self.spent(2000)
        self.count()
        said = self.cli("add", "a task", "--pool", "sonnet", "--work", "fix", "--brief", self.brief())
        self.assertIn("sonnet: 2k of 10k weighted tokens (20%), 8k left", said)
        self.assertIn("Nothing is known of what fix tasks on sonnet cost before.", said)
        self.assertLess(said.index("sonnet:"), said.index("T1 queued"))
        (self.run_.dir.parent / "costs.json").write_text(json.dumps(
            [{"run": "r", "task": f"T{n}", "kind": "fix", "model": "gpt-6.2-sol", "weighted": n * 1e6} for n in (5, 1, 2)]))
        moved = self.cli("move", "T1", "--pool", "sol")
        self.assertIn("fix tasks on sol before: 3, the middle one 2, lowest 1, highest 5 credits.", moved)
        self.assertIn("No past costs", self.cli("limit"))  # For sonnet.
        self.assertIn("highest 5 credits", self.cli("limit"))
        self.spent(20_000, name="x2")
        self.count()
        self.assertIn("the task will wait", self.cli("add", "b", "--pool", "sonnet", "--brief", self.brief()))

    def test_past_costs_are_kept_by_finish_and_ledger_and_a_broken_file_is_nothing(self):
        folder = self.run_.dir.parent
        self.lead("sonnet=1M")
        num = self.run_.add_task("t", "a brief", "sonnet", str(self.temp / "work"), work_kind="fix")
        self.spent(3000, task=num)
        self.run_.set_task(num, status="accepted")
        (folder / "costs.json").write_text("{broken")
        self.assertEqual(limits.costs(folder), [])
        self.assertIn("Finished", self.cli("finish", "done", "--remembered", "nothing"))
        want = [{"run": self.run_.name, "task": f"T{num}", "kind": "fix", "model": "claude-sonnet-5-6", "weighted": 3000}]
        self.assertEqual(limits.costs(folder), want)
        (folder / "costs.json").unlink()
        self.cli("ledger")
        self.assertEqual(limits.costs(folder), want)


if __name__ == "__main__":
    unittest.main()
