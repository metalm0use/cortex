"""Claude panes start with few tools, and a task can be given more."""

import json
import shlex
import unittest
from types import SimpleNamespace

import test_engine  # noqa: I001  (puts the scripts on the path)
import orch
import panes

EngineTest = test_engine.LimitTests.__base__
SHORT = "Bash,Read,Edit,Write"


class ToolListTests(unittest.TestCase):
    def listed(self, config=None, **spec):
        return panes.tool_list({"claude_tools": "short"} if config is None else config, {"agent": "claude", **spec})

    def test_the_setting_a_pool_and_a_task_say_which(self):
        short = SHORT.split(",")
        self.assertEqual(self.listed(), short)
        self.assertEqual(self.listed(add_tools=["WebSearch", "Read"]), [*short, "WebSearch"])
        self.assertEqual(self.listed(tools=["Bash"], add_tools=["Agent"]), ["Bash", "Agent"])
        self.assertEqual(self.listed({"claude_tools": "full"}, tools="short"), short)
        self.assertIsNone(self.listed(add_tools="full"))
        self.assertIsNone(self.listed(tools="full", add_tools=["Agent"]))

    def test_a_run_from_before_keeps_everything(self):
        self.assertIsNone(self.listed({}))
        self.assertIsNone(self.listed({}, add_tools=["WebSearch"]))

    def test_the_users_own_flags_and_codex_are_left_alone(self):
        for args in (["--tools", "Bash"], ["--tools=Bash"], ["--mcp-config=x.json"], ["--strict-mcp-config"]):
            self.assertIsNone(self.listed(args=args), args)
        self.assertIsNone(panes.tool_list({"claude_tools": "short"}, {"agent": "codex"}))

    def test_research_plans_checks_and_comparisons_get_the_web(self):
        kv = {"comparison": {"answers": [7]}}
        run = SimpleNamespace(get=kv.get)

        def added(num=1, kind="work", work_kind="build"):
            return panes.task_tools(run, {"num": num, "kind": kind, "work_kind": work_kind})

        web = ["WebSearch", "WebFetch"]
        for how in ({"work_kind": "find"}, {"work_kind": "plan"}, {"num": 7}, {"kind": "attack", "work_kind": "review"},
                    {"kind": "defend", "work_kind": "review"}, {"kind": "judge", "work_kind": "judge"}):
            self.assertEqual(added(**how), web, how)
        for work_kind in ("build", "fix", "review", "try", "write"):
            self.assertEqual(added(work_kind=work_kind), [], work_kind)

    def test_only_plain_names_are_taken(self):
        self.assertEqual(panes.parse_tools("WebSearch, Agent"), ["WebSearch", "Agent"])
        self.assertEqual(panes.parse_tools("full"), "full")
        for bad in ("", "short", "Bash(git:*)", "mcp__server__tool", "--model", "Read;rm", "a b"):
            with self.assertRaises(ValueError, msg=bad):
                panes.parse_tools(bad)
        self.assertTrue(all(map(panes.tool_setting, ("short", "full", ["Bash"]))))
        self.assertFalse(any(map(panes.tool_setting, ("Bash", [], ["a b"], None, 3))))


