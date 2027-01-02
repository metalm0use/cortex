import json
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[2] / "skills" / "harness" / "panoptes" / "scripts"
sys.path.insert(0, str(SCRIPTS))

import capacity  # noqa: E402
import debate  # noqa: E402
import panes  # noqa: E402
import patrol  # noqa: E402
import policy  # noqa: E402

NOW = 1000.0


def usage(five, seven=0, resets=5000):
    return {"five_hour": {"used_percentage": five, "resets_at": resets},
            "seven_day": {"used_percentage": seven, "resets_at": resets * 9}}


class WorkerLimitTests(unittest.TestCase):
    def limit(self, *args, cap=8, **kwargs):
        return policy.worker_limit(cap, usage(*args, **kwargs), NOW)[0]

    def test_narrows_as_the_window_fills(self):
        self.assertEqual([self.limit(p) for p in (0, 49, 50, 75, 89, 90, 100)], [8, 8, 8, 5, 2, 0, 0])  # The reset is 67 minutes off.

    def test_keeps_one_worker_until_the_hold(self):
        self.assertEqual(self.limit(80, cap=2), 1)

    def test_weekly_window_counts_too(self):
        self.assertEqual(self.limit(0, 96), 0)

    def test_a_reset_window_is_empty_again(self):
        self.assertEqual(self.limit(100, resets=NOW - 1), 8)

    def test_unknown_usage_starts_gently(self):
        self.assertEqual(policy.worker_limit(8, None, NOW)[0], 2)

    def test_next_reset_only_when_held(self):
        self.assertEqual(policy.next_reset(usage(95), NOW), 5000)
        self.assertIsNone(policy.next_reset(usage(60), NOW))


class RaceTests(unittest.TestCase):
    """Percent and minutes as one provider really reported them on a day that emptied two windows."""

    def at(self, percent, minutes, **extra):
        return {"five_hour": {"used_percentage": percent, "resets_at": NOW + policy.FIVE_HOURS - minutes * 60}, **extra}

    def test_a_window_that_fills_faster_than_its_clock_gets_one_worker(self):
        for percent, minutes in ((31, 11), (63, 21), (28, 25), (77, 86)):
            limit, why = policy.worker_limit(6, self.at(percent, minutes), NOW)
            self.assertEqual(limit, 1)
            self.assertIn(f"{percent}% of the 5h window gone after {minutes} minutes", why)
        self.assertEqual(policy.worker_limit(6, self.at(92, 40), NOW)[0], 0)

    def test_ordinary_use_is_not_racing(self):
        for percent, minutes in ((1, 1), (14, 5), (34, 197), (51, 207), (49, 150)):
            self.assertEqual(policy.racing(self.at(percent, minutes), NOW), "")
        self.assertEqual(policy.racing({"five_hour": {"used_percentage": 60, "resets_at": None}}, NOW), "")

    def test_the_clock_catches_up(self):
        used = self.at(40, 20)
        self.assertEqual([policy.standing(used, NOW + minutes * 60) for minutes in (0, 30, 60, 300)], [1, 1, 2, 2])

    def test_a_signed_out_provider_has_nothing_to_give(self):
        out = self.at(0, 0, signed_out=True)
        self.assertEqual((policy.worker_limit(6, out, NOW), policy.standing(out, NOW)), ((0, "signed out"), 0))
        self.assertIsNone(policy.next_reset(self.at(95, 100, signed_out=True), NOW))

    def test_ordinary_work_avoids_both(self):
        pools = MixTests.pools
        for claude, codex, chosen in ((self.at(60, 200), self.at(0, 0, signed_out=True), "sonnet"),
                                      (self.at(0, 0, signed_out=True), self.at(80, 200), "sol"),
                                      (self.at(30, 20), self.at(30, 200), "sol")):
            self.assertEqual(policy.doing_pool(pools, {"claude": claude, "codex": codex}, NOW), chosen)


class LeadTests(unittest.TestCase):
    def test_fresh_means_well_clear_of_the_limits(self):
        for five, week, fresh in ((49, 79, True), (50, 0, False), (0, 80, False), (99, 0, False)):
            self.assertEqual(policy.fresh(usage(five, week), NOW), fresh, (five, week))
        self.assertTrue(policy.fresh(None, NOW))  # Unknown counts as room.
        self.assertFalse(policy.fresh({"signed_out": True}, NOW))


