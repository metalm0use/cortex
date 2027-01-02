"""Which run a command acts on. Private run folders only: no tmux, no agents."""

import contextlib
import io
import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

SKILL = Path(__file__).resolve().parents[2] / "skills" / "harness" / "panoptes"
sys.path.insert(0, str(SKILL / "scripts"))

import debate  # noqa: E402
import orch  # noqa: E402
import panes  # noqa: E402
from store import Run  # noqa: E402

BRIEF = "Say what, where, the limits and what done means, in enough words to pass."


class RoutingTests(unittest.TestCase):
    def setUp(self):
        self.temp = Path(tempfile.mkdtemp(prefix="orch route ")).resolve()  # The space tests quoting.
        self.addCleanup(shutil.rmtree, self.temp, True)
        env = {key: value for key, value in os.environ.items() if not key.startswith("CORTEX_ORCH")}
        env["CORTEX_ORCH_HOME"] = str(self.temp / "runs")
        for item in (patch.dict(os.environ, env, clear=True),
                     patch.object(panes, "tmux", lambda *_args: (True, "")),
                     patch.object(panes, "session_exists", lambda _run: False)):
            item.start()
            self.addCleanup(item.stop)
        self.addCleanup(os.chdir, os.getcwd())
        self.work, self.child, self.other = self.temp / "b", self.temp / "b" / "child", self.temp / "c"
        for folder in (self.child, self.other, self.work / "src"):
            folder.mkdir(parents=True, exist_ok=True)
        (self.temp / "plan.md").write_text("plan")
        (self.temp / "brief.md").write_text(BRIEF)

    # -- helpers
    def make(self, name, cwd, status="active"):
        path = self.temp / "runs" / name
        path.mkdir(parents=True)
        config = json.loads((SKILL / "assets" / "pools.json").read_text(encoding="utf-8"))
        config.update(goal=name, cwd=str(cwd), session=f"orch-{name}", cap=2)
        for pool in config["pools"].values():
            pool.setdefault("max", 2)
        (path / "run.json").write_text(json.dumps(config))
        shim = path / "bin" / "orch"
        shim.parent.mkdir()
        shim.write_text(f"#!/bin/sh\nexport CORTEX_ORCH_RUN={shlex.quote(str(path))}\n"
                        f"exec {shlex.quote(sys.executable)} {shlex.quote(str(SKILL / 'scripts' / 'orch.py'))} \"$@\"\n")
        shim.chmod(0o755)
        run = Run(path)
        run.set("status", status)
        return run

    def cli(self, folder, *args):
        os.chdir(folder)
        out, err = io.StringIO(), io.StringIO()
        with patch.object(sys, "argv", ["orch", *args]):
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                self.code = orch.main()
        return out.getvalue() + err.getvalue()

    def command(self, run, *args):
        return shlex.join([str(run.dir / "bin" / "orch"), *args])

    def state(self, run):
        return {table: run.rows(f"SELECT * FROM {table}") for table in ("kv", "tasks", "messages", "debates", "events")}

    def writes(self):
        plan = str(self.temp / "plan.md")
        return (("say", "private"), ("stop",), ("resume",), ("check", plan), ("debate", plan),
                ("add", "title", "--pool", "sonnet", "--brief", str(self.temp / "brief.md")))

    def assert_refused(self, folder, args, *untouched):
        before = [self.state(run) for run in untouched]
        said = self.cli(folder, *args)
        self.assertEqual(self.code, 1, f"{args}: {said}")
        self.assertEqual([self.state(run) for run in untouched], before, f"{args} wrote: {said}")
        return said

    # -- no run for this folder
    def test_an_unrelated_folder_changes_nothing(self):
        for status in ("active", "stopped", "finished"):
            run = self.make(status, self.work, status)
            for args in self.writes():
                with self.subTest(status=status, command=args[0]):
                    said = self.assert_refused(self.other, args, run)
                    takes = {"active": args[0] != "nothing", "stopped": args[0] in ("say", "resume", "add"),
                             "finished": False}[status]
                    self.assertEqual(self.command(run, *args) in said, takes, said)
                    if not takes and args[0] in ("check", "debate"):
                        self.assertIn("cortex orch start", said)
            shutil.rmtree(run.dir)

    def test_the_printed_command_works(self):
        run = self.make("live", self.work)
        said = self.cli(self.other, "say", "it's $HOME")
        line = next(line.strip() for line in said.splitlines() if "bin/orch" in line)
        done = subprocess.run(["sh", "-c", line], capture_output=True, text=True, cwd=self.other)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertEqual([row["body"] for row in run.rows("SELECT body FROM messages")], ["it's $HOME"])

    # -- nested projects
    def test_a_stopped_child_never_writes_to_its_parent(self):
        parent, child = self.make("parent", self.work), self.make("child", self.child, "stopped")
        for args in (("say", "private"), ("stop",), ("check", str(self.temp / "plan.md"))):
            self.assert_refused(self.child, args, parent, child)

    def test_a_stopped_child_can_be_resumed_and_decided(self):
        parent, child = self.make("parent", self.work), self.make("child", self.child, "stopped")
        child.need("D1", "The judges split")
        before = self.state(parent)
        self.assertIn("D1 is settled", self.cli(self.child, "decide", "D1", "it stands"))
        self.assertIn("resumed child", self.cli(self.child, "resume"))
        self.assertEqual(self.state(parent), before)

    def test_the_closest_project_wins(self):
        parent, child = self.make("parent", self.work), self.make("child", self.child)
        before = self.state(parent)
        self.assertIn("in child", self.cli(self.child, "say", "hi"))
        self.assertIn("in parent", self.cli(self.work / "src", "say", "hi"))
        self.assertEqual(len(parent.rows("SELECT * FROM messages")), 1)
        self.assertEqual(len(child.rows("SELECT * FROM messages")), 1)
        noted = ("spoke", "unanswered", "contacts", "relayed")  # When the user last spoke to it and through whom: "hi" in its folder did.
        self.assertEqual([row for row in self.state(parent)["kv"] if row["key"] not in noted], before["kv"])

    # -- several runs in one folder
    def test_two_open_runs_need_a_choice(self):
        one, two = self.make("one", self.work), self.make("two", self.work)
        for args in self.writes():
            said = self.assert_refused(self.work, args, one, two)
            self.assertIn("Several runs are open", said)
            for run in (one, two):
                self.assertIn(str(run.dir / "bin" / "orch"), said)

    def test_open_debate_accepts_its_own_reviewer_and_judges(self):
        run = self.make("debate", self.work)
        ident = debate.open_debate(run, None, "subject", 1)

        def answer(task, data):
            (run.task_dir(task["num"]) / "result.json").write_text(json.dumps(data))
            run.set_task(task["num"], status="review")

        def refuse(task):
            said = self.assert_refused(self.work, ("accept", f"T{task['num']}"), run)
            self.assertIn("engine", said)

        attack = run.tasks("queued")[0]
        answer(attack, {"findings": [{"id": "F1", "severity": "major", "claim": "claim", "evidence": "source"}]})
        refuse(attack)
        debate.advance(run)
        self.assertEqual(run.task(attack["num"])["status"], "accepted")
        answer(run.tasks("queued")[0], {"answers": [{"id": "F1", "position": "rebut", "reason": "no"}]})
        debate.advance(run)
        first, second = run.tasks("queued")
        answer(first, {"rulings": [{"id": "F1", "ruling": "upheld", "reason": "yes"}]})
        refuse(first)
        answer(second, {"rulings": [{"id": "F1", "ruling": "rejected", "reason": "no"}]})
        debate.advance(run)
        self.assertEqual(run.row("SELECT outcome FROM debates WHERE id=?", ident)["outcome"], "split")
        self.assertIn(f"D{ident}", run.get("needs"))

    def test_open_debate_cannot_manually_accept_a_failed_judge(self):
        run = self.make("debate", self.work)
        ident = debate.open_debate(run, None, "subject", 1)
        run.update("debates", "id", ident, stage="judge")
        num = run.add_task("judge", "brief", "opus", str(self.work), kind="judge", debate=ident, status="failed")
        said = self.assert_refused(self.work, ("accept", f"T{num}"), run)
        self.assertIn("engine", said)
        debate.advance(run)
        self.assertEqual(run.row("SELECT outcome FROM debates WHERE id=?", ident)["outcome"], "abandoned")

    def test_history_does_not_hide_the_run_that_is_meant(self):
        self.make("old", self.work, "finished")
        done = self.make("done", self.work, "finished")
        halted = self.make("halted", self.work, "stopped")
        for args in (("say", "hi"), ("stop",)):
            self.assert_refused(self.work, args, done, halted)
        done.need("D1", "The judges split")
        self.assertIn("D1 is settled", self.cli(self.work, "decide", "D1", "it stands"))
        self.assertEqual(done.get("needs"), {})
        self.assertIn("resumed halted", self.cli(self.work, "resume"))
        self.assertIn("in halted", self.cli(self.work, "say", "hi"))

    def test_a_lone_finished_run_is_still_usable(self):
        run = self.make("done", self.work, "finished")
        self.assertIn("in done", self.cli(self.work / "src", "say", "hi"))
        self.assertIn("resumed done", self.cli(self.work, "resume"))
        self.assertEqual(run.get("status"), "active")

    # -- what a refusal offers
    def test_decide_offers_only_the_runs_holding_the_debate(self):
        holder = self.make("holder", self.work, "finished")
        holder.need("D1", "The judges split")
        bystanders = [self.make(f"later{index}", self.work / "src", "stopped") for index in range(6)]
        live = self.make("live", self.child)
        said = self.assert_refused(self.other, ("decide", "D1", "ok"), holder, live, *bystanders)
        self.assertIn(self.command(holder, "decide", "D1", "ok"), said)
        self.assertEqual(said.count("bin/orch"), 1, said)
        live.need("D1", "Another split")
        said = self.assert_refused(self.other, ("decide", "D1", "ok"), holder, live)
        for run, folder in ((holder, self.work), (live, self.child)):
            line = next(line for line in said.splitlines() if self.command(run, "decide", "D1", "ok") in line)
            self.assertIn(f"# {folder} ", line)
        said = self.assert_refused(self.other, ("decide", "D9", "ok"), holder, live)
        self.assertNotIn("bin/orch", said)
        self.assertIn("D9", said)

    def test_resume_offers_the_stopped_run_beside_the_active_one(self):
        halted, live = self.make("halted", self.work, "stopped"), self.make("live", self.child)
        said = self.assert_refused(self.other, ("resume",), halted, live)
        for run in (halted, live):
            self.assertIn(self.command(run, "resume"), said)

    def test_a_cut_list_says_so(self):
        runs = [self.make(f"run{index}", self.work) for index in range(7)]
        said = self.assert_refused(self.other, ("say", "hi"), *runs)
        self.assertEqual(said.count("bin/orch"), 5, said)
        self.assertIn("2 more", said)

    def test_a_task_command_offers_only_runs_with_that_task(self):
        has, lacks = self.make("has", self.work), self.make("lacks", self.child)
        has.add_task("t", "b", "sonnet", str(self.work))
        said = self.assert_refused(self.other, ("cancel", "T1"), has, lacks)
        self.assertIn(self.command(has, "cancel", "T1"), said)
        self.assertNotIn(self.command(lacks, "cancel", "T1"), said)

    # -- odd folders and files
    def test_an_unreadable_run_is_one_line_not_a_traceback(self):
        self.make("live", self.work)
        (self.temp / "runs" / "bad").mkdir()
        (self.temp / "runs" / "bad" / "run.json").write_text("")
        said = self.cli(self.work, "say", "hi")
        self.assertEqual((self.code, len(said.splitlines())), (1, 1), said)

    def test_a_moved_project_is_found_through_its_old_path(self):
        parent = self.make("parent", self.work)
        old = self.temp / "w"
        old.mkdir()
        moved = self.make("moved", old)
        old.rename(self.work / "w")
        old.symlink_to(self.work / "w")
        self.assertIn("in moved", self.cli(old, "say", "hi"))
        self.assertEqual(parent.rows("SELECT * FROM messages"), [])
        with patch.object(panes, "session_exists", lambda _run: True):
            self.cli(old, "status")
        self.assertTrue(moved.get("revivals"))

    # -- explicit choice and read-only
    def test_a_name_or_a_binding_reaches_any_run(self):
        run = self.make("live", self.work)
        self.assertIn("in live", self.cli(self.other, "say", "hi", "--run", "live"))
        with patch.dict(os.environ, {"CORTEX_ORCH_RUN": str(run.dir)}):
            self.assertIn("in live", self.cli(self.other, "say", "hi"))
        self.assertIn("stopped live", self.cli(self.other, "stop", "live"))

    def test_status_elsewhere_restarts_nothing(self):
        run = self.make("live", self.work)
        before = self.state(run)
        with patch.object(panes, "session_exists", lambda _run: True):
            self.cli(self.other, "status")
            self.assertEqual(self.state(run), before)
            self.cli(self.work, "status")
        self.assertTrue(run.get("revivals"))

    def test_reading_works_from_anywhere(self):
        run = self.make("live", self.work)
        for args in (("status",), ("board",), ("files",), ("capacity",), ("brief",)):
            said = self.cli(self.other, *args)
            self.assertEqual(self.code, 0, f"{args}: {said}")
        self.assertEqual(run.rows("SELECT * FROM messages"), [])


if __name__ == "__main__":
    unittest.main()
