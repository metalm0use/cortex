"""A command the engine holds for a worker: one wake, whatever becomes of it or of its watcher."""

import contextlib
import json
import os
import re
import shlex
import signal
import subprocess
import sys
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import test_engine
from test_engine import orch, supervisor
import guard  # test_engine put the engine scripts on the path.
import panes

# test_engine deletes its base class so it is not collected as a test.
EngineTest = test_engine.WorkerTests.__bases__[0]


def marked(token):
    """The processes of one held command, by the mark in their surroundings."""
    mark, found = f"CORTEX_HELD={token}".encode(), []
    for folder in Path("/proc").glob("[0-9]*"):
        with contextlib.suppress(OSError):
            if mark in (folder / "environ").read_bytes().split(b"\0"):
                if (folder / "stat").read_text().rsplit(")", 1)[1].split()[0] != "Z":
                    found.append(int(folder.name))
    return found


def runners(folder):
    """Runner processes started for this test folder."""
    found = []
    for entry in Path("/proc").glob("[0-9]*"):
        with contextlib.suppress(OSError):
            words = (entry / "cmdline").read_bytes().split(b"\0")
            if any(word.endswith(b"/runner.py") for word in words) and any(os.fsencode(f"{folder}/") in word for word in words):
                found.append(int(entry.name))
    return found


