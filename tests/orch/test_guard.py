"""The emergency brake, with real processes. The shortage is pretended: a test must not cause one."""

import json
import os
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import test_engine  # noqa: I001  (puts the scripts on the path)
from test_engine import SCRIPTS, clear
import capacity
import guard
import load
import panes
import room

MB = capacity.MB
HOG = "import time; held = bytearray(b'x' * (80 << 20)); print('ready', flush=True); time.sleep(300)"


class GuardTest(unittest.TestCase):
    def setUp(self):
        self.temp = Path(tempfile.mkdtemp(prefix="orch-test-")).resolve()
        self.addCleanup(clear, self.temp)
        self.free, self.total = 4000, 0
        for name, value in ((("memory"), lambda: (self.free * MB, 4000 * MB)),):
            item = patch.object(capacity, name, value)
            item.start()
            self.addCleanup(item.stop)
        item = patch.object(guard, "stalled", lambda: self.total)
        item.start()
        self.addCleanup(item.stop)
        item = patch.object(guard, "GRACE", 0.5)
        item.start()
        self.addCleanup(item.stop)
        self.guard = guard.Guard(self.temp, 768 * MB, 384 * MB)

    def pane(self, name, agent):
        """A pane as the engine starts one, with `agent` as a shell script in the agent's place."""
        folder = self.temp / "panes" / name
        folder.mkdir(parents=True)
        (folder / "agent.sh").write_text(agent)
        (folder / "launch.sh").write_text(f"cd {folder}\nsh {folder}/agent.sh\nexit 0\n")
        env = {**os.environ, "HOG": HOG, "PY": sys.executable}
        started = subprocess.Popen([sys.executable, str(SCRIPTS / "guard.py"), "sh", str(folder / "launch.sh")], env=env, start_new_session=True)
        self.addCleanup(started.wait)
        self.addCleanup(started.kill)
        return started, folder

    def ready(self, path):
        end = time.time() + 15
        while not (path.exists() and "ready" in path.read_text()):
            self.assertLess(time.time(), end, f"{path} never got ready")
            time.sleep(0.05)

    def things(self):
        return guard.started(self.temp, guard.table())[0]

    def agent_lives(self, folder):
        return any(str(folder / "agent.sh") in row[3] for row in guard.table().values())

    def history(self):
        return [json.loads(line) for path in (self.temp / "patrol" / "load").glob("*.jsonl") for line in path.read_text().splitlines()]

    def test_a_detached_program_is_stopped_and_the_agent_goes_on(self):
        """As on 25 December: the browser had left its pane, its session and its parent."""
        _, folder = self.pane("w1", 'setsid -f env -i "$PY" -c "$HOG" > hog.txt\nsleep 300\n')
        self.ready(folder / "hog.txt")
        self.assertEqual([(thing["pane"], thing["bytes"] > 80 * MB) for thing in self.things() if thing["bytes"] > MB * 50], [("w1", True)])
        self.guard.look(100)
        self.free = 300
        self.guard.look(101)
        self.assertFalse(self.guard.did)  # One look is not enough.
        self.guard.look(102)
        self.assertEqual([act["pane"] for act in self.guard.did], ["w1"])
        self.assertIn("300 MB", self.guard.did[0]["why"])
        time.sleep(0.1)
        self.assertFalse([thing for thing in self.things() if thing["bytes"] > MB * 50])
        self.assertTrue(self.agent_lives(folder))
        self.assertEqual(self.history()[-1]["stopped"][0], "w1")

    def test_a_program_that_ignores_the_request_is_killed_and_the_largest_goes_first(self):
        _, small = self.pane("w1", '"$PY" -c "$HOG" > hog.txt &\nsleep 300\n')
        _, big = self.pane("w2", '"$PY" -c "import signal; signal.signal(signal.SIGTERM, signal.SIG_IGN); $(echo "$HOG" | sed "s/80/140/")" > hog.txt &\nsleep 300\n')
        self.ready(small / "hog.txt")
        self.ready(big / "hog.txt")
        self.free = 100
        self.guard.look(100)
        self.guard.look(101)
        self.guard.look(102)  # Too soon for another.
        time.sleep(0.1)
        self.assertEqual([act["pane"] for act in self.guard.did], ["w2"])
        self.assertEqual([thing["pane"] for thing in self.things() if thing["bytes"] > MB * 50], ["w1"])
        self.assertTrue(self.agent_lives(small) and self.agent_lives(big))

    def test_an_agent_is_never_stopped_however_large(self):
        """Some installs start the real agent from a wrapper, so its child of the same name counts as the agent."""
        folder = self.temp / "bin"
        folder.mkdir()
        for name in ("codex", "codex-code-mode-host"):
            (folder / name).symlink_to(sys.executable)
        # Codex starts a helper of its own, which is as much the agent as the rest.
        _, pane = self.pane("w1", f'"{folder}/codex" -c "import subprocess, sys; subprocess.run(sys.argv[1:])" '
                                  f'"{folder}/codex-code-mode-host" -c "$HOG" > hog.txt\n')
        self.ready(pane / "hog.txt")
        self.free = 100
        self.guard.look(100)
        self.guard.look(101)
        self.assertIsNone(self.guard.did[0]["name"])
        self.guard.look(102)
        self.assertEqual(len(self.guard.did), 1)
        self.assertTrue(self.agent_lives(pane))

    # -- found by the review of 25 December, before anything was installed
    def test_having_the_script_among_its_arguments_makes_nobody_a_pane(self):
        """An editor with our file open, and two helpers of its own."""
        _, folder = self.pane("w1", "sleep 300\n")
        code = f"import subprocess, sys; [subprocess.Popen([sys.executable, '-c', {HOG!r}]) for _ in 'ab']; import time; time.sleep(300)"
        editor = subprocess.Popen([sys.executable, "-c", code, str(folder / "launch.sh")], start_new_session=True, stdout=subprocess.PIPE, text=True)
        self.addCleanup(editor.stdout.close)
        self.addCleanup(editor.wait)
        self.addCleanup(lambda: os.killpg(editor.pid, signal.SIGKILL))
        for _ in "ab":
            self.assertEqual(editor.stdout.readline(), "ready\n")
        self.assertFalse([thing for thing in self.things() if thing["bytes"] > MB * 50])
        self.assertNotIn(editor.pid, guard.started(self.temp, guard.table())[1])

    def fake(self, rows):
        """A process table without processes: {number: (parent, MB, command)}. Number 10 is the pane."""
        (self.temp / "panes" / "w9").mkdir(parents=True, exist_ok=True)
        (self.temp / "panes" / "w9" / "launcher").write_text("10 10")
        return {pid: (parent, pid, size * MB, command.split()) for pid, (parent, size, command) in rows.items()}

    def targets(self, rows, known=None):
        return [sorted(thing["pids"]) for thing in guard.started(self.temp, self.fake(rows), known)[0]]

    def test_an_agent_behind_a_wrapper_and_its_shell_is_safe_and_its_browser_is_not(self):
        self.assertEqual(self.targets({10: (1, 1, "sh launch.sh"), 11: (10, 1, "wrapper"), 12: (11, 1, "sh -c codex"), 13: (12, 300, "codex"),
                                       14: (13, 1, "bash"), 15: (14, 400, "chrome")}), [[15]])

    def test_only_the_large_part_of_a_tool_server_is_taken(self):
        self.assertEqual(self.targets({10: (1, 1, "sh launch.sh"), 11: (10, 200, "claude"), 12: (11, 30, "node mcp.js"), 13: (12, 500, "chrome"),
                                       14: (13, 90, "chrome"), 15: (12, 20, "job")}), [[13, 14]])

    def test_another_run_below_a_worker_keeps_its_supervisor_tmux_and_agents(self):
        rows = {10: (1, 1, "sh launch.sh"), 11: (10, 200, "claude"), 20: (10, 5, "tmux new-session"),
                21: (20, 60, "python3 /x/engine/orch.py _supervise"), 22: (20, 1, "sh launch.sh"), 23: (22, 300, "claude"), 24: (23, 200, "chrome")}
        self.assertEqual(self.targets(rows)[0], [24])
        self.assertFalse({10, 11, 20, 21, 22, 23} & {pid for pids in self.targets(rows) for pid in pids})

    def test_what_outlives_its_pane_still_has_an_owner(self):
        rows, known = {10: (1, 1, "sh launch.sh"), 11: (10, 200, "agent"), 12: (10, 400, "server"), 13: (12, 9, "helper")}, {}
        self.assertEqual(self.targets(rows, known), [[12, 13]])
        left = {12: (1, 400, "server"), 13: (12, 9, "helper"), 30: (1, 900, "somebody else")}
        self.assertEqual(self.targets(left, known), [[12, 13]])
        self.assertEqual(self.targets({12: (1, 400, "server")} | {30: left[30]}, {12: (99, "w9")}), [])  # The number was used again.

    def test_finding_nothing_does_not_delay_the_next_look(self):
        self.free = 100
        for second in range(3):
            self.guard.look(100 + second)
        self.assertEqual([act["name"] for act in self.guard.did], [None])
        _, folder = self.pane("w1", '"$PY" -c "$HOG" > hog.txt &\nsleep 300\n')
        self.ready(folder / "hog.txt")
        self.guard.look(103)
        self.assertEqual([act.get("pane") for act in self.guard.did], [None, "w1"])

    def test_a_history_that_cannot_be_written_does_not_stop_the_brake(self):
        _, folder = self.pane("w1", '"$PY" -c "$HOG" > hog.txt &\nsleep 300\n')
        self.ready(folder / "hog.txt")
        self.free = 100
        with patch.object(self.guard, "note", side_effect=OSError("disk full")):
            self.guard.look(100)
            self.guard.look(101)
        self.assertEqual([act["pane"] for act in self.guard.did], ["w1"])
        self.assertFalse([thing for thing in self.things() if thing["bytes"] > MB * 50])

    def test_what_had_ended_by_itself_is_not_reported_as_stopped(self):
        self.free = 100
        gone = {"pane": "w1", "name": "x", "bytes": 100 * MB, "pids": {2 ** 22 + 1: 5}}
        with patch.object(guard, "started", lambda *_: ([gone], set())):
            self.guard.look(100)
            self.guard.look(101)
        self.assertFalse(self.guard.did)

    def test_standing_still_counts_even_when_memory_looks_free(self):
        for second in range(4):
            self.guard.look(100 + second)
        self.assertFalse(self.guard.did)
        for second in range(4, 9):
            self.total += 600_000  # 60% of each second.
            self.guard.look(100 + second)
        self.assertIn("waiting for memory", self.guard.did[0]["why"])

    def test_history_is_sparse_when_calm_and_dense_when_not(self):
        for second in range(20):
            self.guard.look(100 + second)
        self.assertEqual(len(self.history()), 2)
        self.free = 700
        for second in range(20, 25):
            self.guard.look(100 + second)
        self.assertEqual(len(self.history()), 7)
        self.assertFalse(self.guard.did)

    def test_history_holds_program_names_and_no_arguments(self):
        self.assertEqual(guard.name_of(["/usr/bin/curl", "-H", "token abc"]), "curl")
        self.assertEqual(guard.name_of(["/usr/bin/python3", "/srv/app/serve.py", "--key=abc"]), "serve.py")
        self.assertEqual(guard.name_of(["python3", "-c", "secret/words here"]), "python3")
        self.assertEqual(guard.name_of(["/opt/x/chrome-headless-shell --type=renderer --token=/abc"]), "chrome-headless-shell")
        self.assertEqual(guard.name_of([""]), "?")

    def test_a_reused_process_number_is_left_alone(self):
        other = subprocess.Popen(["sleep", "300"])
        self.addCleanup(other.wait)
        self.addCleanup(other.kill)
        self.assertFalse(guard.end({"pids": {other.pid: 1}}, signal.SIGKILL))
        self.assertIsNone(other.poll())


