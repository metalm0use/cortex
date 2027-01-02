"""Near a reset the run uses what is left, and when nobody may lead it sleeps and comes back by itself.

No test waits for a real clock: `later` moves it. Made-up names and figures only.
"""

import json
import os
import time
import unittest
from unittest.mock import patch

import test_engine  # noqa: I001  (puts the scripts on the path)
from test_engine import orch

import handover
import limits
import panes
import policy
import supervisor
import t3

EngineTest = test_engine.LimitTests.__base__
HOUR = 3600
NOW = 1_000_000.0


def reading(five=10, week=10, five_left=3 * HOUR, week_left=90 * HOUR, now=NOW, **extra):
    return {"five_hour": {"used_percentage": five, "resets_at": now + five_left},
            "seven_day": {"used_percentage": week, "resets_at": now + week_left}, **extra}


class PaceTests(unittest.TestCase):
    def places(self, agent="claude", cap=6, **kwargs):
        task = {"claude": (5, 1), "codex": (10, 2)}[agent]
        return policy.worker_limit(cap, reading(task=task, **kwargs), NOW)[0]

    def state(self, **kwargs):
        return policy.lead_state(reading(**kwargs), NOW)[0]

    def test_a_week_that_resets_in_six_hours_gets_more_workers_not_fewer(self):
        # The version before looked at the figure alone: 2 places at 90%, and none from 95%.
        self.assertEqual([self.places(week=used, week_left=6 * HOUR) for used in (90, 95, 99, 100)], [6, 5, 1, 0])

    def test_a_tenth_of_the_week_is_kept_free_until_the_last_twelve_hours(self):
        self.assertEqual((self.places(week=90, week_left=48 * HOUR), self.state(week=90, week_left=48 * HOUR)), (0, "shut"))
        self.assertEqual((self.places(week=92, week_left=13 * HOUR), self.places(week=92, week_left=12 * HOUR)), (0, 6))
        self.assertEqual((self.state(week=92, week_left=12 * HOUR), self.state(week=97, week_left=6 * HOUR),
                          self.state(week=98, week_left=6 * HOUR)), ("fit", "tight", "shut"))
        self.assertEqual(policy.next_reset(reading(week=90, week_left=48 * HOUR), NOW), NOW + 36 * HOUR)
        self.assertEqual(policy.next_reset(reading(week=100, week_left=6 * HOUR), NOW), NOW + 6 * HOUR)

    def test_the_rest_of_the_worked_table(self):
        week = [(self.places(week=used, week_left=left * HOUR), self.places("codex", week=used, week_left=left * HOUR))
                for used, left in ((50, 144), (80, 96), (80, 16), (89, 48), (92, 6))]
        self.assertEqual(week, [(6, 6), (3, 3), (6, 5), (1, 0), (6, 4)])
        five = [self.places(five=used, week=30, five_left=left * HOUR) for used, left in
                ((50, 2.5), (75, 2), (75, 1), (90, 1), (90, 0.4), (98, 0.05))]
        self.assertEqual(five, [6, 2, 5, 0, 2, 0])
        self.assertEqual([self.state(five=used, week=30, five_left=left * HOUR) for used, left in
                          ((85, 2), (90, 1), (90, 0.4), (98, 0.05))], ["tight", "tight", "fit", "shut"])

    def test_using_it_up_lifts_the_reserve_the_steps_and_racing(self):
        used = dict(week=92, week_left=48 * HOUR, use_up=NOW + 48 * HOUR)
        self.assertEqual((self.places(**used), self.state(**used)), (6, "fit"))
        self.assertEqual(self.places(five=40, five_left=4.8 * HOUR, use_up=NOW + HOUR), 6)
        self.assertEqual(self.places(week=92, week_left=48 * HOUR, use_up=NOW - 1), 0)  # The week it was said for is over.

    def test_a_reset_nobody_knows_and_a_clock_that_moved(self):
        unknown = {"five_hour": {"used_percentage": 99}, "at": NOW}
        self.assertEqual(policy.lead_state(unknown, NOW + HOUR - 1)[0], "shut")
        self.assertEqual(policy.lead_state(unknown, NOW + HOUR)[0], "fit")  # Old: a lead opens and gets a true one.
        far = {"five_hour": {"used_percentage": 99, "resets_at": NOW + 30 * HOUR}, "at": NOW}
        self.assertEqual(policy.lead_state(far, NOW + HOUR)[0], "fit")
        self.assertEqual(policy.lead_state({**unknown, "at": NOW + HOUR}, NOW)[0], "fit")  # Read in the future.

    def test_a_refusal_stands_until_its_retry_time(self):
        refused = reading(cut_off=NOW + HOUR)
        self.assertEqual((policy.worker_limit(6, refused, NOW)[0], policy.lead_state(refused, NOW)[0]), (0, "shut"))
        self.assertEqual(policy.next_reset(refused, NOW), NOW + HOUR)
        self.assertEqual(policy.lead_state(refused, NOW + HOUR)[0], "fit")


