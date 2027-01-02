"""Where two rules meet: claims and memory, the user's word to a lead and the reserve, limits and sleep.

Made-up names and figures only. No test waits for a real clock: `later` moves it.
"""

import os
import time
import unittest
from unittest.mock import patch

import test_engine  # noqa: I001  (puts the scripts on the path)
from test_engine import orch, panes

import capacity
import handover
import room
import test_limits_hold
import test_narrow
import test_sleep

EngineTest = test_engine.LimitTests.__base__
HOUR, MB = 3600, capacity.MB


class TogetherTests(EngineTest):
    later, use, spend = test_sleep.SleepTest.later, test_sleep.SleepTest.use, test_sleep.SleepTest.spend
    asleep, fall_asleep, wakes = test_sleep.SleepTest.asleep, test_sleep.SleepTest.fall_asleep, test_sleep.SleepTest.wakes
    lead, kept, reading = test_limits_hold.HoldTest.lead, test_limits_hold.HoldTest.kept, test_limits_hold.HoldTest.reading
    contact, log = test_limits_hold.HoldTest.contact, test_sleep.SleepTest.log

    def setUp(self):
        self.ahead = 0.0
        real = time.time
        clock = patch("time.time", lambda: real() + self.ahead)
        clock.start()
        self.addCleanup(clock.stop)
        super().setUp()

    def prompt(self, typed):
        """A whole turn in the lead's own pane, begun by this line."""
        name = self.run_.get("orch")
        with self.run_.tx():
            orch.on_prompt(self.run_, self.run_.pane(name), {"prompt": typed})
            orch.on_stop(self.run_, self.run_.pane(name), {"last_assistant_message": "Done."})
        self.watch.tick()

    def open_lead(self):
        return (self.orch_pane() or {}).get("status") == "idle"

    def test_a_suite_under_a_claim_needs_memory_set_aside_and_its_turn(self):
        num = self.add("idle")
        self.until(lambda: self.run_.task(num)["progress"], "it works")
        pane = self.run_.task(num)["pane"]
        script = self.temp / "work" / "pytest"
        script.write_text(f"#!/bin/sh\necho ran >> {self.temp}/ran\n")
        script.chmod(0o755)
        claim = ("claim", "full-tests", "--run", "pytest")
        with patch.dict(os.environ, PATH=f"{script.parent}:{os.environ['PATH']}"), \
                patch.object(capacity, "memory", lambda: (500 * MB, 4000 * MB)):
            said = self.cli(*claim, pane=pane)
            self.assertEqual((self.code, "Set memory aside first" in said), (1, True), said)
            self.cli("room", "100", "pytest", "--time", "5m", pane=pane)
            room.turn(self.run_.config, "elsewhere/w9", "chromium")  # Another pane's browser has just started.
            said = self.cli(*claim, pane=pane)
            self.assertEqual((self.code, "Not now" in said), (orch.NOT_YET, True), said)
            self.assertNotIn("full-tests", self.cli("claims"))
            self.assertFalse((self.temp / "ran").exists())
            self.ahead += room.TURN + 1
            said = self.cli(*claim, pane=pane)
            self.assertEqual((self.code, (self.temp / "ran").exists()), (0, True), said)

    def test_the_lead_stays_for_a_follow_up_after_the_users_last_word(self):
        first = self.fall_asleep(week=92, left=48 * HOUR)
        self.cli("say", "what is left?")
        self.wakes(first)
        name = self.run_.get("orch")
        self.until(lambda: "what is left?" in self.heard(name) and self.open_lead(), "it answers")
        self.later(handover.FOLLOW_UP - 60)
        self.assertEqual((self.run_.get("orch"), self.open_lead()), (name, True))  # Open, and asked nothing by the engine.
        self.cli("say", "and after that?")
        self.until(lambda: "and after that?" in self.heard(name) and self.open_lead(), "it answers again")
        self.later(handover.FOLLOW_UP - 60)
        self.assertEqual((self.run_.get("orch"), self.open_lead()), (name, True))
        self.later(61)
        self.until(self.asleep, "then it sleeps")
        self.assertIsNone(self.run_.get("called"))

    def test_a_week_at_98_goes_before_the_users_word(self):
        self.use("claude", week=92, week_left=48 * HOUR)
        self.use("codex", week=92, week_left=48 * HOUR)
        self.prompt("what do you think of plan B?")
        self.assertTrue(self.open_lead())
        self.spend(week=98, left=48 * HOUR)
        self.until(self.asleep, "it sleeps all the same")

    def test_a_called_mark_of_an_earlier_version_does_not_last(self):
        self.run_.set("called", True)
        self.watch.tick()
        self.later(handover.FOLLOW_UP + 1)
        self.assertIsNone(self.run_.get("called"))

    def test_the_user_typing_in_the_leads_own_pane_keeps_it(self):
        for line in (f"{panes.BELL} 1 new message(s)", panes.WARM_LINE, handover.marker(self.run_, self.run_.get("orch"))):
            self.prompt(line)
            self.assertIsNone(self.run_.get("spoke"), line)
        self.prompt("what do you think of plan B?")  # With room to spare, which the same chat may use up.
        for agent in ("claude", "codex"):
            self.use(agent, week=92, week_left=48 * HOUR)
        self.watch.tick()
        self.assertTrue(self.open_lead())

    def test_words_to_a_lead_with_room_left_change_nothing_yet(self):
        self.prompt("go on")
        self.assertIsNone(self.run_.get("called"))  # So one that runs low is still told to hand over.

    def test_the_user_typing_in_a_codex_leads_pane_calls_the_run(self):
        for agent in ("claude", "codex"):
            self.use(agent, week=92, week_left=48 * HOUR)
        pane = {**self.orch_pane(), "agent": "codex", "status": "idle", "seen": 0}
        self.watch.now = time.time()
        with patch.object(panes, "working", return_value=True):
            self.run_.set(f"codex.enter.{pane['name']}", {"session": pane["session"], "at": time.time()})
            self.watch.watch_codex_turn(pane)  # The engine's own line.
            self.assertIsNone(self.run_.get("called"))
            self.watch.watch_codex_turn(pane)
        self.assertTrue(self.run_.get("called"))

    def test_only_a_raised_or_lifted_limit_wakes_a_sleeping_run(self):
        self.cli("limit", "haiku=2M")
        first = self.fall_asleep(week=92, left=48 * HOUR)
        for said in (("limit", "haiku=1M"), ("limit", "sonnet=5M"), ("pace", "--use-up", "claude", "--off")):
            self.cli(*said)
            self.later(3)
            self.assertEqual((self.code, self.run_.panes(), bool(self.asleep())), (0, [], True), said)
        self.cli("limit", "haiku=off")
        self.wakes(first)

    def test_a_stop_line_nobody_typed_shuts_nobody_after_a_standing_yes(self):
        self.cli("limit", "opus=20M")
        self.cli("limit", "--standing", "opus=50M", "--said", "raise as needed")
        self.reading(opus=5e6)
        for figure, used in (("30M", 46e6), ("40M", 51e6)):  # Stop lines 45M, then 50M, the top of the yes.
            self.lead(f"opus={figure}")
            self.reading(opus=used)
            self.assertIsNone(handover.past_stop(self.run_, handover.chosen(self.run_)), figure)
        self.cli("limit", "opus=40M")  # The same figure again types no stop line either.
        self.assertIsNone(handover.past_stop(self.run_, handover.chosen(self.run_)), self.kept("opus"))

    def test_a_typed_stop_line_still_shuts_after_a_raise_under_a_standing_yes(self):
        self.cli("limit", "opus=20M/25M")
        self.cli("limit", "--standing", "opus=50M", "--said", "raise as needed")
        self.reading(opus=5e6)
        self.lead("opus=30M/40M")
        self.reading(opus=41e6)
        self.assertEqual(handover.past_stop(self.run_, handover.chosen(self.run_)), "opus", self.kept("opus"))

    def test_words_said_to_a_sleeping_run_are_read_when_they_were_told_to_be(self):
        first = self.run_.get("orch")
        for agent in ("claude", "codex"):
            self.use(agent, five=99, five_left=2 * HOUR, week=92, week_left=48 * HOUR)
        self.until(self.asleep, "it sleeps")
        self.cli("say", "what is left?")
        self.later(handover.FOLLOW_UP + 60)
        self.assertTrue(self.run_.get("called"))  # Nobody has heard them yet.
        self.later(2 * HOUR, ticks=5)
        self.wakes(first)

    def test_stop_clears_a_call_that_no_lead_has_heard(self):
        for agent in ("claude", "codex"):
            self.use(agent, week=99, week_left=48 * HOUR)
        self.until(self.asleep, "it sleeps")
        self.cli("say", "what is left?")
        self.later(handover.FOLLOW_UP + 60)  # A week at 98% opens no lead, called or not.
        self.assertEqual((self.run_.panes(), bool(self.run_.get("called"))), ([], True))
        self.cli("stop")
        self.assertIsNone(self.run_.get("called"))

    def test_the_follow_up_counts_from_the_end_of_a_long_answer(self):
        for agent in ("claude", "codex"):
            self.use(agent, week=92, week_left=48 * HOUR)
        name = self.run_.get("orch")
        with self.run_.tx():
            orch.on_prompt(self.run_, self.run_.pane(name), {"prompt": "work out plan B"})
        self.later(handover.FOLLOW_UP + 60)
        with self.run_.tx():
            orch.on_stop(self.run_, self.run_.pane(name), {"last_assistant_message": "Here it is."})
        self.later(handover.FOLLOW_UP - 60)
        self.assertEqual((self.run_.get("orch"), self.open_lead()), (name, True))
        self.later(61)
        self.until(self.asleep, "then it sleeps")

    def test_lowering_a_limit_keeps_the_typed_stop_line(self):
        typed = {"limit": 19e6, "stop": 30e6, "by": "user", "given": True}
        self.cli("limit", "opus=20M/30M")
        self.reading(opus=31e6)
        said = self.contact("limit", "opus=19M")
        self.assertEqual((self.code, self.kept("opus")), (0, typed), said)
        self.assertEqual(handover.past_stop(self.run_, handover.chosen(self.run_)), "opus")
        self.cli("limit", "opus=18M")
        self.assertEqual(self.kept("opus"), {**typed, "limit": 18e6})
        key = self.cli("ask", "Spend less?", "--kind", "spending", "--option", "opus=17M: for it saves, against less gets done",
                       "--option", "keep: for all gets done, against the cost", "--pick", "keep", "--why", "cost",
                       "--undo", "set it back", "--only-you", "it spends money", pane=self.run_.get("orch")).split()[0]
        self.cli("decide", key, "opus=17M")
        self.assertEqual(self.kept("opus"), {**typed, "limit": 17e6})

    def test_a_raise_that_drops_the_typed_stop_line_says_so(self):
        dropped = "no longer shuts a lead"
        self.cli("limit", "opus=20M/30M")
        said = self.cli("limit", "opus=25M")
        self.assertEqual(self.kept("opus"), {"limit": 25e6, "stop": 37.5e6, "by": "user"})
        self.assertIn(dropped, said)
        self.assertIn(dropped, self.log())
        self.assertNotIn(dropped, self.cli("limit", "opus=26M"))

    def test_after_a_kill_no_worker_waits_for_a_lead_that_nobody_may_be(self):
        num = self.add("idle")
        self.until(lambda: self.run_.task(num)["progress"], "it works")
        self.spend()
        self.until(lambda: self.orch_pane() is None, "the lead is closed")
        self.assertIsNone(self.asleep())  # The worker finishes first.
        self.watch.now = time.time()
        self.run_.set("lead_wanted", self.watch.now - 1)
        self.assertFalse(self.watch.lead_missing())


class NumberedChoiceTests(unittest.TestCase):
    def test_a_numbered_choice_between_two_rules_is_no_prompt(self):
        for width in (20, 40, 120):
            for typed in (("1. Yes", "2. No"), ("2. Opus",)):
                with self.subTest(width=width, typed=typed):
                    screen = test_narrow.box(width, test_narrow.NAMES[0], *typed)
                    self.assertIsNone(panes.composer(screen), screen)


if __name__ == "__main__":
    unittest.main()