class HeavyTests(unittest.TestCase):
    def test_what_counts_as_starting_something_heavy(self):
        for command in ("npx playwright test", "cd web && npm run build", "rtk npm ci", "/opt/x/chrome --headless", "docker compose up -d",
                        "timeout 60 cargo test", "./t3iso ls\nchromium --version", "FOO=1 npm test", "npm  test", "npx --yes playwright test",
                        "bash -c 'npm test'", "(npm test)", "true; t3 serve --port 1", "bash scripts/full-suite.sh", "npm --prefix web test",
                        "HS=/x/chrome-headless-shell; setsid -f \"$HS\"", "setsid -f sh -c 'exec \"$1\"' sh /x/chrome", "npm test 'open"):
            self.assertTrue(room.heavy(command), command)
        for command in ("grep -rn chrome src", "git log --grep=playwright", "cat npm-test.log", "ls chrome/", "python3 -m unittest tests.x",
                        "echo 'docker is off'", "sed -n 1p docs/chromium.md", "grep /usr/bin/chrome notes", "ls /opt/chrome",
                        "echo 'a; docker run'", "git commit -m 'fix; npm test later'", "cat > x <<'E'\nnpm test\nE\nls", "npm ls", "docker ps", "", "a 'b"):
            self.assertEqual(room.heavy(command), "", command)