class HeldTest(EngineTest):
    def setUp(self):
        super().setUp()
        self.num = self.add("idle")
        self.until(lambda: self.status(self.num) == "running" and self.run_.pane("w1")["status"] == "idle", "the worker idles")

    # -- helpers
    def hold(self, command, time_="10m"):
        said = self.cli("wait", "the command", "--time", time_, "--run", command, pane="w1")
        self.assertEqual(self.code, 0, said)
        return said

    def record(self):
        return self.run_.get(f"held.{self.num}")

    def token(self):
        return Path(self.record()["base"]).name

    def log(self, record):
        return Path(record["base"] + ".log")

    def wakes(self):
        return [row["body"] for row in self.run_.rows(
            "SELECT body FROM messages WHERE dest=? AND sender='supervisor' ORDER BY id", f"T{self.num}")
            if "held" in row["body"]]

    def woken(self, what="the worker is woken", seconds=20):
        self.until(lambda: self.wakes(), what, seconds)
        for _ in range(5):
            self.watch.tick()
        self.assertEqual(len(self.wakes()), 1, self.wakes())
        self.assertIsNone(self.record())
        return self.wakes()[0]

    def forget(self):
        self.run_.db.execute("DELETE FROM messages")

    def wait_for(self, ready, what, seconds=10):
        """Without the supervisor."""
        end = time.time() + seconds
        while not ready():
            self.assertLess(time.time(), end, f"timed out waiting until {what}")
            time.sleep(0.05)

    # -- 1: how it ended
    def test_the_worker_is_woken_once_however_the_command_ends(self):
        for command, how, last in (
            ("echo all good", "exit status 0", "all good"),
            ("seq 1 40; echo it broke >&2; exit 3", "exit status 3", "it broke"),
            (r"printf 'bytes \377 here\n'; kill -TERM $$", "killed by signal 15", "bytes \ufffd here"),
        ):
            with self.subTest(command):
                self.forget()
                said = self.hold(command)
                self.assertIn("End your turn now", said)
                record = self.record()
                self.assertEqual(self.run_.task(self.num)["waiting"], "the command")
                body = self.woken()
                self.assertIn(how, body)
                self.assertIn(last, body)
                self.assertIn(str(self.log(record)), body)
                self.assertIsNone(self.run_.task(self.num)["waiting"])
        self.assertNotIn("\n20\n", self.wakes()[0])

    def test_the_whole_output_is_kept_and_only_its_end_is_sent(self):
        self.hold(f"{shlex.quote(sys.executable)} -c \"print('x' * 100000); print('the end')\"")
        record = self.record()
        body = self.woken()
        self.assertEqual(self.log(record).stat().st_size, 100000 + 1 + len("the end\n"))
        self.assertLess(len(body), 2500)
        self.assertTrue(body.endswith("the end"), body)

    def test_the_wake_reaches_the_worker_that_is_in_its_turn(self):
        self.run_.set_pane("w1", status="busy", seen=time.time())
        self.hold("echo quick")
        self.woken()
        self.assertEqual(self.run_.unread("w1"), 1)  # Taken by its turn-end hook, or rung once it is idle.
        with patch.dict(os.environ, {"CORTEX_ORCH_PANE": "w1"}), self.run_.tx():
            out = orch.on_stop(self.run_, self.run_.pane("w1"), {})
        self.assertIn("quick", out["reason"])

    def test_a_report_does_not_lose_a_result_that_is_not_yet_sent(self):
        self.hold("echo finished-first")
        base = self.record()["base"]
        self.wait_for(lambda: Path(base + ".json").exists(), "the command ends")
        said = self.cli("report", "done", "-m", "all good", pane="w1")
        self.assertIn("finished-first", said)
        self.assertEqual(self.status(self.num), "running")
        self.cli("report", "done", "-m", "all good", pane="w1")
        self.assertEqual(self.status(self.num), "review")

    # -- 2: the time limit
    def test_the_time_limit_ends_the_command_and_its_children(self):
        with patch.object(orch, "seconds", lambda _text: 2):
            self.hold("sleep 300 & setsid -f sleep 301; echo started; wait")
        token = self.token()
        self.wait_for(lambda: len(marked(token)) >= 3, "it started its children")
        body = self.woken()
        self.assertIn("time limit", body)
        self.assertIn("started", body)
        self.assertEqual(marked(token), [])

    def test_nothing_a_finished_command_started_lives_on(self):
        self.hold("setsid -f sleep 300; echo done")
        token = self.token()
        self.woken()
        self.assertEqual(marked(token), [])

    # -- 3: the watcher dies
    def test_a_killed_runner_is_reported_lost_once(self):
        self.hold("echo started; setsid -f sleep 300; sleep 300")
        record, token = self.record(), self.token()
        self.wait_for(lambda: len(marked(token)) >= 2 and runners(self.temp), "it runs")  # The shell becomes the last sleep.
        os.kill(runners(self.temp)[0], signal.SIGKILL)
        body = self.woken()
        self.assertIn("lost", body)
        self.assertIn(str(self.log(record)), body)
        self.wait_for(lambda: not marked(token), "what it left behind is stopped")

    def test_a_runner_that_never_started_is_reported_lost(self):
        with patch.object(orch.held, "detach", lambda base, handle: os.close(handle)):
            self.hold("echo never")
        self.assertIn("lost", self.woken())

    # -- 4: the pane closes
    def test_closing_the_pane_ends_the_command_without_a_supervisor(self):
        self.hold("sleep 300 & setsid -f sleep 301; wait")
        token = self.token()
        self.wait_for(lambda: len(marked(token)) >= 3, "it started its children")
        panes.kill(self.run_.pane("w1")["pane_id"])
        self.wait_for(lambda: not marked(token) and not runners(self.temp), "all of it is gone", 8)
        self.assertEqual(json.loads(Path(self.record()["base"] + ".json").read_text())["reason"], "pane gone")

    # -- 5: the brake
    def test_the_brake_sees_the_command_as_that_panes(self):
        hog = "import time; held = bytearray(b'x' * (80 << 20)); print('ready', flush=True); time.sleep(300)"
        (self.run_.dir / "held-command").write_text(f"{shlex.quote(sys.executable)} -c {shlex.quote(hog)}")
        num = self.add("hold")
        self.until(lambda: self.run_.get(f"held.{num}"), "the second worker leaves its command")
        record, pane = self.run_.get(f"held.{num}"), self.run_.task(num)["pane"]
        self.wait_for(lambda: self.log(record).exists() and "ready" in self.log(record).read_text(), "it holds its memory", 20)

        def big():
            return [thing for thing in guard.started(self.run_.dir, guard.table())[0] if thing["bytes"] > 60 << 20]

        self.wait_for(lambda: [thing["pane"] for thing in big()] == [pane], "it counts as the pane's")
        guard.Guard(self.run_.dir, 0, 0).finish(big()[0])  # As the brake would.
        self.until(lambda: not self.run_.get(f"held.{num}"), "the worker is woken")
        bodies = [row["body"] for row in self.run_.rows("SELECT body FROM messages WHERE dest=?", f"T{num}")]
        self.assertEqual(len(bodies), 1, bodies)
        self.assertRegex(bodies[0], "killed by signal|exit status 1[34]")

    # -- 6: heavy commands
    def test_a_heavy_command_needs_room(self):
        said = self.cli("wait", "the image", "--time", "10m", "--run", "docker build .", pane="w1")
        self.assertEqual(self.code, 1)
        self.assertIn("docker build can take enough memory", said)
        self.assertIsNone(self.record())
        self.assertIsNone(self.run_.task(self.num)["waiting"])
        self.cli("room", "10", "docker build", "--time", "5m", pane="w1")
        with patch.object(orch.held, "detach", lambda base, handle: os.close(handle)):  # Docker itself is not to run.
            self.hold("docker build .")

    def test_one_command_at_a_time(self):
        self.hold("sleep 300")
        first = self.token()
        said = self.cli("wait", "more", "--time", "10m", "--run", "echo two", pane="w1")
        self.assertEqual(self.code, 1)
        self.assertIn("already hold", said)
        self.assertEqual(self.token(), first)

    # -- 7: the supervisor restarts
    def test_a_supervisor_that_restarts_wakes_exactly_once(self):
        self.hold("echo survived")
        base = self.record()["base"]
        self.wait_for(lambda: Path(base + ".json").exists(), "the command ends")
        with patch.object(self.run_, "send", side_effect=RuntimeError("died here")), self.assertRaises(RuntimeError):
            self.watch.tick()
        self.assertTrue(self.record())  # Nothing was half done.
        self.watch = supervisor.Supervisor(self.run_)
        self.assertIn("survived", self.woken())
        self.watch = supervisor.Supervisor(self.run_)
        for _ in range(3):
            self.watch.tick()
        self.assertEqual(len(self.wakes()), 1)

    # -- 8: Codex
    def test_a_codex_worker_keeps_the_command_in_the_foreground(self):
        (self.run_.dir / "held-command").write_text("sleep 4; echo from-codex")
        num = self.add("hold", pool="sol")
        self.until(lambda: self.run_.get(f"held.{num}"), "the Codex worker leaves its command")
        pane = self.run_.task(num)["pane"]
        out = self.run_.dir / "panes" / pane / "held.txt"
        self.assertIn("Leave this running, do not poll it, end your turn", out.read_text())
        self.assertEqual(runners(self.temp), [])  # `orch wait` itself is the runner.
        record = self.run_.get(f"held.{num}")
        self.assertTrue(orch.runner.locked(Path(record["base"])))
        self.until(lambda: not self.run_.get(f"held.{num}"), "it is woken")
        for _ in range(5):
            self.watch.tick()
        bodies = [row["body"] for row in self.run_.rows("SELECT body FROM messages WHERE dest=?", f"T{num}")]
        self.assertEqual(len(bodies), 1, bodies)
        self.assertIn("from-codex", bodies[0])
        self.assertIn("exit status 0", bodies[0])

    # -- 8b: nothing lost between the command, the report and the hooks
    def reports(self):
        return [row["body"] for row in self.run_.rows("SELECT body FROM messages WHERE dest='orch'")
                if row["body"].startswith(f"T{self.num} ")]

    def test_a_command_that_ends_while_its_worker_reports_is_told_as_it_ended(self):
        gate = self.temp / "gate"
        self.hold(f"while test ! -e {gate}; do sleep .05; done; exit 17")
        base = self.record()["base"]
        record = supervisor.files.record

        def during(*args):
            gate.touch()
            self.wait_for(lambda: Path(base + ".json").exists(), "the command ends")
            return record(*args)

        with patch.object(supervisor.files, "record", during):
            said = self.cli("report", "done", "-m", "all good", pane="w1")
        self.assertIn("exit status 17", said)
        self.assertNotIn("still running", said)
        self.assertIn("exit status 17", self.reports()[0])
        self.assertIn(base + ".log", self.reports()[0])
        self.assertNotIn("still running", self.reports()[0])

    def test_a_result_lost_with_a_hooks_output_reaches_the_lead_with_the_report(self):
        self.run_.set_pane("w1", status="busy", seen=time.time())
        self.hold("exit 23")
        base = self.record()["base"]
        self.wait_for(lambda: Path(base + ".json").exists(), "the command ends")
        orch.held.look(self.run_, time.time(), 600)
        with patch.dict(os.environ, {"CORTEX_ORCH_PANE": "w1"}), self.run_.tx():
            out = orch.on_stop(self.run_, self.run_.pane("w1"), {})  # And this answer is never seen.
        self.assertIn("exit status 23", out["reason"])
        said = self.cli("report", "done", "-m", "all good", pane="w1")
        self.assertIn("Report filed", said)
        self.assertIn("never have seen", self.reports()[0])
        self.assertIn("exit status 23", self.reports()[0])
        self.assertIn(base + ".log", self.reports()[0])

    def test_a_result_the_worker_had_is_not_told_again(self):
        self.hold("exit 23")
        self.woken()
        self.until(lambda: "exit status 23" in self.heard("w1") and self.run_.pane("w1")["status"] == "idle",
                   "the worker hears it")
        self.assertIn("Report filed", self.cli("report", "done", "-m", "all good", pane="w1"))
        self.assertNotIn("never have seen", self.reports()[0])

    # -- 8c: the stop is written after the commit
    def test_a_stop_that_is_rolled_back_leaves_the_command_running(self):
        self.hold("sleep 300")
        token, base = self.token(), self.record()["base"]
        self.wait_for(lambda: marked(token), "it runs")
        with contextlib.suppress(RuntimeError), self.run_.tx():
            orch.held.end(self.run_, self.num)
            raise RuntimeError("abort")
        self.assertTrue(self.record())
        self.assertFalse(Path(base + ".stop").exists())
        with patch.object(self.run_, "after", lambda act: None), self.run_.tx():  # Dies right after committing.
            orch.held.end(self.run_, self.num)
        self.assertFalse(Path(base + ".stop").exists())
        orch.held.look(self.run_, time.time(), 600)
        self.wait_for(lambda: not marked(token), "the next pass stops it")

    def test_a_stop_that_came_first_means_the_command_never_starts(self):
        base, made = self.temp / "early", self.temp / "made"
        orch.runner.ask_to_stop(base)
        reap = orch.runner.reap

        def slow(*args):
            time.sleep(0.2)
            return reap(*args)

        with patch.object(orch.runner, "reap", slow):
            found = orch.runner.hold(f"touch {made}", base, 60, orch.runner.watching(base, None))
        self.assertEqual(found["reason"], "stopped")
        self.assertFalse(made.exists())

    def test_a_watcher_that_fails_ends_its_command(self):
        base = self.temp / "failing"
        asked = []

        def stop():
            asked.append(1)
            if len(asked) > 3:
                raise RuntimeError("broken")
            return ""

        with self.assertRaises(RuntimeError):
            orch.runner.hold("sleep 300", base, 60, stop)
        self.wait_for(lambda: not marked("failing"), "the command is ended")

    # -- 9: the worker goes
    def test_the_next_worker_is_told_when_the_pane_dies(self):
        self.hold("sleep 300")
        token = self.token()
        self.wait_for(lambda: marked(token), "it runs")
        first = self.run_.pane("w1")
        panes.kill(first["pane_id"])
        self.until(lambda: self.run_.task(self.num)["pane"] not in (None, "w1") and self.status(self.num) == "running", "a new worker")
        new = self.run_.task(self.num)["pane"]
        self.until(lambda: "held for the worker before you" in self.heard(new) or "did not finish" in self.heard(new),
                   "the new worker hears of it")
        self.assertEqual(len(self.wakes()), 1, self.wakes())
        self.assertEqual(marked(token), [])

    def test_a_report_stops_the_command_and_says_so(self):
        for outcome, told in (("parked", 1), ("done", 0)):
            with self.subTest(outcome):
                if outcome == "done":
                    self.num = self.add("idle")
                    self.until(lambda: self.status(self.num) == "running", "the next worker starts")
                    self.until(lambda: self.run_.pane(self.run_.task(self.num)["pane"])["status"] == "idle", "it idles")
                pane = self.run_.task(self.num)["pane"]
                said = self.cli("wait", "the command", "--time", "10m", "--run", "sleep 300", pane=pane)
                self.assertEqual(self.code, 0, said)
                token = self.token()
                self.wait_for(lambda: marked(token), "it runs")
                handoff = self.temp / "handoff.md"
                handoff.write_text("half done\n")
                args = ("--until", "2h", "--file", str(handoff)) if outcome == "parked" else ()
                said = self.cli("report", outcome, "-m", "so far", *args, pane=pane)
                self.assertIn("still running and is stopped", said)
                self.assertIsNone(self.record())
                self.wait_for(lambda: not marked(token), "it is stopped")
                self.assertEqual(len(self.wakes()), told, self.wakes())

    def test_a_cancel_stops_the_command(self):
        self.hold("sleep 300")
        token = self.token()
        self.wait_for(lambda: marked(token), "it runs")
        self.cli("cancel", f"T{self.num}")
        self.until(lambda: not self.record() and not marked(token), "it is stopped")
        self.assertEqual(self.wakes(), [])

    def test_progress_leaves_the_command_running(self):
        self.hold("sleep 2; echo after-progress")
        self.cli("progress", "reading meanwhile", "--next", "5m", pane="w1")
        self.assertEqual(self.run_.task(self.num)["waiting"], "the command")
        self.assertIn("after-progress", self.woken())

    def test_the_plain_wait_ring_is_left_to_the_command(self):
        self.hold("sleep 300")
        self.run_.set_task(self.num, due=time.time() - 1)
        self.watch.tick()
        self.assertEqual(self.run_.task(self.num)["waiting"], "the command")
        self.assertNotIn("The wait is over", self.heard("w1"))

    # -- 10: no false "no progress"
    def quiet_for_long(self):
        self.run_.set_pane("w1", status="busy", seen=time.time() - supervisor.QUIET_WARNING - 60, warned=0)

    def warnings(self):
        return [row["body"] for row in self.run_.rows("SELECT body FROM messages WHERE dest='orch'")
                if "no progress" in row["body"]]

    def test_the_end_of_a_long_wait_rings_the_worker_and_not_the_lead(self):
        self.cli("wait", "the build", "--time", "10m", pane="w1")
        self.quiet_for_long()
        self.run_.set_task(self.num, due=time.time() - 1)
        with patch.object(supervisor.panes, "ring", return_value="rang") as ring:
            self.watch.tick()
            self.watch.tick()
        self.assertTrue(any("The wait is over" in call.args[1] for call in ring.call_args_list))
        self.assertEqual(self.warnings(), [])

    def test_the_wake_of_a_long_command_is_no_silence_either(self):
        self.hold("echo slow")
        base = self.record()["base"]
        self.wait_for(lambda: Path(base + ".json").exists(), "the command ends")
        self.quiet_for_long()
        with patch.object(supervisor.panes, "ring", return_value="rang"):
            self.watch.tick()
            self.watch.tick()
        self.assertEqual(len(self.wakes()), 1)
        self.assertEqual(self.warnings(), [])


del EngineTest

if __name__ == "__main__":  # Run directly, it must not look like a pass while running nothing.
    unittest.main()