class WarmTests(unittest.TestCase):
    life = 55 * 60

    def rung(self, quiet=52 * 60, life=life, tokens=40_000, standing=2, week=0, rings=0):
        return policy.keep_warm(quiet, life, tokens, standing, usage(0, week), NOW, rings)

    def test_only_in_the_last_minutes_before_the_cache_is_gone(self):
        edges = [self.rung(quiet=self.life + by) for by in (-301, -300, -1, 0)]
        self.assertEqual(edges, [False, True, True, False])

    def test_only_when_the_session_is_worth_it_and_the_provider_can_spare_it(self):
        self.assertTrue(self.rung(rings=5, week=79))
        for wrong in ({"tokens": 39_999}, {"standing": 1}, {"standing": 0}, {"week": 80}, {"rings": 6}):
            self.assertFalse(self.rung(**wrong), wrong)
        self.assertTrue(policy.keep_warm(52 * 60, self.life, 40_000, 2, None, NOW, 0))  # Unknown counts as room.

    def test_a_cache_that_lasts_no_longer_than_the_notice_is_left_alone(self):
        self.assertFalse(self.rung(quiet=1, life=5 * 60))


class SignInScreenTests(unittest.TestCase):
    said = "■ Your access token could not be refreshed because your refresh token has expired. Please log out and sign in again."

    def test_it_is_seen_above_a_dialog_and_when_wrapped(self):
        dialog = ["  Approaching rate limits", "› 1. Switch to a smaller model", "  2. Keep current model", "  enter select · esc back"]
        self.assertTrue(panes.signed_out(["• Ran ls", self.said, *dialog]))
        self.assertTrue(panes.signed_out([self.said[:70], self.said[70:110], self.said[110:], "› "]))

    def test_words_about_it_are_not_it(self):
        self.assertFalse(panes.signed_out(["• It printed: please log out and sign in again.", "› "]))
        self.assertFalse(panes.signed_out([self.said, "• Signed in, going on", "■ stream disconnected", "› "]))
        self.assertFalse(panes.signed_out([self.said, "• Ran the tests", "› "]))
        self.assertFalse(panes.signed_out(["Sign in with ChatGPT"]))

    def test_a_new_pane_shows_a_sign_in_page(self):
        self.assertTrue(panes.signed_out(["  Welcome", "› 1. Sign in with ChatGPT"], starting=True))


class ChooseTests(unittest.TestCase):
    pools = {"build": {"agent": "claude", "max": 3}, "think": {"agent": "claude", "max": 1},
             "codex": {"agent": "codex", "max": 2}}

    def choose(self, queued, running=(), cap=4, claude=4, codex=4):
        chosen = policy.choose_tasks([{"pool": p} for p in queued], [{"pool": p} for p in running], self.pools, cap,
                                     {"claude": claude, "codex": codex})
        return [task["pool"] for task in chosen]

    def test_pool_and_overall_caps(self):
        self.assertEqual(self.choose(["think", "think", "build", "build", "build"]), ["think", "build", "build", "build"])

    def test_one_provider_on_hold_does_not_stop_the_other(self):
        self.assertEqual(self.choose(["build", "codex"], claude=0), ["codex"])


class RotationTests(unittest.TestCase):
    def test_thresholds_and_pin(self):
        def advice(tokens, pinned=False):
            return policy.rotation_advice(tokens, 400_000, 0.55, 0.8, pinned)
        self.assertEqual([advice(100_000), advice(220_000), advice(320_000)], ["ok", "soft", "hard"])
        self.assertEqual(advice(390_000, pinned=True), "ok")


class ComposerTests(unittest.TestCase):
    """Screens copied from real panes."""
    rule = "─" * 60

    def test_empty_prompt(self):
        self.assertEqual(panes.composer([self.rule, "❯ ", self.rule, "  auto mode on"]), "")

    def test_text_being_typed(self):
        self.assertEqual(panes.composer([self.rule, "❯ half a thou", self.rule]), "half a thou")

    def test_placeholder_is_not_typing(self):
        self.assertEqual(panes.composer([self.rule, "❯ \x1b[2mTry a prompt\x1b[0m", self.rule]), "")

    def test_dialogs_are_not_prompts(self):
        trust = [self.rule, " Trust this folder?", " ❯ No, exit", "   Yes, I trust this folder", " enter to confirm · esc to cancel"]
        compact = [self.rule, "  Autocompact now defaults to 400k tokens", "  ❯ Apply (all models)", "  enter to confirm · esc to close"]
        self.assertIsNone(panes.composer(trust))
        self.assertIsNone(panes.composer(compact))
        self.assertIsNone(panes.composer([self.rule, "❯ Yes", "  No", "enter to confirm"]))
        self.assertIsNone(panes.composer(["› 1. Yes, continue", "  2. No, quit", "Press enter to continue"]))
        self.assertIsNone(panes.composer([]))


