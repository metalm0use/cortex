"""A limit the user set stays as they set it, and their stop line binds the lead too. Made-up names and logs only."""

import io
import json
import os
import re
import sys
import time
import unittest
from unittest.mock import patch

import test_engine  # noqa: I001  (puts the scripts on the path)
from test_engine import orch

import handover
import limits
from test_spend import claude_line

EngineTest = test_engine.LimitTests.__base__


class HoldTest(EngineTest):
    def lead(self, *args):
        return self.cli("limit", *args, pane=self.run_.get("orch"))

    def user(self, *args):
        return self.cli("limit", *args)

    def contact(self, *args):
        with patch.dict(os.environ, {"CLAUDECODE": "1"}):
            return self.cli(*args)

    def kept(self, pool):
        return self.run_.get("limits")[pool]

    def log(self):
        return (self.run_.dir / "log.md").read_text()

    def told(self):
        return [row["body"] for row in self.run_.rows("SELECT body FROM messages WHERE dest='orch' ORDER BY id")]

    def question(self, *options, pick="keep"):
        options = [f"{name}: for the work left, against what it spends" for name in (*options, "keep")]
        flags = [word for option in options for word in ("--option", option)]
        return self.cli("ask", "More to spend?", "--kind", "spending", *flags, "--pick", pick, "--why", "cost",
                        "--undo", "set it back", "--only-you", "it spends money", pane=self.run_.get("orch"))

    def asked(self, *options):
        said = self.question(*options)
        self.assertEqual(self.code, 0, said)
        return re.match(r"Q\d+", said)[0]

    def reading(self, **used):
        """What the run has used of each model, as the supervisor would have read it: pool=amount."""
        now = time.time()
        use = {limits.key(self.run_.config["pools"][pool]): [amount * (1e6 if pool in ("astra", "sol") else 1), 0]
               for pool, amount in used.items()}
        self.run_.set("limits_use", {"at": now, "checked": now + 3600, "use": use, "parts": {}})
        self.run_.set("limits_changed", 0)

    def spec(self):
        found = handover.spec_for_lead(self.run_, time.time())
        return found and f"{found['agent']}/{found['model']}"

    def leads(self):
        pane = self.orch_pane()
        return pane and f"{pane['agent']}/{pane['model']}"

    def settle_down(self, what, ready):
        self.until(lambda: ready(self.orch_pane()), what)

    # -- the order of events that started this -----------------------------
    def test_a_raise_by_the_user_outlives_the_leads_older_answer(self):
        self.user("sonnet=5M")
        old = self.asked("sonnet=7M/7M")
        self.cli("decide", old, "sonnet=7M/7M")
        self.user("sonnet=20M")
        for late in (("--answer", old), ("--by", "user")):
            said = self.lead("sonnet=7M/7M", *late)
            self.assertEqual((self.code, self.kept("sonnet")["limit"]), (1, 20e6), (late, said))
            self.assertIn("20M", said)
        self.assertIn("older than", self.lead("sonnet=7M/7M", "--answer", old))
        said = self.lead("sonnet=7M/7M")  # Lower is a line of its own, beside the user's.
        self.assertEqual((self.code, self.kept("sonnet")["limit"], self.kept("sonnet")["stop"]), (0, 20e6, 30e6))
        self.assertIn("the user's limit stays 20M", said)
        self.assertEqual(self.kept("sonnet")["own"], {"limit": 7e6, "stop": 7e6})
        self.lead("sonnet=off")  # Its own only.
        self.assertEqual((self.code, self.kept("sonnet")), (0, {"limit": 20e6, "stop": 30e6, "by": "user"}))
        self.lead("sonnet=off")
        self.assertEqual(self.code, 1)

    def test_a_change_by_the_user_takes_the_leads_line_away(self):
        self.user("sonnet=20M")
        self.lead("sonnet=7M")
        self.user("sonnet=25M")
        self.assertNotIn("own", self.kept("sonnet"))

    def test_a_new_limit_keeps_the_stop_line_the_user_gave_unless_the_limit_is_raised(self):
        self.user("astra=40/45")
        self.user("astra=40")
        self.assertEqual(self.kept("astra"), {"limit": 40, "stop": 45, "by": "user", "given": True})
        self.user("astra=30")
        self.assertEqual(self.kept("astra"), {"limit": 30, "stop": 45, "by": "user", "given": True})
        self.user("astra=80")
        self.assertEqual(self.kept("astra"), {"limit": 80, "stop": 120, "by": "user"})

    def test_the_goals_figure_is_taken_once(self):
        self.lead("astra=40", "--by", "user")
        self.assertEqual((self.code, self.kept("astra")["by"]), (0, "user"))
        self.user("astra=off")
        said = self.lead("astra=40", "--by", "user")
        self.assertEqual(self.code, 1, said)
        self.assertNotIn("astra", self.run_.get("limits"))

    def test_a_direct_answer_that_is_the_change_applies_by_itself_and_once(self):
        self.user("astra=40", "sonnet=1M")
        key = self.asked("astra=60 sonnet=2M")
        self.cli("decide", key, "astra=60 sonnet=2M")
        self.assertEqual((self.kept("astra")["limit"], self.kept("sonnet")["limit"]), (60, 2e6))
        said = self.lead("astra=60", "sonnet=2M", "--answer", key)  # As the guide of an older run says.
        self.assertEqual(self.code, 0, said)
        self.user("astra=50")
        self.lead("astra=60", "sonnet=2M", "--answer", key)
        self.assertEqual((self.code, self.kept("astra")["limit"]), (1, 50))

    # -- who spoke ---------------------------------------------------------
    def test_a_contact_quotes_the_user_to_loosen_and_the_log_says_so(self):
        self.user("astra=40")
        said = self.contact("limit", "astra=60")
        self.assertEqual((self.code, self.kept("astra")["limit"]), (1, 40), said)
        self.assertIn("--said", said)
        self.contact("limit", "astra=30")  # Tighter needs no words.
        self.assertEqual((self.code, self.kept("astra")["limit"]), (0, 30))
        self.contact("limit", "astra=60", "--said", "give astra sixty")
        self.assertEqual((self.code, self.kept("astra")["limit"]), (0, 60))
        self.assertIn('by the user\'s contact, who quotes: "give astra sixty"', self.log())
        self.user("astra=70")
        self.assertIn("astra 70/105 by the user\n", self.log())

    def test_a_contacts_answer_is_logged_as_the_contacts(self):
        self.user("astra=40")
        key = self.asked("astra=60")
        said = self.contact("decide", key, "astra=60")
        self.assertEqual((self.code, self.kept("astra")["limit"]), (1, 40), said)
        self.assertIn("--said", said)
        self.assertIn(key, self.run_.get("needs"))
        self.assertNotIn(f"decided: {key}", self.log())
        self.contact("decide", key, "astra=60", "--said", "astra=60 is fine")
        self.assertEqual((self.code, self.kept("astra")["limit"]), (0, 60))
        self.assertIn(f"{key} by the user's contact", self.log())
        page = (self.run_.dir / "decisions.md").read_text()
        self.assertIn('Answered by the user\'s contact, who quotes: "astra=60 is fine"', page)

    def test_a_standing_yes_is_recorded_once_and_used(self):
        self.user("sonnet=20M", "opus=1M")
        said = self.lead("--standing", "sonnet=50M")
        self.assertEqual(self.code, 1, said)
        said = self.contact("limit", "--standing", "sonnet=50M")
        self.assertEqual(self.code, 1, said)
        self.contact("limit", "--standing", "sonnet=50M", "--said", "raise Anthropic limits as needed")
        self.assertEqual(self.code, 0)
        said = self.question("sonnet=30M")
        self.assertEqual(self.code, 1, said)
        self.assertIn("standing yes", said)
        self.lead("sonnet=30M")
        self.assertEqual((self.code, self.kept("sonnet")["limit"], self.kept("sonnet")["stop"]), (0, 30e6, 45e6))
        self.assertIn("by the lead, under the user's standing yes of", self.log())
        self.assertIn("standing yes", "".join(self.run_.get("alerts", []) + [self.log()]))
        self.lead("sonnet=40M")  # A raise made under it does not end it; its highest stop line caps the usual one.
        self.assertEqual((self.code, self.kept("sonnet")["stop"]), (0, 50e6))
        self.lead("sonnet=60M")
        self.assertEqual(self.code, 1)
        self.lead("opus=2M")  # Not covered.
        self.assertEqual(self.code, 1)
        self.user("sonnet=20M")  # The user's later change ends it.
        self.lead("sonnet=30M")
        self.assertEqual((self.code, self.kept("sonnet")["limit"]), (1, 20e6))

    def test_a_standing_yes_ends_on_its_date_or_when_taken_back(self):
        self.user("sonnet=20M")
        self.user("--standing", "sonnet=any", "--until", "2000-01-01")
        self.assertEqual(self.code, 1)
        self.user("--standing", "sonnet=any")
        self.lead("sonnet=30M")
        self.assertEqual(self.code, 0)
        self.user("--standing", "sonnet=off")
        self.lead("sonnet=40M")
        self.assertEqual(self.code, 1)

    # -- one question ------------------------------------------------------
    def test_one_question_names_every_limit_that_runs_out(self):
        self.user("sonnet=1M", "opus=1M", "astra=40")
        brief = self.temp / "brief.md"
        brief.write_text("DO: nothing\nThis brief has enough words in it to pass the check for thin briefs.\n")
        self.cli("add", "a task", "--pool", "sonnet", "--brief", str(brief))
        self.reading(sonnet=900_000, opus=850_000, astra=1)
        self.assertIn("unknown cost: judge the figure yourself", limits.question(self.run_))
        (self.run_.dir.parent / "costs.json").write_text(json.dumps(
            [{"run": "r", "task": "T1", "kind": "build", "model": "claude-sonnet-5-6", "weighted": 500_000}]))
        said = [body for body in limits.warn(self.run_) if body.startswith("Spending:")]
        self.assertEqual(len(said), 1, said)
        self.assertIn("One question", said[0])
        self.assertRegex(said[0], r'--option "sonnet=[\d.]+M opus=[\d.]+M: ')
        self.assertIn("about 1.7M to the end of the job (900k used, 1 open task(s) at about 500k each", said[0])
        said = self.question("sonnet=2M")
        self.assertEqual(self.code, 1, said)
        self.assertIn("opus", said)
        self.asked("sonnet=2M opus=2M")
        said = self.question("sonnet=3M opus=3M")
        self.assertEqual(self.code, 1, said)
        self.assertIn("already", said)

    # -- the stop line and the lead ----------------------------------------
    def test_only_a_stop_line_the_user_gave_shuts_a_lead(self):
        self.reading(opus=1e9)
        for limit in (("opus=1k",), ("opus=1k", "--by", "user")):  # The lead's own, and an implied one.
            self.lead(*limit)
            self.assertEqual(self.spec(), "claude/opus", limit)
        self.user("opus=1k/1k")
        self.assertEqual(self.spec(), "codex/gpt-6.3-astra")
        self.assertEqual(handover.may_lead(self.run_, handover.chosen(self.run_), time.time())[0], "shut")

    def test_a_lead_at_its_stop_line_hands_the_job_to_another_and_does_not_get_it_back(self):
        self.user("opus=1k/1k")
        self.reading(opus=2000)
        self.settle_down("another leads", lambda pane: pane and pane["agent"] == "codex")
        self.run_.set("usage.claude", {"five_hour": {"used_percentage": 1, "resets_at": time.time() + 3600}})
        self.assertIsNone(handover.way_out(self.run_, "codex", time.time()))  # No return to the chosen orch.
        first = self.run_.get("orch")
        with patch.object(handover, "too_many", return_value=False):  # A crash of the stand-in.
            handover.replace(self.watch, "the previous orch crashed")
        self.settle_down("a new one leads", lambda pane: pane and pane["name"] != first and pane["status"] == "idle")
        self.assertEqual(self.leads(), "codex/gpt-6.3-astra")

    def test_a_successor_whose_pool_reaches_its_stop_line_does_not_take_over(self):
        self.user("opus=1k/1k")
        self.run_.set("rotation", {"handoff": str(self.temp / "handoff.md")})
        self.watch.now = time.time()
        handover.tend(self.watch)
        successor = self.run_.get("rotation")["to"]
        self.assertEqual(self.run_.pane(successor)["agent"], "claude")
        self.reading(opus=2000)
        said = self.cli("ack", "--open", "none", "--next", "carry on with the next piece of work", pane=successor)
        self.assertEqual(self.code, 1, said)
        self.assertNotEqual(self.run_.get("orch"), successor)
        self.settle_down("another leads", lambda pane: pane and pane["agent"] == "codex")
        self.assertEqual(self.run_.pane(successor)["status"], "dead")

    def test_a_failed_successor_does_not_give_the_job_back_to_a_lead_at_its_stop_line(self):
        self.user("opus=1k/1k")
        self.reading(opus=2000)
        old = self.run_.get("orch")
        self.run_.set_pane(old, status="retiring")
        self.run_.set("orch", None)
        self.run_.set("proving", {"old": old, "at": time.time(), "fit": True})
        self.watch.now = time.time()
        handover.replace(self.watch, "the new one crashed")
        self.assertNotEqual(self.run_.get("orch"), old)
        self.assertTrue(self.run_.get("want_orch"))

    def test_with_every_pool_that_may_lead_at_its_stop_line_none_is_started_until_one_is_raised(self):
        self.user("opus=1k/1k", "astra=1/1")
        self.reading(opus=2000, astra=2)
        first = self.run_.get("orch")
        self.settle_down("the lead is closed", lambda pane: pane is None)
        for _ in range(5):
            self.watch.tick()
        self.assertIsNone(self.run_.get("orch"))
        self.assertIsNone(self.spec())
        self.assertIn("cortex orch limit", self.run_.get("needs")["asleep"])
        num = self.add("report")  # What is planned goes on.
        self.until(lambda: self.status(num) == "review", "a worker does its task")
        self.assertIsNone(self.run_.get("orch"))
        self.user("opus=2M/3M")
        self.settle_down("a lead starts", lambda pane: pane and pane["name"] != first)
        self.assertNotIn("asleep", self.run_.get("needs"))

    def test_a_busy_lead_at_its_stop_line_is_not_rung_and_is_closed_after_five_minutes(self):
        self.user("opus=1k/1k")
        self.reading(opus=2000)
        old = self.run_.get("orch")
        self.run_.set_pane(old, status="busy", seen=time.time())
        self.watch.now = time.time()
        handover.tend(self.watch)
        self.assertEqual(self.run_.get("orch"), old)
        self.assertEqual(orch.next_words(self.run_, self.run_.pane(old), False), "")
        self.watch.now = time.time() + 301
        handover.tend(self.watch)
        self.assertNotEqual(self.run_.get("orch"), old)

    def test_a_lead_near_its_stop_line_with_nobody_to_take_over_is_told_once_to_write_its_handoff(self):
        self.user("opus=1k/1k", "astra=1/1")
        self.reading(opus=950, astra=2)
        pane = self.orch_pane()
        self.assertIn("handoff", orch.rotation_words(self.run_, pane))
        self.assertEqual(orch.rotation_words(self.run_, pane), "")

    # -- what the plan says ------------------------------------------------
    def status_line(self, five, week, resets):
        data = {"rate_limits": {"five_hour": {"used_percentage": five, "resets_at": resets},
                                "seven_day": {"used_percentage": week, "resets_at": time.time() + 86400}}}
        with patch.object(sys, "stdin", io.StringIO(json.dumps(data))):
            self.cli("_status", pane=self.run_.get("orch"))

    def test_spending_is_said_as_shares_of_the_plan_since_the_run_began(self):
        self.user("sonnet=1M", "astra=40")
        self.run_.set("plan_use", None)  # The stand-in agent posted a reading of its own.
        self.assertIn("claude: plan usage not known yet", self.lead())
        resets = time.time() + 3600
        self.status_line(20, 30, resets)
        self.status_line(32, 33, resets)
        self.status_line(25, 31, resets)  # A pane that has not heard the newer figure.
        said = self.lead()
        self.assertIn("claude: since the run began, 12% of the plan's 5-hour allowance and 3% of its weekly one", said)
        self.assertIn("codex: plan usage not known yet", said)
        self.assertIn("weighted tokens", said)  # As detail.
        self.status_line(5, 34, resets + 18000)  # The window reset since.
        said = self.lead()
        self.assertIn("17% of the plan's 5-hour allowance", said)
        self.assertIn("reset since", said)
        for command in (("capacity",), ("spend", self.run_.name)):
            self.assertIn("17% of the plan's 5-hour allowance", self.cli(*command), command)
        self.assertNotIn("other sessions", said)

    def test_it_says_when_other_sessions_used_the_plan_too(self):
        self.user("sonnet=1M")
        self.status_line(20, 30, time.time() + 3600)
        folder = self.temp / "claude" / "projects" / "made-up"
        folder.mkdir(parents=True)
        (folder / "mine.jsonl").write_text(claude_line(time.time(), "m1", "claude-opus-5-6", usage=(1, 0, 0, 0)) + "\n")
        self.run_.set_pane(self.run_.get("orch"), transcript=str(folder / "mine.jsonl"))
        self.assertNotIn("other sessions", self.lead())
        (folder / "theirs.jsonl").write_text("{}\n")
        self.assertIn("other sessions on this machine used it too", self.lead())


if __name__ == "__main__":
    unittest.main()