class ToolPaneTests(EngineTest):
    def command(self, pane):
        lines = (self.run_.dir / "panes" / pane / "launch.sh").read_text().split("\n")
        return shlex.split(next(line for line in lines if "--settings" in line))

    def started(self, num):
        self.until(lambda: self.status(num) == "running", "it starts")
        return self.command(self.run_.task(num)["pane"])

    def tools(self, command):
        return next((arg.split("=")[1] for arg in command if arg.startswith("--tools=")), None)

    def test_lead_and_worker_start_short_and_are_told(self):
        lead = self.command("orch-g1")
        worker = self.started(self.add("work"))
        for command in (lead, worker):
            self.assertEqual(self.tools(command), SHORT)
            self.assertIn("--strict-mcp-config", command)
            self.assertIn('--mcp-config={"mcpServers":{}}', command)
            self.assertIn("/skills/NAME/SKILL.md", command[-1])
        self.assertIn("report `blocked` naming it", worker[-1])
        self.assertIn("orch add --tools", lead[-1])
        settings = json.loads((self.run_.dir / "panes" / "w1" / "settings.json").read_text())
        self.assertIn(f"Read(/{self.temp / 'claude' / 'skills'}/**)", settings["permissions"]["allow"])
        self.assertIn("mcp__easel__chart", settings["permissions"]["deny"])

    def test_a_task_is_given_more_and_keeps_it_after_a_crash(self):
        num = self.add("crash_once", "--tools", "WebSearch,Agent")
        self.until(lambda: self.status(num) == "review", "the second try reports")
        self.assertEqual(self.run_.task(num)["pane"], "w2")
        self.assertEqual(self.tools(self.command("w2")), f"{SHORT},WebSearch,Agent")
        self.cli("revise", f"T{num}", "once more", "--tools", "WebFetch")
        self.assertEqual(self.tools(self.started(num)), f"{SHORT},WebSearch,Agent,WebFetch")

    def test_full_leaves_the_cli_as_it_is(self):
        command = self.started(self.add("work", "--tools", "full"))
        self.assertIsNone(self.tools(command))
        self.assertNotIn("--strict-mcp-config", command)
        self.assertNotIn("Your tools are", command[-1])

    def test_finding_things_out_gets_the_web(self):
        command = self.started(self.add("work", "--work", "find"))
        self.assertEqual(self.tools(command), f"{SHORT},WebSearch,WebFetch")

    def test_a_check_gets_the_tools_of_what_it_checks(self):
        num = self.add("report", "--tools", "WebSearch")
        self.until(lambda: self.status(num) == "review", "it reports")
        self.cli("check", f"T{num}", "--pool", "opus")
        check = self.run_.tasks()[-1]
        self.assertEqual((check["kind"], self.run_.get(f"tools.{check['num']}")), ("attack", ["WebSearch"]))
        self.assertEqual(self.tools(self.started(check["num"])), f"{SHORT},WebSearch,WebFetch")

    def test_queued_work_is_edited_and_moved(self):
        first = self.add("work")
        num = self.add("work", "--after", f"T{first}", "--tools", "Agent")
        self.cli("edit", f"T{num}", "--tools", "WebSearch")
        self.assertEqual(self.run_.get(f"tools.{num}"), ["WebSearch"])
        self.cli("edit", f"T{num}", "--tools", "")
        self.assertIsNone(self.run_.get(f"tools.{num}"))
        self.cli("move", f"T{num}", "--pool", "sonnet", "--tools", "Skill")
        self.cli("move", f"T{num}", "--pool", "haiku", "--tools", "Agent")
        self.assertEqual(self.run_.get(f"tools.{num}"), ["Skill", "Agent"])
        self.cli("move", f"T{num}", "--pool", "haiku", "--tools", "full")
        self.assertEqual(self.run_.get(f"tools.{num}"), "full")

    def test_a_name_that_is_not_a_tool_is_refused_and_queues_nothing(self):
        brief = self.temp / "brief.md"
        brief.write_text("DO: work\nThis brief has enough words in it to pass the check for thin briefs.\n")
        said = self.cli("add", "one", "--pool", "sonnet", "--brief", str(brief), "--tools", "Bash(rm:*)")
        self.assertIn("--tools takes full", said)
        self.assertEqual(self.run_.tasks(), [])

    def test_a_bad_setting_stops_the_start(self):
        (self.temp / "config" / "cortex" / "orch.json").write_text('{"claude_tools": "few"}')
        with self.assertRaisesRegex(orch.Refused, "claude_tools"):
            orch.load_config(self.temp / "work")


if __name__ == "__main__":
    unittest.main()
