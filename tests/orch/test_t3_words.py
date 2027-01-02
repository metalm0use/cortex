"""The T3 lead's words and ACP updates, made from plain snapshots."""

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

SCRIPTS = Path(__file__).resolve().parents[2] / "skills" / "harness" / "panoptes" / "scripts"
sys.path.insert(0, str(SCRIPTS))

import t3_words as words


KEY = "sk-" + "proj-A1b2C3d4E5f6G7h8I9j0K1l2M3n4"


def task(num, status, title="Fix the export", **fields):
    return dict(num=num, status=status, title=title, **fields)


class Words(unittest.TestCase):
    def test_offers(self):
        config = {"orch": {"pool": "astra"}, "cap": 7, "pools": {
            "opus": dict(agent="claude", **{"class": "think"}),
            "astra": dict(agent="codex", **{"class": "think"}),
            "fable": dict(agent="claude", off=True, **{"class": "think"}),
            "sol": dict(agent="codex", **{"class": "do"}),
            "old": None,
        }}
        model, workers = words.config_options(config, {"model": "old", "workers": "old"}, which=lambda _: "/bin/agent")
        self.assertEqual([x["value"] for x in model["options"]], ["astra", "opus", "pane"])
        self.assertEqual(model["currentValue"], "astra")
        self.assertEqual(workers["currentValue"], "usual")
        self.assertEqual([x["name"] for x in workers["options"]], ["Up to 2", "Up to 4", "Up to 7", "Up to 10"])
        self.assertEqual(workers["options"][2]["value"], "usual")
        _, four = words.config_options({"cap": 4}, which=lambda _: None)
        self.assertEqual([(x["value"], x["name"]) for x in four["options"]],
                         [("2", "Up to 2"), ("usual", "Up to 4"), ("10", "Up to 10")])
        self.assertEqual(four["currentValue"], "usual")
        model, _ = words.config_options(config, {"model": "astra"}, which=lambda agent: agent == "claude")
        self.assertEqual(model["currentValue"], "opus")
        model, workers = words.config_options(config, {"model": "pane", "workers": "4"}, which=lambda _: None)
        # With no program the usual leader is still offered, so that the start can say what is missing.
        self.assertEqual([x["value"] for x in model["options"]], ["astra", "pane"])
        self.assertEqual(model["currentValue"], "pane")
        self.assertEqual(workers["currentValue"], "4")
        with patch.object(words, "skills", lambda: {}):
            update = words.available_commands()
        self.assertEqual(update["sessionUpdate"], "available_commands_update")
        self.assertEqual([x["name"] for x in update["availableCommands"]], ["status", "needs-me", "stop"])

    def test_the_menu_offers_the_skills_cortex_installed(self):
        with tempfile.TemporaryDirectory() as temp:
            def skill(base, name, about="Do it well. Use when this Cortex skill matches the user's task.", managed=True):
                folder = Path(temp, base, "skills", name)
                folder.mkdir(parents=True)
                (folder / "SKILL.md").write_text(f'---\nname: {name}\ndescription: "{about}"\n---\nbody\n')
                if managed:
                    (folder / ".cortex-managed").touch()

            for name in ("grill-me", "fresh", "panoptes", "stop"):
                skill("claude", name)
            skill("claude", "somebody-elses", managed=False)
            skill("codex", "grill-me", "Another copy.")
            skill("codex", "pcap", f"Keep {KEY} out.")
            with patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": f"{temp}/claude", "CODEX_HOME": f"{temp}/codex"}):
                offered = {one["name"]: one["description"] for one in words.available_commands()["availableCommands"]}
                self.assertEqual(["status", "needs-me", "stop", "grill-me", "pcap"], list(offered))
                self.assertEqual("Do it well.", offered["grill-me"])
                marked = {one["name"] for one in words.available_commands()["availableCommands"]
                          if one.get("_meta") == {"cognition.ai/category": "Skills"}}
                self.assertEqual({"grill-me", "pcap"}, marked)  # T3 offers these anywhere in a message, not at its start only.
                self.assertNotIn(KEY, offered["pcap"])
                self.assertEqual(f"{temp}/claude/skills/grill-me/SKILL.md", words.skills()["grill-me"][0])
            with patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": f"{temp}/none", "CODEX_HOME": f"{temp}/none"}):
                self.assertEqual({}, words.skills())

    def test_skills_picked_anywhere_in_a_message(self):
        known = {"grill-me": (), "pcap": ()}
        for text, found in {"Plan it, then $grill-me on it": ["grill-me"], "$pcap, $Grill-Me and $pcap.": ["pcap", "grill-me"],
                            "first\n/skill:pcap": ["pcap"], "costs $5 in $HOME, a$pcap, ${pcap}, $pcap/x, $pcap-2": [],
                            "the /pcap folder": [], "$somebody-elses": []}.items():
            with self.subTest(text):
                self.assertEqual(found, words.picked(text, known))

    def test_plan_statuses_order_and_cleaning(self):
        tasks = [task(9, "cancelled"), task(8, "failed"), task(5, "parked"), task(6, "queued"),
                 task(1, "accepted"), task(4, "review", KEY + "\n" + "x" * 80), task(3, "running"), task(7, "blocked")]
        entries = words.plan(tasks)
        self.assertEqual([x["content"].split()[0] for x in entries], ["T1", "T3", "T4", "T5", "T6", "T7", "T8"])
        self.assertEqual([x["status"] for x in entries], ["completed", "in_progress", "in_progress", "in_progress",
                                                        "pending", "pending", "pending"])
        for entry, suffix in zip(entries[2:], ["(being checked)", "(waiting)", "export", "(stuck)", "(failed)"]):
            self.assertTrue(entry["content"].endswith(suffix))
        self.assertNotIn(KEY, entries[2]["content"])
        self.assertNotIn("\n", entries[2]["content"])
        self.assertLessEqual(len(entries[2]["content"]), 60)

    def test_plan_bounded_with_both_summaries(self):
        tasks = ([task(i, "accepted") for i in range(1, 16)] + [task(16, "running")] +
                 [task(i, "queued") for i in range(17, 32)])
        entries = words.plan(tasks)
        self.assertEqual(len(entries), 12)
        self.assertEqual(entries[0]["content"], "12 done before")
        self.assertEqual(entries[-1]["content"], "and 9 more")
        self.assertEqual(words.plan(list(reversed(tasks))), entries)
        crowded = words.plan([task(i, "parked") for i in range(1, 16)])
        self.assertEqual(len(crowded), 12)
        self.assertEqual(crowded[-1]["content"], "and 4 more")

    def test_plan_throttle_keeps_latest_change_due(self):
        a = words.plan([task(1, "queued")])
        b = words.plan([task(1, "running", progress="one")])
        self.assertTrue(words.plan_due(a, None, None, 0))
        self.assertFalse(words.plan_due(a, a, 0, 10))
        self.assertFalse(words.plan_due(b, a, 0, 9.99))
        self.assertTrue(words.plan_due(b, a, 0, 10))
        self.assertEqual(words.plan([task(1, "running", progress="two")]), b)

    def test_needs_order_and_answer_routes(self):
        kv = {"status": "active", "needs": {"Q1": "First", "Q2": "Second", "Q3": "Done", "w3": "Sign in"},
              "decisions": {"Q1": {"state": "open", "kind": "taste", "asked": 1, "question": "Pick a colour now?"},
                            "Q2": {"state": "open", "kind": "access", "asked": 2, "name": "<b>Access</b>\n" + KEY},
                            "Q3": {"state": "settled"}},
              "rests.3": ["Q2"]}
        rows = kv, [task(3, "blocked")], []
        shown = words.needs_me(rows).splitlines()
        self.assertEqual(len(shown), 3)
        self.assertTrue(shown[0].startswith("Q2"))
        self.assertNotIn(KEY, shown[0])
        self.assertNotIn("<b>", shown[0])
        self.assertIn("card", shown[0])
        self.assertIn("chat agent", shown[0])
        self.assertTrue(shown[1].startswith("Q1 · Pick a colour now"))
        self.assertIn("here", shown[1])
        self.assertIn("Sign in", shown[2])
        self.assertEqual(words.needs_me(({"status": "finished", "needs": kv["needs"]}, [], [])), "Nothing needs you.")

    def test_status_state_first_and_short_progress_lines(self):
        kv = {"status": "active", "orch": "lead-1", "needs": {"w3": "Sign in"}}
        rows = kv, [task(1, "accepted"), task(2, "running"), task(3, "queued")], [
            {"name": "lead-1", "role": "orch", "agent": "claude"}]
        shown = words.status(rows, lead="opus", progress={2: "Exporting\n" + KEY}, week_used=0)
        lines = [line.rstrip() for line in shown.splitlines()]
        self.assertTrue(lines[0].startswith("Running"))
        self.assertIn("Opus leads", shown)
        self.assertIn("done 1 · running 1 · next 1", lines)
        self.assertTrue(any(line.startswith("T2") and "Exporting" in line for line in lines))
        self.assertNotIn(KEY, shown)
        self.assertIn("/needs-me", shown)
        self.assertIn("0%", shown)
        for state, extra, action in (("Stopped", {"status": "stopped"}, "write here"),
                                     ("Finished", {"status": "finished"}, "write here"),
                                     ("Sleeping", {"status": "active", "asleep": {"until": None}}, "write here"),
                                     ("Starting", {"status": "active"}, "/status")):
            with self.subTest(state=state):
                shown = words.status((extra, [], []))
                self.assertTrue(shown.startswith(state))
                self.assertIn(action, shown.lower())

    def test_model_names_short_and_in_full(self):
        for model, effort, short, full in (
                ("claude-sonnet-5-6", "medium", "Sonnet medium", "Sonnet 5.6, medium effort"),
                ("claude-opus-5-6[1m]", "high", "Opus high", "Opus 5.6, high effort"),
                ("claude-haiku-5-20260101", None, "Haiku", "Haiku 5"),
                ("gpt-6.2-sol", "xhigh", "Sol xhigh", "Sol 6.2, xhigh effort"),
                ("opus", "medium", "Opus medium", "Opus, medium effort"),
                ("gpt-5.5", "low", "gpt-5.5 low", "gpt-5.5, low effort"),
                (None, "low", "", "")):
            with self.subTest(model=model):
                parts = words.model_parts(model, effort)
                self.assertEqual((words.model_short(*parts), words.model_line(*parts)), (short, full))

    def test_status_says_what_each_runs_on(self):
        kv = {"status": "active", "orch": "g2", "lead_ran": {"pane": "g2", "model": "claude-opus-5-6", "effort": "high"}}
        panes = [{"name": "g2", "role": "orch", "agent": "claude", "model": "opus", "effort": "medium"},
                 {"name": "w1", "role": "worker", "agent": "codex", "model": "gpt-6.2-sol", "effort": "medium"}]
        tasks = [task(1, "running", pane="w1"), task(2, "running", pane="w2", ran_model="claude-sonnet-5-6", ran_effort="low")]
        lines = [line.rstrip() for line in words.status((kv, tasks, panes)).splitlines()]
        self.assertIn("Lead · Opus 5.6, high effort", lines)
        self.assertIn("T1 · Fix the export · Sol 6.2, medium effort", lines)
        self.assertIn("T2 · Fix the export · Sonnet 5.6, low effort", lines)
        kv["lead_ran"]["pane"] = "g1"  # What an earlier lead said is not about this one.
        self.assertIn("Lead · Opus, medium effort", words.status((kv, tasks, panes)))

    def test_titles(self):
        self.assertEqual(words.thread_title("What it does", task=7, ran="Sonnet medium"), "T7 · Sonnet medium · What it does")
        self.assertEqual(words.thread_title("What it does", task=7), "T7 · What it does")
        self.assertEqual(words.thread_title("First\nwords", started="23:40"), "Lead · First words · 23:40")
        title = words.thread_title("safe\u202e\x00\n" + KEY + " " + "x" * 120, task=100, started="07:00")
        self.assertTrue(title.endswith(" · 07:00"))
        self.assertLessEqual(len(title), 80)
        for hidden in (KEY, "\n", "\x00", "\u202e"):
            self.assertNotIn(hidden, title)