class ReopenTests(unittest.TestCase):
    limits = {"cold": 60_000, "warm": 200_000}

    def reopen(self, tokens, idle, handoff=True):
        return policy.reopen(tokens, idle, 3300, self.limits, handoff)

    def test_age_and_size_decide(self):
        self.assertTrue(self.reopen(150_000, 600))
        self.assertFalse(self.reopen(150_000, 7200))
        self.assertTrue(self.reopen(40_000, 7200))
        self.assertFalse(self.reopen(250_000, 600))

    def test_without_a_handoff_the_session_is_all_there_is(self):
        self.assertTrue(self.reopen(250_000, 7200, handoff=False))


class CapacityTests(unittest.TestCase):
    def test_the_container_limit_wins_over_the_machine(self):
        with tempfile.TemporaryDirectory() as name:
            temp = Path(name)
            (temp / "meminfo").write_text("MemTotal: 16000000 kB\nMemAvailable: 8000000 kB\n")
            (temp / "memory.max").write_text("4000000000\n")
            (temp / "memory.current").write_text("3000000000\n")
            (temp / "memory.stat").write_text("anon 1\ninactive_file 1000000000\n")
            self.assertEqual(capacity.memory(temp / "meminfo", [temp]), (2_000_000_000, 4_000_000_000))
            (temp / "memory.stat").write_text("inactive_file 1000000000\nactive_file 600000000\nslab_reclaimable 200000000\n")
            self.assertEqual(capacity.memory(temp / "meminfo", [temp])[0], 2_400_000_000)  # Half of the cache in use counts too.
            (temp / "memory.max").write_text("max\n")
            self.assertEqual(capacity.memory(temp / "meminfo", [temp])[0], 8_000_000 * 1024)
            self.assertIsNone(capacity.memory(temp / "missing", [temp]))

    def test_slots_leave_a_reserve_and_count_growing_panes(self):
        self.assertEqual(policy.memory_slots(2400, 768, 450, 0), 3)
        self.assertEqual(policy.memory_slots(2400, 768, 450, 800), 1)
        self.assertEqual(policy.memory_slots(500, 768, 450, 0), 0)


class DebateShapeTests(unittest.TestCase):
    def test_bad_results_say_why(self):
        self.assertIn("findings", debate.check("attack", {}))
        self.assertIn("evidence", debate.check("attack", {"findings": [{"id": "A1", "severity": "major", "claim": "x"}]}))
        self.assertIn("ruling", debate.check("judge", {"rulings": [{"id": "A1", "ruling": "maybe", "reason": "x"}]}))

    def test_text_must_be_text(self):
        self.assertIn("reason", debate.check("judge", {"rulings": [{"id": "A1", "ruling": "upheld", "reason": ["line 5"]}]}))

    def test_no_findings_is_valid(self):
        self.assertIsNone(debate.check("attack", {"findings": []}))


class MixTests(unittest.TestCase):
    pools = json.loads((SCRIPTS.parent / "assets" / "pools.json").read_text())["pools"]

    def test_a_build_cannot_stand_in_with_a_barred_pool(self):
        task = {"pool": "sonnet", "debate": None, "model": None, "effort": None, "session": None}
        limits = {"claude": 0, "codex": 1}
        self.assertEqual(policy.stand_in(task, [], self.pools, limits), "sol")
        self.assertIsNone(policy.stand_in(task, [], self.pools, limits, {"sol"}))

    def pick(self, claude, codex):
        return policy.doing_pool(self.pools, {"claude": usage(claude), "codex": usage(codex)}, NOW)

    def test_ordinary_work_goes_to_a_doing_model_with_usage_left(self):
        self.assertEqual(self.pick(10, 5), "sonnet")
        self.assertEqual(self.pick(60, 10), "sol")
        self.assertEqual(self.pick(60, 90), "sonnet")
        self.assertEqual(policy.doing_pool(self.pools, {}, NOW), "sonnet")
        self.assertEqual(policy.doing_pool({"sol": self.pools["sol"]}, {}, NOW), "sol")
        self.assertIsNone(policy.doing_pool({"opus": self.pools["opus"]}, {}, NOW))

    def test_the_default_run_has_six_workers(self):
        self.assertEqual(policy.SIZES["medium"], 6)

    def test_a_full_pool_is_named(self):
        tasks = [{"pool": "opus"}, {"pool": "opus"}]
        self.assertEqual(policy.full_pools(tasks, tasks, self.pools), ["opus pool is full at 2, 2 waiting"])
        self.assertEqual(policy.full_pools(tasks, tasks[:1], self.pools), [])


