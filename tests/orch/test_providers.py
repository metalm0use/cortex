"""A provider that is racing through its window, or signed out, never stops the run and never looks free."""

import json
import os
import time
import unittest
from unittest.mock import patch

import test_engine  # noqa: I001  (puts the scripts on the path)
import handover
import orch
import panes
import policy
import supervisor

EngineTest = test_engine.LimitTests.__base__


class ProviderTests(EngineTest):
    def setUp(self):
        super().setUp()
        for variable, name in (("CLAUDE_CONFIG_DIR", ".credentials.json"), ("CODEX_HOME", "auth.json")):
            folder = self.temp / variable
            folder.mkdir()
            (folder / name).write_text("{}")
            os.utime(folder / name, (1, 1))
            patcher = patch.dict(os.environ, {variable: str(folder)})
            patcher.start()
            self.addCleanup(patcher.stop)

    def window(self, agent, percent, minutes, week=None):
        """That much of its 5-hour window used, that long after it began, and of its 7-day window."""
        found = {"five_hour": {"used_percentage": percent, "resets_at": time.time() + policy.FIVE_HOURS - minutes * 60}}
        if week is not None:
            found["seven_day"] = {"used_percentage": week, "resets_at": time.time() + 86400}
        self.set_usage(agent, found)

    def way_out(self, agent="claude"):
        return (handover.way_out(self.run_, agent, time.time()) or {}).get("agent")

    # -- racing
    def test_a_racing_provider_runs_one_worker(self):
        for agent in ("claude", "codex"):
            self.window(agent, 40, 10)
        first, second = self.add("idle", pool="opus"), self.add("idle", pool="opus")
        self.until(lambda: self.status(first) == "running", "one starts")
        for _ in range(4):
            self.watch.tick()
        self.assertEqual(self.status(second), "queued")
        self.assertIn("claude 1/6: 40% of the 5h window gone after 10 minutes", supervisor.board(self.run_))

    def lead_spec(self):
        return handover.spec_for_lead(self.run_, time.time())["agent"]

    def test_racing_does_not_move_the_lead(self):
        self.window("claude", 40, 10)
        self.window("codex", 5, 200)
        self.assertEqual((self.way_out(), self.lead_spec()), (None, "claude"))
        self.run_.set("pin", None)
        self.cli("say", "go on")
        self.until(lambda: "go on" in self.heard("orch-g1") and self.orch_pane()["status"] == "idle", "it hears")
        self.assertNotIn("Hand over", self.heard("orch-g1"))

    def test_a_lead_leaves_only_a_provider_without_room(self):
        self.window("claude", 84, 200)
        self.window("codex", 5, 200)
        self.assertIsNone(self.way_out())
        self.window("claude", 95, 200)
        self.window("codex", 40, 10)
        self.assertEqual((self.way_out(), self.lead_spec()), ("codex", "codex"))  # Racing beats stopping for hours.

    def test_a_stand_in_goes_back_only_to_a_fresh_chosen_orch(self):
        self.window("codex", 5, 200)
        self.window("claude", 40, 200, week=70)
        self.assertEqual(self.way_out("codex"), "claude")
        for percent, minutes, week in ((50, 200, 0), (40, 200, 80), (40, 10, 0)):  # Used, a used week, racing.
            self.window("claude", percent, minutes, week=week)
            self.assertIsNone(self.way_out("codex"), (percent, minutes, week))
        self.window("claude", 40, 200)
        self.run_.set("avoid", {"agent": "claude", "until": time.time() + 600})
        self.assertIsNone(self.way_out("codex"))

    def test_a_spent_stand_in_goes_back_to_a_chosen_orch_with_any_room(self):
        self.window("codex", 95, 200)
        self.window("claude", 70, 200)
        self.assertEqual(self.way_out("codex"), "claude")

    def test_with_no_room_anywhere_the_chosen_orch_is_still_named(self):
        self.window("claude", 95, 200)
        self.window("codex", 95, 200)
        self.assertEqual((self.way_out(), self.way_out("codex"), self.lead_spec()), (None, None, "claude"))

    def test_a_one_vendor_run_keeps_its_lead(self):
        self.window("claude", 95, 200)
        self.run_.config["one_vendor"] = True
        self.assertEqual((self.way_out(), self.lead_spec()), (None, "claude"))

    def words(self, agent, tokens=0):
        return orch.rotation_words(self.run_, {**self.orch_pane(), "agent": agent, "tokens": tokens})

    def test_going_back_is_said_at_most_every_half_hour_and_a_pin_holds_it(self):
        self.window("claude", 10, 200)
        full = int(self.run_.config["compact_window"] * 0.9)
        self.assertNotIn("has room", self.words("codex"))  # The run was started with --long, so it is pinned.
        self.run_.set("pin", None)
        said = self.words("codex")
        self.assertIn("claude, the chosen orch, has room again", said)
        self.assertIn("next clean boundary", said)
        self.assertEqual(self.words("codex"), "")
        self.assertIn("Rotate now", self.words("codex", full))  # Held back, so the other reasons still count.
        self.run_.set("return_advised", time.time() - 1801)
        self.assertIn("has room again", self.words("codex"))

    def test_a_pin_and_a_recent_return_do_not_hold_a_forced_exit(self):
        self.window("claude", 10, 200)
        self.window("codex", 95, 200)
        self.run_.set("return_advised", time.time())
        self.assertTrue(self.run_.get("pin"))
        self.assertIn("nearly out of usage", self.words("codex"))

    def replaced(self, step, *args):
        """Why the lead was replaced by this step of the supervisor."""
        self.watch.now = time.time()
        with patch.object(handover, "replace") as replace:
            step(*args)
        return replace.call_args[0][1] if replace.called else ""

    def test_a_cut_off_stand_in_says_that_the_chosen_orch_has_room(self):
        self.window("claude", 10, 200)
        pane = {**self.orch_pane(), "agent": "codex", "retry_at": time.time() + 6000}
        why = self.replaced(self.watch.lead_cut_off, pane)
        self.assertEqual(why, "codex was cut off, and claude, the chosen orch, has room again")

    def test_a_stand_in_that_signed_in_again_is_not_called_signed_out(self):
        self.window("claude", 10, 200)
        self.run_.set_pane("orch-g1", agent="codex", status="stalled", detail=supervisor.SIGNED_OUT)
        why = self.replaced(self.watch.sign_ins)
        self.assertEqual(why, "codex had to sign in again, and claude, the chosen orch, has room again")

    def test_a_cut_off_lead_moves_to_a_racing_provider(self):
        self.window("claude", 100, 200)
        self.window("codex", 40, 10)
        self.run_.set_pane("orch-g1", status="stalled", detail="rate_limit", retry_at=time.time() + 6000)
        self.until(lambda: self.orch_pane() and self.orch_pane()["agent"] == "codex", "the other one leads")

    def test_a_spent_lead_that_signs_in_again_does_not_call_the_stand_in_chosen(self):
        self.window("claude", 95, 200)
        self.run_.set_pane("orch-g1", status="stalled", detail=supervisor.SIGNED_OUT)
        why = self.replaced(self.watch.sign_ins)
        self.assertEqual(why, "claude is out of usage, so codex leads for now")

    def test_a_spent_stand_in_is_said_to_hand_back_to_the_chosen_orch(self):
        self.window("codex", 95, 200)
        self.window("claude", 70, 200)
        pane = {**self.orch_pane(), "agent": "codex", "retry_at": time.time() + 6000}
        self.assertEqual(self.replaced(self.watch.lead_cut_off, pane), "codex is out of usage, so claude, the chosen orch, leads")

    # -- a lead that keeps failing
    def cut_off(self, agent, failures=4, later=0):
        """The lead on this provider is cut off. Why it was replaced, if it was."""
        pane = {**self.orch_pane(), "agent": agent, "failures": failures, "retry_at": time.time() + later + 480}
        self.watch.now = time.time() + later
        with patch.object(handover, "replace") as replace:
            self.watch.lead_cut_off(pane)
        return replace.call_args[0][1] if replace.called else ""

    def fit(self, agent, later=0):
        return handover.standing(self.run_, agent, time.time() + later)

    def both_avoided(self):
        for agent in ("claude", "codex"):
            self.window(agent, 5, 200)
        self.assertTrue(self.cut_off("claude"))
        self.cut_off("codex")

    def test_a_second_failing_provider_does_not_erase_the_first(self):
        for agent in ("claude", "codex"):
            self.window(agent, 5, 200)
        self.assertTrue(self.cut_off("claude"))
        self.assertEqual(self.cut_off("codex"), "")  # Both are avoided: the lead stays and retries.
        self.assertEqual((self.fit("claude"), self.fit("codex")), (0, 0))

    def test_seeing_the_same_stall_again_does_not_extend_it(self):
        self.window("codex", 5, 200)
        self.cut_off("claude")
        self.cut_off("claude", later=1800)
        self.assertEqual(self.fit("claude", later=3601), 2)
        self.cut_off("claude", later=3700)  # A new failure after it ran out counts again.
        self.assertEqual(self.fit("claude", later=3701), 0)

    def test_an_avoided_provider_on_record_in_the_old_shape_is_kept(self):
        self.window("claude", 5, 200)
        self.window("codex", 5, 200)
        self.run_.set("avoid", {"agent": "claude", "until": time.time() + 600})
        self.cut_off("codex")
        self.assertEqual((self.fit("claude"), self.fit("codex")), (0, 0))

    def test_a_good_claude_lead_turn_clears_only_its_own_entry(self):
        self.both_avoided()
        orch.worked(self.run_, {"name": "w1", "role": "worker", "agent": "claude"})
        self.assertEqual(self.fit("claude"), 0)
        with self.run_.tx():
            orch.on_stop(self.run_, self.orch_pane(), {})
        self.assertEqual((self.fit("claude"), self.fit("codex")), (2, 0))

    def test_a_good_codex_lead_turn_clears_its_entry(self):
        self.both_avoided()
        self.run_.set_pane("orch-g1", agent="codex")
        done = {"type": "agent-turn-complete", "thread-id": self.orch_pane()["session"]}
        self.cli("_notify", "orch-g1", json.dumps(done))
        self.assertEqual((self.fit("claude"), self.fit("codex")), (0, 2))

    # -- keeping an idle lead cached
    def quiet(self, minutes):
        self.run_.set_pane("orch-g1", seen=time.time() - minutes * 60)

    def keep_warm(self, outcome="rang"):
        """One pass of that step alone. Whether it rang."""
        self.watch.now = time.time()
        with patch.object(panes, "ring", return_value=outcome) as ring:
            self.watch.keep_warm()
        return ring.called

    def rings(self):
        return (self.run_.get("warm") or {}).get("rings", 0)

    def mail(self):
        return self.run_.rows("SELECT * FROM messages WHERE dest='orch'")

    def idle(self, what):
        self.until(lambda: self.orch_pane()["status"] == "idle" and not self.run_.unread("orch"), what)

    def test_an_idle_lead_is_rung_before_its_session_is_forgotten(self):
        self.run_.need("orch", "nothing to do until you act")  # So that nothing else wakes it.
        self.quiet(52)
        self.until(lambda: "keeps your session cached" in self.heard("orch-g1"), "it is rung")
        self.idle("it answers")
        for _ in range(3):
            self.watch.tick()
        self.assertEqual((self.rings(), self.heard("orch-g1").count("keeps your session cached")), (1, 1))
        self.assertLess(time.time() - self.orch_pane()["seen"], 30)  # The turn starts the wait again.
        self.assertEqual(self.mail(), [])  # Neither mail nor a nudge or check-in.

    def test_a_ring_to_stay_cached_does_not_put_off_a_check_in(self):
        self.run_.config["cache_minutes"]["claude"] = 30
        num = self.add("work")
        self.until(lambda: self.status(num) == "running", "it runs")
        self.idle("the lead is idle")
        self.quiet(26)
        self.until(lambda: "keeps your session cached" in self.heard("orch-g1"), "it is rung")
        self.idle("it answers")
        warm = self.run_.get("warm")
        self.run_.set("warm", {**warm, "since": warm["since"] - 300})  # Five minutes on: 31 since its own last turn.
        self.until(lambda: "Check-in" in self.heard("orch-g1"), "the check-in comes on time")

    def test_no_ring_while_a_change_or_a_pause_is_on_or_mail_waits(self):
        self.quiet(52)
        for key in ("rotation", "proving", "paused"):
            self.run_.set(key, True)
            self.assertFalse(self.keep_warm(), key)
            self.run_.set(key, None)
        ident = self.run_.send("orch", "user", "wait")
        self.assertFalse(self.keep_warm())
        self.run_.update("messages", "id", ident, delivered=1, handled=1)
        self.window("claude", 40, 10)  # Racing.
        self.assertFalse(self.keep_warm())
        self.window("claude", 5, 200, week=80)
        self.assertFalse(self.keep_warm())
        self.window("claude", 5, 200)
        self.assertTrue(self.keep_warm())
        self.assertFalse(self.keep_warm())  # Its turn has not shown yet.

    def test_six_rings_in_a_row_until_new_mail_or_a_new_lead(self):
        done = {"pane": "orch-g1", "rings": 6, "at": time.time() - 100, "since": time.time() - 100}
        self.run_.set("warm", done)
        self.quiet(52)
        self.assertFalse(self.keep_warm())
        self.cli("say", "go on")
        self.until(lambda: "go on" in self.heard("orch-g1"), "it hears")
        self.idle("it is done")
        self.quiet(52)
        self.assertTrue(self.keep_warm())
        self.assertEqual(self.rings(), 1)
        handover.take_lead(self.run_, "orch-g1", "again")
        self.assertEqual(self.rings(), 0)

    def test_a_failed_ring_leaves_no_trace_and_is_tried_again(self):
        self.quiet(52)
        before = self.orch_pane()
        for agent in ("claude", "codex"):
            self.run_.set_pane("orch-g1", agent=agent, seen=time.time() - (52 if agent == "claude" else 27) * 60)
            before = self.orch_pane()
            for outcome in ("typing", "dialog"):
                self.assertTrue(self.keep_warm(outcome))
                after = self.orch_pane()
                self.assertEqual((after["status"], after["seen"]), ("idle", before["seen"]))
        self.assertEqual((self.rings(), self.mail(), self.run_.get("typing", [])), (0, [], []))

    def test_a_codex_lead_is_busy_from_the_ring(self):
        self.run_.set_pane("orch-g1", agent="codex", seen=time.time() - 27 * 60)
        self.assertTrue(self.keep_warm())
        self.assertEqual(self.orch_pane()["status"], "busy")

    def test_codex_activity_after_a_ring_is_what_the_check_in_counts_from(self):
        self.run_.set_pane("orch-g1", agent="codex", status="idle", seen=time.time() - 26 * 60)
        self.assertTrue(self.keep_warm())
        now = time.time()
        self.run_.set("warm", {**self.run_.get("warm"), "at": now - 40 * 60, "since": now - 70 * 60})
        self.run_.set_pane("orch-g1", status="idle", seen=now - 30 * 60)
        self.watch.now = now - 27 * 60
        with patch.object(panes, "working", return_value=True):
            self.watch.watch_codex_turn(self.orch_pane())  # Somebody typed into the pane.
        ended = now - 26 * 60
        self.run_.set_pane("orch-g1", status="idle", seen=ended)
        self.assertEqual(self.watch.quiet_since(self.orch_pane()), ended)
        self.assertTrue(self.keep_warm())
        self.assertEqual(self.rings(), 2)  # Only new mail starts the count again.
        self.assertEqual(self.watch.quiet_since(self.orch_pane()), ended)

    # -- which Codex reading counts
    def codex_pane(self, name, age):
        """A Codex worker that has been open this many seconds."""
        at = time.time() - age
        with self.run_.tx():
            self.run_.db.execute("INSERT INTO panes(name,pane_id,role,agent,task,status,session,started,seen) "
                                 "VALUES (?,?,'worker','codex',1,'idle',?,?,?)", (name, name, name, at, at))

    def token_count(self, session, percent, stamp, tokens=1000, resets=14400):
        """Add to that session's file what Codex writes about usage."""
        folder = self.temp / "CODEX_HOME" / "sessions"
        folder.mkdir(exist_ok=True)
        primary = {"used_percent": percent, "window_minutes": 300, "resets_at": time.time() + resets}
        event = {"payload": {"type": "token_count", "info": {"last_token_usage": {"total_tokens": tokens}},
                             "rate_limits": {"primary": primary}}}
        if stamp is not None:
            event["timestamp"] = stamp
        with open(folder / f"rollout-x-{session}.jsonl", "a") as handle:
            handle.write(json.dumps(event) + "\n")

    def codex_read(self):
        self.watch.now = time.time()
        self.watch.read_codex()
        return self.run_.usage("codex")["five_hour"]["used_percentage"]

    def test_an_older_codex_reading_does_not_replace_a_newer_one(self):
        self.codex_pane("early", 500)
        self.codex_pane("late", 400)
        self.token_count("early", 60, "2026-01-02T12:00:00.500Z")
        self.token_count("late", 26, "2026-01-02T11:00:00.000Z")
        self.assertEqual(self.codex_read(), 60)
        self.assertEqual(policy.worker_limit(6, self.run_.usage("codex"), time.time())[0], 1)
        self.run_.set_pane("early", status="retiring")  # Its reading stays after it.
        self.assertEqual(self.codex_read(), 60)
        self.token_count("late", 2, "2026-01-02T13:00:00.000Z", resets=18000)  # A new window.
        self.assertEqual(self.codex_read(), 2)

    def test_a_codex_reading_without_a_time_never_replaces_a_timed_one(self):
        self.codex_pane("early", 500)
        self.token_count("early", 30, None)
        self.assertEqual(self.codex_read(), 30)  # Better than nothing.
        self.token_count("early", 40, None)
        self.assertEqual(self.codex_read(), 40)
        self.token_count("early", 60, "2026-01-02T12:00:00.000Z")
        self.assertEqual(self.codex_read(), 60)
        for tokens, stamp in ((2000, None), (3000, "yesterday"), (4000, 17)):
            self.token_count("early", 26, stamp, tokens=tokens)
            self.assertEqual(self.codex_read(), 60, stamp)
            self.assertEqual(self.run_.pane("early")["tokens"], tokens)

    # -- signed out
    def renew(self, variable, name):
        os.utime(self.temp / variable / name, (time.time() + 1, time.time() + 1))

    def test_signed_out_work_waits_and_returns_by_itself(self):
        (self.run_.dir / "no-sign-in").touch()
        self.window("codex", 95, 200)  # Nowhere else to go.
        num = self.add("sign_in")
        self.until(lambda: self.run_.get("signed_out.claude") and self.status(num) == "queued"
                   and not self.run_.panes("worker"), "it is put back")
        self.assertIn("/login", self.run_.get("needs")["claude"])
        self.assertIn("waits for you to sign in to claude", supervisor.board(self.run_))
        self.assertEqual(self.run_.task(num)["crashes"], 0)
        (self.run_.dir / "no-sign-in").unlink()
        self.renew("CLAUDE_CONFIG_DIR", ".credentials.json")
        self.until(lambda: self.status(num) == "review", "it goes on")
        self.assertNotIn("claude", self.run_.get("needs"))

    def test_everyday_work_moves_to_the_other_provider(self):
        (self.run_.dir / "no-sign-in").touch()
        num = self.add("sign_in", "--or", "sol")  # A pool named in `add` stays assigned without one.
        self.until(lambda: self.run_.task(num)["pool"] == "sol", "it moves")

    def test_the_other_provider_leads_while_one_is_signed_out(self):
        self.run_.sign_out(self.orch_pane(), 0)
        self.until(lambda: self.orch_pane() and self.orch_pane()["agent"] == "codex", "the other one leads")
        self.assertEqual(self.run_.get("orch_crashes", []), [])

    def test_a_lead_with_nowhere_to_go_comes_back_after_the_sign_in(self):
        self.window("codex", 95, 200)
        self.run_.sign_out(self.orch_pane(), 0)
        for _ in range(4):
            self.watch.tick()
        self.assertEqual((self.run_.get("orch"), self.orch_pane()["status"]), ("orch-g1", "stalled"))
        self.renew("CLAUDE_CONFIG_DIR", ".credentials.json")
        self.until(lambda: self.run_.get("orch") == "orch-g2" and self.orch_pane()["status"] == "idle", "a fresh one leads")

    def test_a_pane_older_than_the_sign_in_gets_one_fresh_try(self):
        pane = self.orch_pane()
        self.run_.sign_out(pane, pane["started"] + 1)
        self.assertIsNone(self.run_.get("signed_out.claude"))
        self.run_.sign_out({**pane, "started": pane["started"] + 2}, pane["started"] + 1)  # A fresh one fails too.
        self.assertTrue(self.run_.get("signed_out.claude"))

    def stale_panes(self):
        """Two claude workers that started before the sign-in on disk was renewed."""
        nums = [self.add("work", pool="opus"), self.add("work", pool="opus")]
        self.until(lambda: len(self.run_.panes("worker")) == 2 and all(self.status(n) == "running" for n in nums), "both start")
        names = [self.run_.task(n)["pane"] for n in nums]
        for name in names:
            self.run_.set_pane(name, started=time.time() - 100)
        return names

    def saved(self, at):
        os.utime(self.temp / "CLAUDE_CONFIG_DIR" / ".credentials.json", (at, at))

    def auth_fails(self, name):
        orch.on_stop_failure(self.run_, self.run_.pane(name), {"error": "authentication_failed"})
        return bool(self.run_.get("signed_out.claude"))

    def test_every_pane_older_than_a_renewal_is_excused_for_it(self):
        first, second = self.stale_panes()
        self.saved(time.time() - 50)
        self.assertFalse(self.auth_fails(first))
        self.saved(time.time() - 40)  # Another pane refreshed its token in between.
        self.assertFalse(self.auth_fails(second))
        fresh = lambda: [p["name"] for p in self.run_.panes("worker") if p["name"] not in (first, second)]
        self.until(fresh, "the work is retried with the renewed sign-in")
        self.assertTrue(self.auth_fails(fresh()[0]))

    def test_panes_that_each_rewrite_the_sign_in_are_not_retried_for_ever(self):
        first, second = self.stale_panes()
        self.saved(time.time() - 50)
        self.assertFalse(self.auth_fails(first))
        self.run_.set_pane(second, started=time.time() - 20)  # Started after that renewal,
        self.saved(time.time() - 10)  # and it wrote the file again before failing.
        self.assertTrue(self.auth_fails(second))

    def test_codex_says_it_only_on_its_screen(self):
        self.window("claude", 95, 200)
        num = self.add("work", pool="astra")
        self.until(lambda: self.status(num) == "running" and self.run_.panes("worker"), "it starts")
        name = self.run_.task(num)["pane"]
        self.run_.set_pane(name, status="busy", session="s", seen=time.time() - 100)
        screen = ["■ Your access token could not be refreshed. Please log out and sign in again.", "› 1. Keep current model",
                  "  enter select · esc back"]
        with patch.object(panes, "capture", lambda *_args, **_more: screen), patch.object(panes, "working", lambda _pane: False):
            self.watch.now = time.time()
            self.watch.watch_codex_turn(self.run_.pane(name))
        self.assertTrue(self.run_.get("signed_out.codex"))
        self.until(lambda: self.status(num) == "queued" and not self.run_.panes("worker"), "it is put back")
        self.cli("resume")
        self.assertIsNone(self.run_.get("signed_out.codex"))

    def test_codex_output_that_quotes_the_error_is_not_the_error(self):
        said = "■ Your access token could not be refreshed. Please log out and sign in again."
        dialog = ["› 1. Allow once", "  enter select · esc back"]
        self.window("claude", 95, 200)
        num = self.add("work", pool="astra")
        self.until(lambda: self.status(num) == "running" and self.run_.panes("worker"), "it starts")
        name = self.run_.task(num)["pane"]
        for screen in (["• Ran cat log", "  └ " + said, *dialog], ["• The log says:", "", "  " + said, *dialog],
                       ["■ stream disconnected", "", "› why must I sign in again?"]):
            self.run_.set_pane(name, status="busy", session="s", seen=time.time() - 100)
            with patch.object(panes, "capture", lambda *_args, **_more: screen), \
                    patch.object(panes, "working", lambda _pane: False):
                self.watch.now = time.time()
                self.watch.watch_codex_turn(self.run_.pane(name))
            self.assertIsNone(self.run_.get("signed_out.codex"), screen)
            if screen[-len(dialog):] == dialog:
                self.assertEqual(self.run_.pane(name)["status"], "attention")
        # Its own line still counts: above a dialog, and wrapped.
        self.assertTrue(panes.signed_out(["• Ran ls", said, *dialog]))
        self.assertTrue(panes.signed_out([said[:30], said[30:60], said[60:], "› "]))
        self.assertFalse(panes.signed_out([said, "• Ran the tests", "› "]))
        self.assertFalse(panes.signed_out([said, "■ stream disconnected", *dialog]))

    # -- nobody watching
    def test_the_board_says_when_nothing_watches(self):
        self.assertNotIn("NOT WATCHED", supervisor.board(self.run_))
        self.run_.set("heartbeat", time.time() - 7200)
        self.assertIn("cortex orch resume", supervisor.board(self.run_))
        self.assertIn("not watched", self.cli("list"))
        self.assertIn("started again", self.cli("status"))
        self.run_.set("status", "finished")
        self.assertNotIn("NOT WATCHED", supervisor.board(self.run_))


del EngineTest

if __name__ == "__main__":
    unittest.main()