class LoadTests(unittest.TestCase):
    def test_it_shows_the_low_point_who_had_it_and_the_silence_after(self):
        with tempfile.TemporaryDirectory() as name:
            run = Path(name) / "job"
            (run / "patrol" / "load").mkdir(parents=True)
            row = {"stall": 0, "ours_mb": 900, "things": [["w1", "chrome", 500]], "others": [["t3", 450], ["sh", 2]]}
            lines = [{**row, "at": 10_000 + step * 10, "free_mb": 900 - step} for step in range(5)] + [
                {**row, "at": 13_000, "free_mb": 2000, "stopped": ["w1", "chrome", 500]}]
            (run / "patrol" / "load" / "1970-01-01.jsonl").write_text("\n".join(map(json.dumps, lines)) + '\n{"at": 13')
            (run / "patrol" / "1970-01-01.jsonl").write_text('{"at":"1970-01-01T02:46:00+0000","free_mb":1500,"pressure":{"memory":3}}\n')
            os.utime(run / "patrol" / "load" / "1970-01-01.jsonl", (13_000, 13_000))
            os.utime(run / "patrol" / "1970-01-01.jsonl", (13_000, 13_000))
            text = load.report([run], 24, now=14_000)
        for part in ("7 readings", "least free memory: 896 MB", "w1 chrome 500 MB", "not ours: t3 450 MB", "stopped by the brake: 1", "stood still"):
            self.assertIn(part, text)
        self.assertNotIn("sh 2", text)

    def test_nothing_recorded_is_said(self):
        self.assertIn("Nothing was recorded", load.report([], 1))