class StrainTests(unittest.TestCase):
    def level(self, before="easy", **found):
        return policy.strain(found, policy.DEFAULT_PRESSURE, before)

    def test_the_scarce_resource_is_named(self):
        self.assertEqual(self.level(cpu=17, io=70, memory=1), ("strained", "io"))  # As measured with a load of 17.
        self.assertEqual(self.level(cpu=50, io=10), ("tight", "cpu"))
        self.assertEqual(self.level(cpu=20, io=20, memory=2), ("easy", ""))
        self.assertEqual(self.level(), ("easy", ""))

    def test_it_does_not_flap(self):
        self.assertEqual(self.level("strained", io=55)[0], "strained")
        self.assertEqual(self.level("strained", io=45)[0], "tight")
        self.assertEqual(self.level("tight", io=35)[0], "tight")
        self.assertEqual(self.level("tight", io=25)[0], "easy")

    def test_the_lane_to_pause_is_the_one_that_costs_least(self):
        lane = lambda num, **values: {"num": num, "needed": False, "tool": False, "io": 1, **values}  # noqa: E731
        order = policy.park_order([lane(1, needed=True, io=99), lane(2, tool=True, io=50), lane(3), lane(4, io=9)], "io")
        self.assertEqual([found["num"] for found in order], [4, 3, 2, 1])

    def test_pressure_comes_from_the_kernel(self):
        with tempfile.TemporaryDirectory() as folder:
            for kind, value in (("cpu", 17.5), ("io", 70), ("memory", 0)):
                (Path(folder) / f"{kind}.pressure").write_text(f"some avg10=1.00 avg60={value} avg300=2.00 total=5\nfull avg10=0.00\n")
            self.assertEqual(capacity.pressure([Path(folder)]), {"cpu": 17.5, "io": 70.0, "memory": 0.0})
        self.assertIn("cpu", capacity.pressure([], Path("/nowhere")))


class PatrolTests(unittest.TestCase):
    def judge(self, status, quiet, leads=False, tool=False, unread=0, interrupted=False):
        return patrol.judge(leads, status, quiet, tool, unread, interrupted)

    def test_silence_alone_is_not_a_hang(self):
        self.assertEqual(self.judge("busy", 300), "")
        self.assertEqual(self.judge("busy", 5000, tool=True), "")  # A worker's long command has a deadline.
        self.assertEqual(self.judge("idle", 5000), "")

    def test_what_counts_as_stuck(self):
        self.assertEqual(self.judge("busy", 700), "hung")
        self.assertEqual(self.judge("busy", 400, interrupted=True), "hung")
        self.assertEqual(self.judge("busy", 1000, leads=True, tool=True), "hung")
        self.assertEqual(self.judge("idle", 5, leads=True, unread=700), "deaf")
        self.assertEqual(self.judge("attention", 1000, leads=True), "blocked")
        self.assertEqual(self.judge("attention", 1000), "")  # The user's, and nothing else waits for it.

    def tool(self, *entries):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "s.jsonl"
            path.write_text("cut off\n" + "\n".join(json.dumps(entry) for entry in entries))
            return patrol.tool_open(path)

    def test_running_tools_are_read_from_both_session_formats(self):
        use = {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "a"}]}}
        result = {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "a"}]}}
        self.assertTrue(self.tool(use))
        self.assertFalse(self.tool(use, result))
        self.assertFalse(self.tool(use, {"type": "user", "message": {"content": "a new prompt"}}))
        call = {"payload": {"type": "custom_tool_call", "call_id": "b"}}
        self.assertTrue(self.tool(call))
        self.assertFalse(self.tool(call, {"payload": {"type": "custom_tool_call_output", "call_id": "b"}}))
        self.assertFalse(self.tool(call, {"payload": {"type": "turn_aborted"}}))

    def test_a_lead_leaves_a_provider_before_it_is_empty(self):
        self.assertTrue(policy.headroom(None, NOW))
        self.assertTrue(policy.headroom(usage(84), NOW))
        self.assertFalse(policy.headroom(usage(85), NOW))
        self.assertFalse(policy.headroom(usage(10, 95), NOW))
        self.assertTrue(policy.headroom(usage(99, resets=NOW - 1), NOW))


if __name__ == "__main__":
    unittest.main()