class SleepTest(EngineTest):
    def setUp(self):
        self.ahead = 0.0
        real = time.time
        clock = patch("time.time", lambda: real() + self.ahead)
        clock.start()
        self.addCleanup(clock.stop)
        super().setUp()

    def later(self, seconds, ticks=3):
        self.ahead += seconds
        for _ in range(ticks):
            self.watch.tick()

    def use(self, agent, five=10, week=10, five_left=3 * HOUR, week_left=90 * HOUR):
        found = reading(five, week, five_left, week_left, now=time.time())
        self.set_usage(agent, found)

    def spend(self, week=99, left=3 * HOUR):
        for agent in ("claude", "codex"):
            self.use(agent, week=week, week_left=left)

    def asleep(self):
        return self.run_.get("asleep")

    def fall_asleep(self, **kwargs):
        first = self.run_.get("orch")
        self.spend(**kwargs)
        self.until(self.asleep, "the run sleeps")
        self.assertEqual((self.run_.panes(), self.run_.get("orch")), ([], None))
        return first

    def wakes(self, first):
        self.until(lambda: self.orch_pane() and self.orch_pane()["name"] != first, "a lead starts")

    def log(self):
        return (self.run_.dir / "log.md").read_text()

    def user(self, *args):
        return self.cli(*args)

    def contact(self, *args):
        with patch.dict(os.environ, {"CLAUDECODE": "1"}):
            return self.cli(*args)

    def lead(self, *args):
        return self.cli(*args, pane=self.run_.get("orch"))

    # -- the whole of it ---------------------------------------------------
    def test_with_both_spent_it_sleeps_and_goes_on_after_the_reset_with_nothing_lost(self):
        done = self.add("report")
        self.until(lambda: self.status(done) == "review", "a worker does its task")
        self.ask("Keep the old names?")
        self.cli("say", "look at the second half")
        later = self.add("report", "--after", f"T{done}")
        first = self.fall_asleep()
        self.assertAlmostEqual(self.asleep()["until"], time.time() + 3 * HOUR + 60, delta=120)
        self.assertEqual(set(self.asleep()["why"]), {"claude", "codex"})
        self.later(2 * HOUR)
        self.assertEqual((self.run_.panes(), bool(self.asleep())), ([], True))
        self.later(HOUR)  # The reset.
        self.assertIsNone(self.orch_pane())  # Fit, but not for a minute yet.
        self.later(61, ticks=0)
        self.wakes(first)
        self.assertIsNone(self.asleep())
        self.until(lambda: "the run slept" in self.heard(self.run_.get("orch")), "it is told")
        self.assertIn(f"T{done} wait", self.heard(self.run_.get("orch")))
        self.assertEqual((self.status(done), self.status(later)), ("review", "queued"))
        self.assertEqual(self.run_.get("decisions")["Q1"]["state"], "open")

    def test_the_same_across_a_restart_of_the_supervisor_and_a_lost_session(self):
        first = self.fall_asleep()
        since = self.asleep()["since"]
        self.watch = supervisor.Supervisor(self.run_)
        self.later(10)
        self.assertEqual(self.asleep()["since"], since)
        self.run_.set("signed_out.codex", {"at": time.time(), "pane": "w9"})
        panes.tmux("kill-session", "-t", f"={self.run_.config['session']}")
        self.assertEqual(orch.rebuild(self.run_), "session rebuilt")
        self.assertEqual((self.asleep()["since"], self.run_.get("called")), (since, None))
        self.assertTrue(self.run_.get("signed_out.codex"))  # Nobody said go.
        self.assertIsNone(self.run_.get("orch"))
        self.watch = supervisor.Supervisor(self.run_)
        self.later(4 * HOUR)  # The reset passed while nothing ran.
        self.later(61, ticks=0)
        self.wakes(first)

    def test_running_workers_finish_before_it_sleeps(self):
        num = self.add("idle")
        self.until(lambda: self.status(num) == "running", "a worker starts")
        self.spend()
        self.until(lambda: self.orch_pane() is None, "the lead is closed")
        for _ in range(3):
            self.watch.tick()
        self.assertEqual((self.asleep(), self.status(num)), (None, "running"))
        self.assertRegex(supervisor.board(self.run_), r"no lead until \w+ \d\d:\d\d; 1 workers finishing")
        self.cli("cancel", f"T{num}")
        self.until(self.asleep, "then it sleeps")

    def test_a_run_stopped_while_asleep_never_wakes(self):
        self.fall_asleep()
        self.cli("stop", self.run_.name)
        self.assertEqual((self.asleep(), self.run_.get("called")), (None, None))
        self.later(5 * HOUR)
        self.assertEqual(orch.rebuild(self.run_), "")
        self.assertEqual((self.run_.get("status"), self.run_.panes()), ("stopped", []))

    def test_an_unknown_reset_neither_sleeps_for_ever_nor_wakes_in_a_loop(self):
        first = self.run_.get("orch")
        found = {"five_hour": {"used_percentage": 99}}
        for agent in ("claude", "codex"):
            self.set_usage(agent, found)  # With no time of its own either.
        self.until(self.asleep, "it sleeps")
        self.assertAlmostEqual(self.asleep()["until"], time.time() + HOUR + 60, delta=60)
        self.later(HOUR)
        self.later(61, ticks=0)
        self.wakes(first)
        self.until(lambda: self.orch_pane()["status"] == "idle", "it has had its turn")
        self.run_.met("orch")
        for agent in ("claude", "codex"):  # Refused again at once, with no more to go on.
            self.run_.set(f"usage.{agent}", {**found, "at": time.time()})
        self.until(self.asleep, "it sleeps again")
        self.assertEqual(self.asleep()["settle"], handover.SETTLED_AGAIN)
        self.assertAlmostEqual(self.asleep()["until"], time.time() + HOUR + 1800, delta=60)

    def test_with_no_time_to_wake_at_the_user_is_told_the_way_and_it_wakes_on_it(self):
        self.user("limit", "opus=1k/1k", "astra=1/1")
        now = time.time()
        use = {limits.key(self.run_.config["pools"][pool]): [amount, 0] for pool, amount in (("opus", 2000), ("astra", 2e6))}
        self.run_.set("limits_use", {"at": now, "checked": now + HOUR, "use": use, "parts": {}})
        self.run_.set("limits_changed", 0)
        first = self.run_.get("orch")
        self.until(self.asleep, "it sleeps")
        self.assertIsNone(self.asleep()["until"])
        self.assertIn("cortex orch limit ", self.run_.get("needs")["asleep"])
        self.user("limit", "opus=off", "astra=off")
        self.wakes(first)
        self.assertNotIn("asleep", self.run_.get("needs"))

    def test_a_need_an_older_run_left_is_cleared(self):
        self.run_.need("lead", "No lead")
        self.watch.tick()
        self.assertNotIn("lead", self.run_.get("needs"))

    # -- the user ----------------------------------------------------------
    def test_the_user_wakes_it_from_what_is_kept_free_for_them(self):
        first = self.fall_asleep(week=92, left=48 * HOUR)
        self.assertAlmostEqual(self.asleep()["until"], time.time() + 36 * HOUR + 60, delta=120)
        said = self.user("say", "what is left?")
        self.assertNotIn("read at", said)
        self.wakes(first)
        self.until(lambda: "what is left?" in self.heard(self.run_.get("orch")), "it hears")
        self.until(lambda: self.orch_pane()["status"] == "idle", "it answers")
        self.later(handover.FOLLOW_UP + 1)  # No follow-up came.
        self.until(self.asleep, "it goes back to sleep", seconds=40)
        self.assertIsNone(self.run_.get("called"))

    def test_what_is_said_past_the_cap_waits_and_the_user_is_told_until_when(self):
        self.fall_asleep()
        said = self.user("say", "what is left?")
        self.assertIn("read at about", said)
        self.later(10)
        self.assertEqual(self.run_.panes(), [])

    def test_the_board_the_list_and_t3_say_that_it_sleeps_why_and_until_when(self):
        self.fall_asleep()
        board = self.user("status")
        self.assertRegex(board, r"ASLEEP since \w+ \d\d:\d\d, wakes about \w+ \d\d:\d\d")
        self.assertIn("claude: 7d window at 99%", board)
        self.assertIn("asleep", self.user("list"))
        lane = t3.lanes(str(self.run_.dir))["lead"]
        self.assertRegex(lane["title"], r"asleep until \w+ \d\d:\d\d")
        self.assertIn("7d window at 99%", lane["asleep"])

    # -- use it up ----------------------------------------------------------
    def test_only_the_user_says_use_up(self):
        self.use("claude", week=92, week_left=48 * HOUR)
        self.use("codex", week=10)
        ends = self.run_.usage("claude")["seven_day"]["resets_at"]
        said = self.lead("pace", "--use-up", "claude", "--until", "reset")
        self.assertEqual((self.code, self.run_.get("use_up")), (1, None), said)
        self.assertIn("cortex orch pace --use-up claude --until reset", said)
        said = self.contact("pace", "--use-up", "claude", "--until", "reset")
        self.assertEqual(self.code, 1, said)
        self.contact("pace", "--use-up", "claude", "--until", "reset", "--said", "burn what is left")
        self.assertEqual((self.code, self.run_.get("use_up")["claude"]["until"]), (0, ends))
        self.assertEqual(policy.worker_limit(6, self.run_.usage("claude"), time.time())[0], 6)
        self.assertIn('quotes: "burn what is left"', supervisor.board(self.run_))
        self.user("pace", "--use-up", "claude", "--off")
        self.assertNotIn("claude", self.run_.get("use_up"))
        self.user("pace", "--use-up", "claude", "--until", "reset")
        self.ahead += 49 * HOUR  # The week it was said for is over.
        self.assertGreaterEqual(time.time(), self.run_.usage("claude")["use_up"])

    def test_an_exact_answer_applies_by_itself_and_an_older_one_does_not_count(self):
        self.use("claude", week=50)
        options = ("--option", "use-up claude until reset: for the job ends sooner, against none of the week is left",
                   "--option", "keep: for your own chats, against the job waits for the reset")
        self.lead("ask", "Use the week up?", "--kind", "spending", *options, "--pick", "keep", "--why", "safe",
                  "--undo", "take it back", "--only-you", "it spends money")
        self.user("decide", "Q1", "use-up claude until reset")
        self.assertEqual((self.code, sorted(self.run_.get("use_up"))), (0, ["claude"]))
        said = self.lead("pace", "--use-up", "claude", "--until", "reset", "--answer", "Q1")
        self.assertIn("Already in force", said)
        self.user("pace", "--use-up", "claude", "--off")
        said = self.lead("pace", "--use-up", "claude", "--until", "reset", "--answer", "Q1")
        self.assertEqual((self.code, self.run_.get("use_up")), (1, {}), said)
        self.assertIn("older than", said)

    def test_use_up_needs_a_known_reset(self):
        self.run_.set("usage.claude", {"seven_day": {"used_percentage": 50}})
        said = self.user("pace", "--use-up", "claude", "--until", "reset")
        self.assertEqual(self.code, 1, said)
        self.assertIn("not known", said)

    # -- a refusal ----------------------------------------------------------
    def test_a_refusal_for_usage_cuts_the_provider_off_until_a_turn_ends_well(self):
        self.use("claude", five=99, five_left=HOUR)
        pane = self.orch_pane()
        with self.run_.tx():
            orch.on_stop_failure(self.run_, pane, {"error": "rate_limit"})
        self.assertAlmostEqual(self.run_.get("cut_off.claude"), time.time() + HOUR + 60, delta=30)
        orch.worked(self.run_, pane)
        self.assertIsNone(self.run_.get("cut_off.claude"))


if __name__ == "__main__":
    unittest.main()