class ReportTests(test_engine.MailTests.__base__):
    def test_worker_and_lead_hear_what_was_stopped(self):
        num = self.add("idle")
        self.until(lambda: self.run_.task(num)["progress"], "it works")
        self.watch.guard.did.append({"why": "only 300 MB was free", "pane": "w1", "name": "chrome", "bytes": 400 * MB})
        self.watch.tick()
        mail = {row["dest"]: row["body"] for row in self.run_.rows("SELECT dest, body FROM messages")}
        self.assertIn("chrome (400 MB), which you had started", mail[f"T{num}"])
        self.assertIn("started by w1, was stopped", mail["orch"])
        self.assertEqual(self.status(num), "running")

    def test_from_the_shortage_to_the_message_with_the_thread_running(self):
        num = self.add("hog")
        find = lambda: [thing for thing in guard.started(self.run_.dir, guard.table())[0] if thing["bytes"] > 50 * MB]  # noqa: E731
        self.until(find, "the worker's program is up")
        self.watch.guard = guard.Guard(self.run_.dir, 768 * MB, 384 * MB)
        self.addCleanup(self.watch.guard.stop)
        with patch.object(capacity, "memory", lambda: (300 * MB, 4000 * MB)):
            self.watch.guard.start()
            self.until(lambda: self.run_.rows("SELECT id FROM messages WHERE dest=?", f"T{num}"), "the worker is told")
        self.assertFalse(find())
        self.assertEqual((self.status(num), self.run_.pane("w1")["status"]), ("running", "busy"))
        self.assertIn("brake: stopped", (self.run_.dir / "log.md").read_text())
        self.watch.guard.stop()
        self.assertFalse(self.watch.guard.is_alive())

    # -- setting memory aside
    def worker(self):
        num = self.add("idle")
        self.until(lambda: self.run_.task(num)["progress"], "it works")
        self.run_.set_task(num, waiting="a build", due=time.time() + 900)  # So nobody chases the fake for a report.
        return self.run_.task(num)["pane"]

    def bash(self, pane, command):
        """Through the hook exactly as Claude is told to run it."""
        hooks = json.loads((self.run_.dir / "panes" / pane / "settings.json").read_text())["hooks"]["PreToolUse"]
        hook = next(row["hooks"][0]["command"] for row in hooks if row["matcher"] == "Bash")
        done = subprocess.run(hook, shell=True, text=True, capture_output=True, env={
            **os.environ, "CORTEX_ORCH_RUN": str(self.run_.dir), "CORTEX_ORCH_PANE": pane},
            input=json.dumps({"hook_event_name": "PreToolUse", "tool_name": "Bash", "tool_input": {"command": command}}))
        self.assertEqual((done.returncode, done.stderr), (0, ""))
        return done.stdout

    def test_something_heavy_needs_memory_set_aside_first(self):
        first, second = self.worker(), self.worker()
        browser = "HS=~/.cache/x/chrome-headless-shell; setsid -f sh -c 'exec \"$1\"' sh \"$HS\""
        self.assertIn("orch room 700", self.bash(first, browser))
        self.assertEqual(self.bash(first, "ls -la && git status"), "")
        self.run_.config["memory"]["reserve_mb"] = 0
        with patch.object(capacity, "memory", lambda: (1000 * MB, 4000 * MB)):
            self.assertIn("set aside", self.cli("room", "700", "headless", "browser", pane=first))
            self.assertEqual(self.bash(first, browser), "")
            self.assertIn("orch room", self.bash(second, browser))
            self.assertIn(f"MB can be given now ({first} holds 700 MB", self.cli("room", "700", "a build", pane=second))
            self.assertIn("never fits", self.cli("room", "9000", "a build", pane=second))
            self.watch.measured = 0
            self.watch.tick()
            self.assertIn("set aside: 700 MB", self.cli("capacity"))
            self.cli("room", "--done", pane=first)
            self.assertIn("is set aside", self.cli("room", "700", "a build", pane=second))
        self.assertIn("orch room", self.bash(first, browser))

    def test_a_reservation_ends_with_its_time_or_its_task(self):
        pane = self.worker()
        self.cli("room", "1", "a build", pane=pane)
        self.assertTrue(room.has(self.run_, pane))
        with patch.object(room.time, "time", lambda now=time.time() + 3601: now):
            self.assertNotIn(pane, str(room.holders()))
        self.cli("room", "1", "a build", pane=pane)
        self.assertTrue(room.has(self.run_, pane))
        self.run_.set_pane(pane, status="reaped")
        self.assertFalse(room.has(self.run_, pane))

    def test_amounts_and_times_must_make_sense(self):
        pane = self.worker()
        for words in (("room", "0", "x"), ("room", "700"), ("room", "700", "x", "--time", "0m"), ("room", "700", "x", "--time", "3h")):
            self.assertIn("Say how many MB", self.cli(*words, pane=pane))
        self.assertFalse(room.has(self.run_, pane))

    def test_two_runs_share_one_machine(self):
        pane = self.worker()
        with patch.object(capacity, "memory", lambda: (1000 * MB, 4000 * MB)):
            self.assertIn("is set aside", self.cli("room", "700", "a build", pane=pane))
            self.assertGreater(room.unused(room.holders()) // MB, 600)  # Less what its pane runs just now.
            other = room.home() / "other"  # A second run with the same state, so its pane counts as live.
            test_engine.shutil.copytree(self.run_.dir, other)
            other_run = test_engine.orch.Run(other)
            self.addCleanup(other_run.db.close)
            other_run.config["memory"]["reserve_mb"] = 0
            self.assertIn("can be given now", room.ask(other_run, other_run.pane(pane), 700, "a build", 60))

    def test_a_pane_that_just_started_counts(self):
        first, second = self.worker(), self.worker()
        self.run_.config["memory"].update(reserve_mb=0, pane_mb=400)
        self.run_.set_pane(second, started=time.time())
        self.run_.set_pane("orch-g1", started=0)
        with patch.object(capacity, "memory", lambda: (1000 * MB, 4000 * MB)):
            self.assertIn("600 MB can be given", room.ask(self.run_, self.run_.pane(first), 700, "a build", 60))

    # -- after the machine went down
    def outer(self):
        self.run_.set("heartbeat", time.time() - 1000)
        return self.cli("_patrol", pane="")

    def cut(self):
        subprocess.run(["tmux", "-L", self.socket, "kill-server"], capture_output=True)

    def test_a_run_comes_back_once_and_then_waits_for_the_user(self):
        self.cut()
        self.assertIn("session rebuilt", self.outer())
        self.cut()
        self.assertIn("the user asked", self.outer())
        self.assertIn("stays stopped", self.run_.get("needs")["engine"])
        self.run_.set("rebuilt", [time.time() - 4000])  # Not even after the hour is over.
        self.assertEqual(self.outer(), "")
        self.assertEqual(self.run_.get("status"), "stopped")

    def test_no_answer_from_tmux_is_not_a_lost_session(self):
        with patch.object(panes, "tmux", lambda *_: (False, "tmux did not answer")):
            self.assertIn('"did": ""', self.outer())
        self.assertFalse(self.run_.get("rebuilt"))

    def test_two_patrols_do_not_rebuild_at_once(self):
        self.cut()
        with open(self.run_.dir / "rebuild.lock", "a+") as lock:
            test_engine.orch.fcntl.flock(lock, test_engine.orch.fcntl.LOCK_EX)
            self.assertIn('"did": ""', self.outer())
        self.assertIn("session rebuilt", self.outer())

    def test_without_tmux_the_user_is_told(self):
        self.cut()
        with patch.object(test_engine.orch.shutil, "which", lambda _name: None):
            self.assertIn("tmux is not installed", self.outer())
        self.assertIn("cannot go on", self.run_.get("needs")["engine"])

    def test_boot_starts_the_watcher_only_for_open_runs(self):
        with patch.object(test_engine.orch, "start_watch") as watch:
            self.assertIn(self.run_.name, self.cli("boot"))
            self.assertEqual(watch.call_count, 1)
            self.run_.set("status", "stopped")
            self.assertIn("No open runs", self.cli("boot"))
            self.assertEqual(watch.call_count, 1)

    def test_real_panes_are_found(self):
        self.assertIn("orch-g1", {Path(word).parent.name for _, _, _, words in guard.table().values() for word in words[1:2]
                                  if word.startswith(str(self.run_.dir / "panes")) and word.endswith("launch.sh")})


if __name__ == "__main__":
    unittest.main()
