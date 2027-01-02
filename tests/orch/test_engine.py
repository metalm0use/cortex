"""The failures that matter, with real tmux panes, real hooks and a fake agent."""

import argparse
import contextlib
import fcntl
import io
import json
import os
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
import uuid
from pathlib import Path
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
SCRIPTS = HERE.parents[1] / "skills" / "harness" / "panoptes" / "scripts"
sys.path.insert(0, str(SCRIPTS))

import debate  # noqa: E402
import handover  # noqa: E402
import orch  # noqa: E402
import panes  # noqa: E402
import patrol  # noqa: E402
import supervisor  # noqa: E402
from store import find_run  # noqa: E402

UNPATCHED = orch.supervise_command
QUIET = {"cpu": 1.0, "io": 1.0, "memory": 0.0}
FAST = {"RING_AGAIN": 1, "REAP_GRACE": 2, "IDLE_NUDGE": 1, "SETTLE": 0.5, "TRUST_GRACE": 0.5}
TOO_OLD = 2 * 3600  # No test lasts this long, so its folder was left by one that was killed.


def processes_of(folder):
    """Processes started for this test folder. Linux only: elsewhere there is nothing to look in."""
    found = []
    for entry in Path("/proc").glob("[0-9]*"):
        with contextlib.suppress(OSError):
            if int(entry.name) != os.getpid() and os.fsencode(f"{folder}/") in (entry / "environ").read_bytes() + (entry / "cmdline").read_bytes():
                found.append(int(entry.name))
    return found


def clear(folder, seconds=5):
    """Remove a test folder for good: a hook that is still running would make it again."""
    end = time.time() + seconds
    while (left := processes_of(folder)) and time.time() < end:
        for pid in left:
            with contextlib.suppress(OSError):
                os.kill(pid, signal.SIGKILL)
        time.sleep(0.02)
    shutil.rmtree(folder, True)


def setUpModule():
    sockets = Path(os.environ.get("TMUX_TMPDIR", "/tmp")) / f"tmux-{os.getuid()}"
    for path in [*Path(tempfile.gettempdir()).glob("orch-test-*"), *sockets.glob("orch-test-*")]:
        with contextlib.suppress(OSError):
            if path.stat().st_uid == os.getuid() and time.time() - path.stat().st_mtime > TOO_OLD:
                clear(path) if path.is_dir() else path.unlink()


@unittest.skipUnless(shutil.which("tmux"), "tmux is not installed")
class EngineTest(unittest.TestCase):
    real_supervisor = False
    orch_pool = "opus"

    def setUp(self):
        self.temp = Path(tempfile.mkdtemp(prefix="orch-test-"))
        self.socket = f"orch-test-{uuid.uuid4().hex[:8]}"
        env = {key: value for key, value in os.environ.items() if not key.startswith("CORTEX_ORCH")}
        for mark in ("CLAUDECODE", "CODEX_THREAD_ID", "AI_AGENT"):  # Or the tests of an agent read as the user's contact.
            env.pop(mark, None)
        env.update(CORTEX_ORCH_HOME=str(self.temp / "runs"), CORTEX_ORCH_TMUX_SOCKET=self.socket,
                   CORTEX_ORCH_AGENT_CMD=shlex.join([sys.executable, str(HERE / "fake_agent.py")]),
                   XDG_CONFIG_HOME=str(self.temp / "config"), CODEX_HOME=str(self.temp / "codex"),
                   CLAUDE_CONFIG_DIR=str(self.temp / "claude"), T3CODE_HOME=str(self.temp / "t3home"))  # Never the user's own T3.
        patches = [patch.dict(os.environ, env, clear=True)]
        patches += [patch.object(supervisor, name, value) for name, value in FAST.items()]
        patches += [patch.object(supervisor.capacity, "pressure", lambda: dict(QUIET))]
        patches += [patch.object(supervisor, "MEASURE", 0)]
        patches += [patch.object(handover, "ACK_TIMEOUT", 4), patch.object(handover, "CLOSE_GRACE", 1)]
        if not self.real_supervisor:
            patches.append(patch.object(orch, "supervise_command", lambda _run: "sleep 600"))
        patches.append(patch.object(orch, "START_WAIT", 0))
        for item in patches:
            item.start()
            self.addCleanup(item.stop)
        self.addCleanup(clear, self.temp)
        self.addCleanup(self.close_tmux)
        for number in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
            self.addCleanup(signal.signal, number, signal.signal(number, self.stopped))
        (self.temp / "work").mkdir()
        # Commands find their run by folder, so stand in the project. Registered last, restored first.
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(self.temp / "work")
        # Fakes are tiny, so the machine's real memory must not decide a test.
        (self.temp / "config" / "cortex").mkdir(parents=True)
        (self.temp / "config" / "cortex" / "orch.json").write_text('{"memory": {"reserve_mb": 0, "pane_mb": 1}, "t3": "off"}')
        self.cli("start", "a goal", "--cwd", str(self.temp / "work"), "--size", "medium", "--long", "--orch", self.orch_pool)
        self.run_ = find_run()
        self.watch = supervisor.Supervisor(self.run_)
        self.until(lambda: self.orch_pane() and self.orch_pane()["status"] == "idle", "the orch starts")

    def tearDown(self):
        errors = self.run_.dir / "hook-errors.txt"
        self.assertFalse(errors.exists() and errors.read_text(), errors.read_text() if errors.exists() else "")

    # -- helpers
    def stopped(self, number, _frame):
        """unittest skips clean-up when the test run is killed, which would leave the panes running."""
        self.doCleanups()
        os._exit(128 + number)

    def close_tmux(self):
        subprocess.run(["tmux", "-L", self.socket, "kill-server"], capture_output=True)
        (Path(os.environ.get("TMUX_TMPDIR", "/tmp")) / f"tmux-{os.getuid()}" / self.socket).unlink(missing_ok=True)

    def cli(self, *args, pane=None):
        out, err = io.StringIO(), io.StringIO()
        if args[:1] == ("ask",) and "--name" not in args:  # Every question has one; a test of it gives its own.
            args = (*args, "--name", "Choice")
        with patch.dict(os.environ, {"CORTEX_ORCH_PANE": pane} if pane else {}), patch.object(sys, "argv", ["orch", *args]):
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                self.code = orch.main()
        return out.getvalue() + err.getvalue()

    def until(self, ready, what, seconds=20):
        end = time.time() + seconds
        while time.time() < end:
            if not self.real_supervisor:
                self.watch.tick()
            if ready():
                return
            time.sleep(0.1)
        self.fail(f"timed out waiting until {what}\n{supervisor.board(self.run_)}\n{self.run_.rows('SELECT kind,body FROM events')}")

    def set_usage(self, agent, found):
        """A provider's usage from now on, also in what the stand-in for Claude posts."""
        with (self.run_.dir / "usage.lock").open("w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            if agent == "claude":
                (self.run_.dir / "usage.json").write_text(json.dumps(found))
            self.run_.set(f"usage.{agent}", found)

    def orch_pane(self):
        return self.run_.pane(self.run_.get("orch"))

    def heard(self, pane):
        path = self.run_.dir / "panes" / pane / "heard.txt"
        return path.read_text() if path.exists() else ""

    def add(self, action, *extra, pool="sonnet"):
        brief = self.temp / "brief.md"
        brief.write_text(f"DO: {action}\nThis brief has enough words in it to pass the check for thin briefs.\n")
        why = ("--why", "a judgement") if pool in ("opus", "astra") else ()
        return int(self.cli("add", f"{action} task", "--pool", pool, "--brief", str(brief), *why, *extra).split()[0][1:])

    def ask(self, question, *extra, pane="orch-g1"):
        return self.cli("ask", question, "--option", "Keep: for old clients, against clutter, no limits", "--option",
                        "Drop: for a clean start, against old clients, needs a major version", "--pick", "Keep", "--why", "nobody asked",
                        "--undo", "drop it later", "--only-you", "It changes a public promise.", "--kind", "taste", *extra, pane=pane)

    def status(self, num):
        return self.run_.task(num)["status"]


class CleanUpTests(EngineTest):
    def test_a_late_writer_cannot_bring_the_folder_back(self):
        folder = self.temp / "late"
        folder.mkdir()
        late = subprocess.Popen(["sh", "-c", f"trap '' HUP TERM; while :; do mkdir -p {folder}/again; sleep 0.01; done"],
                                start_new_session=True)
        self.addCleanup(late.wait)
        self.addCleanup(late.kill)
        clear(folder)
        time.sleep(0.1)
        self.assertFalse(folder.exists())
        self.assertEqual(late.poll(), -signal.SIGKILL)

    def test_a_killed_test_run_leaves_nothing(self):
        inner = self.temp / "inner"
        inner.mkdir()
        test = subprocess.Popen([sys.executable, "-m", "unittest", "test_engine.WorkerTests.test_revision_resumes_the_same_session"],
                                cwd=HERE, env={**os.environ, "TMPDIR": str(inner), "TMUX_TMPDIR": str(inner)},
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.addCleanup(test.wait)
        self.addCleanup(test.kill)
        self.until(lambda: list(inner.glob("orch-test-*/runs/*/panes/orch-g1/heard.txt")), "the inner test has a pane")
        test.terminate()
        self.assertEqual(test.wait(20), 128 + signal.SIGTERM)
        self.assertEqual(list(inner.glob("orch-test-*")) + list(inner.glob("tmux-*/orch-test-*")), [])
        self.assertEqual(processes_of(inner), [])

    def test_only_old_leftovers_are_swept(self):
        base = self.temp / "sweep"
        for name in ("orch-test-old", "orch-test-new", "other-old"):
            (base / name).mkdir(parents=True)
        for name in ("orch-test-old", "other-old"):
            os.utime(base / name, (0, 0))
        with patch.object(tempfile, "gettempdir", lambda: str(base)), patch.dict(os.environ, TMUX_TMPDIR=str(base)):
            setUpModule()
        self.assertEqual(sorted(path.name for path in base.iterdir()), ["orch-test-new", "other-old"])


class WorkerTests(EngineTest):
    def test_report_reaches_the_orch_and_the_pane_is_reaped(self):
        num = self.add("report")
        self.until(lambda: "all good" in self.heard("orch-g1"), "the orch hears the report")
        self.until(lambda: not self.run_.panes("worker"), "the pane is reaped")
        self.assertEqual(self.status(num), "review")
        self.assertIsNotNone(self.run_.task(num)["session"])

    def test_revision_resumes_the_same_session(self):
        num = self.add("report")
        self.until(lambda: self.status(num) == "review" and not self.run_.panes("worker"), "work is reviewed")
        session = self.run_.task(num)["session"]
        self.cli("revise", f"T{num}", "add a test")
        self.until(lambda: self.run_.task(num)["pane"] == "w2", "it restarts")
        launch = (self.run_.dir / "panes" / "w2" / "launch.sh").read_text()
        self.assertIn(f"--resume {session}", launch)
        self.assertIn("feedback.md", launch)

    def test_silent_worker_is_asked_then_summarised(self):
        num = self.add("nothing")
        self.until(lambda: self.status(num) == "review", "the silent worker is written up")
        self.assertEqual(self.heard("w1").count("has no report yet"), 2)
        self.assertIn("my last words", (self.run_.task_dir(num) / "report.md").read_text())
        self.until(lambda: "stopped without a report" in self.heard("orch-g1"), "the orch is warned")

    def test_crashed_worker_resumes(self):
        num = self.add("crash_once")
        self.until(lambda: self.status(num) == "review", "it recovers")
        self.assertEqual(self.run_.task(num)["summary"], "recovered")

    def test_repeated_crashes_fail_the_task(self):
        num = self.add("crash")
        self.until(lambda: self.status(num) == "failed", "it gives up")
        self.assertEqual(self.run_.task(num)["crashes"], supervisor.MAX_CRASHES)
        self.until(lambda: f"T{num} failed" in self.heard("orch-g1"), "the orch is told")

    def test_dependencies_wait_for_acceptance(self):
        first = self.add("report")
        second = self.add("report", "--after", f"T{first}")
        self.until(lambda: self.status(first) == "review", "the first is done")
        for _ in range(3):
            self.watch.tick()
        self.assertEqual(self.status(second), "queued")
        self.cli("accept", f"T{first}")
        self.until(lambda: self.status(second) == "review", "the second runs")

    def test_worktrees_are_separate(self):
        work = self.temp / "work"
        git = ["git", "-C", str(work), "-c", "user.name=t", "-c", "user.email=t@example.invalid"]
        subprocess.run([*git, "init", "-q"], check=True)
        subprocess.run([*git, "commit", "-q", "--allow-empty", "-m", "start"], check=True)
        num = self.add("report", "--worktree")
        self.until(lambda: self.status(num) == "review", "it runs in a worktree")
        self.assertTrue(self.run_.task(num)["cwd"].endswith(f"worktrees/T{num}"))

    def test_workers_cannot_steer_the_run(self):
        num = self.add("work")
        self.until(lambda: self.run_.pane("w1"), "it starts")
        self.assertIn("Workers may only", self.cli("cancel", f"T{num}", pane="w1"))
        self.assertEqual(self.code, 1)


class CodexTests(EngineTest):
    def test_only_the_workers_own_thread_ends_its_turn(self):
        self.run_.db.execute(
            "INSERT INTO panes (name,pane_id,role,agent,status,session,started,seen) VALUES ('c1','%99','worker','codex','busy','main',0,0)")
        turn = {"type": "agent-turn-complete", "last-assistant-message": "hi"}
        self.cli("_notify", "c1", json.dumps({**turn, "thread-id": "title-thread"}))
        self.assertEqual(self.run_.pane("c1")["status"], "busy")
        self.cli("_notify", "c1", json.dumps({**turn, "thread-id": "main"}))
        self.assertEqual(self.run_.pane("c1")["status"], "idle")

    def test_usage_comes_from_the_session_file(self):
        folder = self.temp / "codex" / "sessions" / "2026"
        folder.mkdir(parents=True)
        event = {"payload": {"type": "token_count", "info": {"last_token_usage": {"total_tokens": 1234}},
                             "rate_limits": {"primary": {"used_percent": 7, "window_minutes": 300, "resets_at": 9},
                                             "secondary": {"used_percent": 8, "window_minutes": 10080, "resets_at": 10}}}}
        session = str(uuid.uuid4())
        (folder / f"rollout-x-{session}.jsonl").write_text("brief-marker\n" + json.dumps(event) + "\n")
        self.assertEqual(panes.codex_session("brief-marker", 0), session)
        tokens, usage, _ = panes.codex_usage(session)
        self.assertEqual((tokens, usage["five_hour"]["used_percentage"], usage["seven_day"]["resets_at"]), (1234, 7, 10))

    def test_folder_trust_is_read_not_assumed(self):
        work = (self.temp / "work").resolve()
        self.assertFalse(panes.codex_trusts(work))
        (self.temp / "codex").mkdir()
        (self.temp / "codex" / "config.toml").write_text(f'[projects."{work}"]\ntrust_level = "trusted"\n')
        self.assertTrue(panes.codex_trusts(work))


class LimitTests(EngineTest):
    def test_full_window_holds_new_work_until_the_reset(self):
        for agent in ("claude", "codex"):  # With room at either one, the work would go there.
            self.run_.set(f"usage.{agent}", {"five_hour": {"used_percentage": 97, "resets_at": time.time() + 3}})
        num = self.add("report")
        self.watch.tick()
        self.assertEqual(self.status(num), "queued")
        board = supervisor.board(self.run_)
        self.assertIn("nothing new before", board)
        self.assertIn("waits for claude usage, resets", board)
        self.until(lambda: self.status(num) == "review", "it starts by itself after the reset")

    def test_cut_off_turn_is_continued(self):
        num = self.add("limit")
        self.until(lambda: (self.run_.pane("w1") or {}).get("status") == "stalled", "it stalls")
        self.assertGreater(self.run_.pane("w1")["retry_at"], time.time() + 60)
        self.run_.set_pane("w1", retry_at=time.time())
        self.until(lambda: "typed: [orch] The last turn was cut off" in self.heard("w1"), "it is continued")
        self.cli("cancel", f"T{num}")


class MailTests(EngineTest):
    def test_lost_doorbell_is_rung_again(self):
        with patch.object(panes, "ring", return_value="rang"):  # Typed into the void.
            self.cli("say", "are you there")
            self.watch.tick()
        self.assertNotIn("are you there", self.heard("orch-g1"))
        self.until(lambda: "are you there" in self.heard("orch-g1"), "the second bell gets through")

    def test_never_types_over_the_user(self):
        pane = self.orch_pane()["pane_id"]
        panes.tmux("send-keys", "-t", pane, "-l", "half a thought")
        time.sleep(0.3)
        self.cli("say", "later")
        for _ in range(15):
            self.watch.tick()
            time.sleep(0.1)
        self.assertNotIn("typed:", self.heard("orch-g1"))
        self.assertEqual(self.run_.unread("orch"), 1)
        panes.tmux("send-keys", "-t", pane, "Enter")
        self.until(lambda: "later" in self.heard("orch-g1"), "mail arrives with the user's own prompt")

    def test_never_answers_a_dialog(self):
        (self.run_.dir / "dialog-orch-g1").touch()
        panes.tmux("send-keys", "-t", self.orch_pane()["pane_id"], "x", "Enter")
        self.until(lambda: "typed: x" in self.heard("orch-g1"), "the dialog opens")
        self.until(lambda: self.orch_pane()["status"] == "idle", "that turn ends")
        self.until(lambda: any("enter to confirm" in line for line in panes.capture(self.orch_pane()["pane_id"])),
                   "the dialog is on screen")
        self.cli("say", "hello")
        for _ in range(15):
            self.watch.tick()
            time.sleep(0.1)
        self.assertEqual(self.heard("orch-g1").count("typed:"), 1)
        self.assertEqual(self.run_.unread("orch"), 1)


    def test_a_long_busy_turn_is_not_spammed(self):
        """The prompt box stays on screen while a CLI works, so only its own words count."""
        self.run_.set_pane("orch-g1", status="busy", seen=0)
        self.cli("say", "no hurry")
        with patch.object(panes, "ring", return_value="rang") as ring:
            with patch.object(panes, "working", return_value=True):
                self.watch.tick()
            ring.assert_not_called()
            self.watch.tick()  # Not working after all: the turn was interrupted.
            ring.assert_called_once()

    def test_handled_reports_are_not_news(self):
        num = self.add("report")
        with patch.object(supervisor.Supervisor, "deliver"):
            self.until(lambda: self.status(num) == "review", "it reports")
            self.assertEqual(self.run_.unread("orch"), 1)
            self.cli("accept", f"T{num}")
        self.assertEqual(self.run_.unread("orch"), 0)


class OrchTests(EngineTest):
    handoff = "The state is on disk. " * 12

    def rotate(self):
        path = self.temp / "handoff.md"
        path.write_text(self.handoff)
        return self.cli("rotate", "--handoff", str(path), pane=self.run_.get("orch"))

    def test_rotation_keeps_workers_and_mail(self):
        num = self.add("work")
        self.until(lambda: self.run_.pane("w1") and self.run_.pane("w1")["pane_id"], "a worker is busy")
        self.rotate()
        self.cli("say", "sent during the change")
        self.until(lambda: self.run_.get("orch") == "orch-g2", "the successor takes over")
        self.until(lambda: "sent during the change" in self.heard("orch-g2"), "it gets the mail")
        self.assertNotIn("sent during the change", self.heard("orch-g1"))
        self.assertEqual(self.status(num), "running")
        self.assertIn("replaced by a newer orch", self.cli("accept", f"T{num}", pane="orch-g1"))
        self.until(lambda: self.run_.pane("orch-g1")["status"] == "retired", "the new one closes the old one")

    def test_silent_successor_is_rolled_back(self):
        (self.run_.dir / "no-ack").touch()
        self.rotate()
        self.until(lambda: "Rotation failed" in self.heard("orch-g1"), "the old orch keeps the job")
        self.assertEqual(self.run_.get("orch"), "orch-g1")
        self.assertEqual(self.run_.pane("orch-g2")["status"], "dead")

    def test_full_context_asks_for_rotation_unless_pinned(self):
        (self.run_.dir / "tokens").write_text("330000")
        self.cli("say", "one")
        self.until(lambda: "one" in self.heard("orch-g1") and self.orch_pane()["status"] == "idle", "a pinned turn ends")
        self.assertNotIn("Rotate now", self.heard("orch-g1"))
        self.cli("pin", "--off")
        self.cli("say", "two")
        self.until(lambda: "Rotate now" in self.heard("orch-g1"), "it is told to rotate")

    def test_dead_orch_is_replaced(self):
        self.run_.set_pane("orch-g1", exit_code=1)
        panes.kill(self.orch_pane()["pane_id"])
        self.until(lambda: self.run_.get("orch") == "orch-g2" and self.orch_pane()["status"] == "idle", "a new orch starts")
        self.assertIn("orch brief", self.heard("orch-g2"))

    def test_idle_orch_is_nudged_then_the_user_is_asked(self):
        self.until(lambda: "orch" in self.run_.get("needs", {}), "the nudges run out", 30)
        self.assertEqual(self.heard("orch-g1").count("the goal is still open"), supervisor.MAX_NUDGES)

    def test_no_orch_left_after_a_failed_rotation(self):
        (self.run_.dir / "no-ack").touch()
        self.rotate()
        self.until(lambda: (self.run_.get("rotation") or {}).get("to"), "the successor starts")
        self.run_.set_pane("orch-g1", exit_code=1)
        panes.kill(self.orch_pane()["pane_id"])
        self.until(lambda: self.run_.get("orch") == "orch-g3" and self.orch_pane()["status"] == "idle", "a third takes over")

    def test_commands_find_the_right_run(self):
        other = self.temp / "other"
        other.mkdir()
        self.cli("start", "second goal", "--cwd", str(other))
        os.chdir(self.temp)  # Neither project.
        self.assertIn("No run belongs to", self.cli("say", "hi"))
        self.assertIn("Several runs are open", self.cli("status"))
        os.chdir(other)
        self.assertIn("in other-", self.cli("say", "hi"))
        self.assertIn(f"in {self.run_.name}", self.cli("say", "hi", "--run", self.run_.name))

    def test_a_lost_session_can_be_resumed(self):
        num = self.add("work")
        self.until(lambda: (self.run_.pane("w1") or {}).get("status") == "busy", "work is under way")
        session = self.run_.pane("w1")["session"]
        subprocess.run(["tmux", "-L", self.socket, "kill-server"], capture_output=True)
        self.assertIn("Interrupted", self.cli("status"))
        self.cli("resume")
        self.until(lambda: self.run_.get("orch") == "orch-g2" and self.run_.task(num)["pane"] == "w2", "all is back")
        self.assertIn(f"--resume {session}", (self.run_.dir / "panes" / "w2" / "launch.sh").read_text())

    def test_without_tmux_the_run_reads_as_interrupted_and_resume_changes_nothing(self):
        """A rebuilt container keeps the run's folder and loses the program."""
        before = self.run_.rows("SELECT * FROM panes")
        with patch.dict(os.environ, PATH=str(self.temp)):
            self.assertIn("Interrupted", self.cli("status"))
            self.assertIn("tmux is not installed", self.cli("resume"))
        self.assertEqual(self.run_.rows("SELECT * FROM panes"), before)
        self.assertEqual(self.run_.get("orch"), "orch-g1")

    def finished(self):
        self.cli("finish", "done", pane="orch-g1")
        self.assertEqual("finished", self.run_.get("status"))

    def test_a_follow_up_soon_after_the_finish_goes_to_the_same_lead(self):
        self.finished()
        self.cli("resume")
        self.until(lambda: "still lead it" in self.heard("orch-g1"), "the lead hears of it")
        self.until(lambda: self.orch_pane()["status"] == "idle", "its turn ends")
        self.assertEqual(("active", "orch-g1", None), tuple(map(self.run_.get, ("status", "orch", "want_orch"))))
        self.assertEqual(1, len(self.run_.panes("orch")))
        self.cli("finish", "done again", pane="orch-g1")
        self.assertEqual("finished", self.run_.get("status"))

    def test_a_finished_lead_that_cannot_go_on_is_replaced(self):
        self.finished()
        with patch.object(panes, "composer", return_value=None):  # A dialog, or its program gone.
            self.cli("resume")
        self.until(lambda: self.run_.get("orch") == "orch-g2", "a new lead opens")

    def test_a_finished_run_closes_later_but_gives_way_when_memory_is_short(self):
        self.watch.run.config["memory"] = {"reserve_mb": 100, "pane_mb": 100}
        mb = supervisor.capacity.MB
        for past, free, closes in ((60, 10, False), (200, 10, True), (200, 400, False), (800, 400, False), (1000, 400, True)):
            with self.subTest(past=past, free=free), patch.object(supervisor.capacity, "memory", return_value=(free * mb, 4000 * mb)):
                self.assertEqual(closes, self.watch.may_close(past))
                with patch.object(panes, "watched", return_value=True):
                    self.assertFalse(self.watch.may_close(past))

    def test_finish_refuses_open_work(self):
        self.add("work")
        self.assertIn("Still open", self.cli("finish", "done"))
        self.cli("finish", "done", "--force")
        self.assertEqual(self.run_.get("status"), "finished")


class LaneTests(EngineTest):
    def running(self, action="work", **how):
        num = self.add(action, **how)
        self.until(lambda: self.status(num) == "running" and self.run_.pane(self.run_.task(num)["pane"])["status"] != "starting", "it runs")
        return num

    def contract(self, num):
        return json.loads((self.run_.task_dir(num) / "contract.json").read_text())

    def report(self, num, text, *extra):
        path = self.run_.task_dir(num) / "r.md"
        path.write_text(text)
        return self.cli("report", "done", "-m", "ok", "--file", str(path), *extra, pane=self.run_.task(num)["pane"])

    def test_park_hands_off_closes_and_wakes(self):
        for pool in ("sonnet", "sol"):
            num = self.running("idle", pool=pool)
            with patch.object(self.watch, "chase_reports", lambda: None):
                self.cli("park", f"T{num}", "something", "else", "first")
                self.until(lambda: self.status(num) == "parked", "it parks")
            self.until(lambda: not self.run_.panes("worker"), "its pane closes")
            self.assertEqual(self.run_.owner(self.run_.task(num))[0], "supervisor")  # It has a time to return.
            self.assertIn("Still open", self.cli("finish", "done"))
            self.cli("wake", f"T{num}", "carry", "on")
            self.until(lambda: self.status(num) == "running", "it comes back")
            launch = (self.run_.dir / "panes" / self.run_.task(num)["pane"] / "launch.sh").read_text()
            self.assertIn("was paused and is on again", launch)
            said = self.run_.rows("SELECT body FROM messages WHERE dest=?", f"T{num}")
            self.assertEqual([row["body"] for row in said], ["carry on"])  # The note is task mail, so nothing can drop it.
            self.cli("cancel", f"T{num}")

    def test_a_pause_that_cannot_be_typed_arrives_as_mail(self):
        num = self.running("idle")
        self.until(lambda: self.run_.pane("w1")["status"] == "idle", "it idles")
        real = panes.ring
        with patch.object(self.watch, "chase_reports", lambda: None):
            with patch.object(panes, "ring", side_effect=lambda pane, text: "dialog" if "Pause" in text else real(pane, text)):
                self.cli("park", f"T{num}")
                self.watch.tick()
            self.until(lambda: self.status(num) == "parked", "it still hears the request")

    def test_park_ends_even_without_a_handoff(self):
        (self.run_.dir / "no-park").touch()
        num = self.running()
        self.cli("park", f"T{num}")
        self.run_.set_task(num, due=time.time() - 1)
        self.until(lambda: self.status(num) == "parked", "it is closed anyway")
        self.assertTrue(self.run_.task(num)["session"])

    def test_parked_work_wakes_by_itself(self):
        first = self.add("report")
        self.until(lambda: self.status(first) == "review", "the first is done")
        second = self.add("report", "--after", f"T{first}")
        self.cli("park", f"T{second}", "--until", f"T{first}")
        self.cli("accept", f"T{first}")
        self.until(lambda: self.status(second) == "review", "it wakes and finishes")
        third = self.add("report", "--after", f"T{second}")
        self.cli("park", f"T{third}", "--until", "1h")
        self.assertEqual(self.run_.owner(self.run_.task(third))[0], "supervisor")

    def test_parking_keeps_the_wake_rule_it_was_given(self):
        num = self.running("idle")
        with patch.object(self.watch, "chase_reports", lambda: None):
            self.cli("park", f"T{num}", "--until", "2h")
            self.until(lambda: self.status(num) == "parked", "it parks")
        self.assertGreater(self.run_.task(num)["wake"] or 0, time.time() + 7000)

    def test_a_short_wait_is_not_nagged_and_is_woken(self):
        num = self.add("wait")
        self.until(lambda: self.run_.task(num)["waiting"], "it waits")
        self.until(lambda: self.run_.pane("w1")["status"] == "idle", "it idles")
        for _ in range(12):
            self.watch.tick()
            time.sleep(0.1)
        self.assertNotIn("no report", self.heard("w1"))
        self.run_.set_task(num, due=time.time() - 1)
        self.until(lambda: self.status(num) == "review", "it is woken and finishes")

    def test_a_late_lane_is_asked_and_then_reported(self):
        num = self.running()
        with patch.object(panes, "ring", return_value="rang") as ring:
            self.run_.set_task(num, due=time.time() - 1)
            self.watch.tick()
            self.assertIn("Word on T1 is due", ring.call_args_list[0].args[1])
        self.run_.set_task(num, due=time.time() - 1)
        self.until(lambda: "is late and did not answer" in self.heard("orch-g1"), "the orch is told")

    def test_an_ignored_report_comes_up_again_while_others_work(self):
        done = self.add("report")
        self.until(lambda: "all good" in self.heard("orch-g1") and self.orch_pane()["status"] == "idle", "it is reported")
        self.running()
        self.run_.update("tasks", "num", done, changed=time.time() - 3600)
        self.run_.set_pane("orch-g1", seen=time.time() - 1200)
        self.until(lambda: f"YOU OWE T{done}" in self.heard("orch-g1"), "it is raised again")
        self.assertEqual(self.contract(done)["next_move"]["owner"], "orch")

    def test_old_large_work_starts_fresh_from_its_handoff(self):
        num = self.running()
        name = self.run_.task(num)["pane"]
        self.run_.set_pane(name, tokens=150_000)
        self.assertIn("Continue from here", self.report(num, "done it"))
        self.report(num, "done it\n\n## Continue from here\nread x.py first\n")
        self.assertEqual((self.run_.task_dir(num) / "handoff.md").read_text().strip(), "read x.py first")
        self.until(lambda: not self.run_.panes("worker"), "the pane closes")
        self.run_.set_pane(name, seen=time.time() - 7200)
        self.cli("revise", f"T{num}", "change it")
        self.until(lambda: self.run_.task(num)["pane"] == "w2", "it returns")
        launch = (self.run_.dir / "panes" / "w2" / "launch.sh").read_text()
        self.assertNotIn("--resume", launch)
        self.assertIn("handoff.md", launch)

    def test_a_long_limit_gives_the_pane_up(self):
        num = self.add("limit")
        self.until(lambda: (self.run_.pane("w1") or {}).get("status") == "stalled", "it stalls")
        self.run_.set_pane("w1", retry_at=time.time() + 7200)
        self.watch.tick()
        self.assertEqual(self.status(num), "parked")
        self.assertGreater(self.run_.task(num)["wake"], time.time() + 7000)

    def test_no_pane_starts_without_memory(self):
        with patch.object(supervisor.capacity, "memory", return_value=(0, 4 << 30)):
            self.watch.measured = 0
            num = self.add("report")
            for _ in range(5):
                self.watch.tick()
            self.assertEqual(self.status(num), "queued")
            self.assertIn("room for 0 more", self.cli("capacity"))
            self.assertIn("room for 0 more", self.cli("scale", "9"))
        self.watch.measured = 0
        self.until(lambda: self.status(num) == "review", "it starts once there is room")

    def test_helpers_are_refused_only_when_tight(self):
        self.running()
        worker = self.run_.pane("w1")
        self.run_.set("usage.claude", {"five_hour": {"used_percentage": 20, "resets_at": time.time() + 999}})
        self.assertIsNone(orch.on_tool(self.run_, worker, {}))
        self.run_.set("usage.claude", {"five_hour": {"used_percentage": 92, "resets_at": time.time() + 999}})
        self.assertIn("usage is tight", json.dumps(orch.on_tool(self.run_, worker, {})))
        settings = json.loads((self.run_.dir / "panes" / "w1" / "settings.json").read_text())
        self.assertIn("PreToolUse", settings["hooks"])


class UserTests(EngineTest):
    """What a person sees: nothing that needs them may pass quietly."""

    def test_an_orch_at_a_prompt_says_so_and_clears(self):
        name = self.run_.get("orch")
        self.run_.config["notify"] = f"sh -c 'echo \"$0\" >> {self.temp}/told'"
        with self.run_.tx():
            orch.on_notification(self.run_, self.run_.pane(name), {"notification_type": "permission_prompt", "message": "Bash?"})
        self.ask("Keep the API?", pane=name)
        self.watch.tick()
        self.assertIn(f"{name}: {name} is waiting for you", self.cli("status"))
        self.assertIn("Q1 (Choice): Keep the API?", self.cli("status"))
        self.until(lambda: (self.temp / "told").exists() and "Keep the API?" in (self.temp / "told").read_text(), "the user is told")
        self.run_.set_pane(name, status="busy")
        self.watch.tick()
        self.assertEqual(list(self.run_.get("needs")), ["Q1"])
        self.cli("say", "yes")
        self.assertEqual(list(self.run_.get("needs")), ["Q1"])  # Perhaps an answer, perhaps not. The orch says which.
        self.assertIn("Q1 (Choice) is settled", self.cli("settle", "Q1", "--by", "user", "--pick", "yes", pane=name))
        self.assertEqual(self.run_.get("needs"), {})

    def test_the_board_shows_progress(self):
        num = self.add("idle")
        self.until(lambda: self.run_.task(num)["progress"], "it says where it is")
        self.assertIn("still thinking", self.cli("status"))

    def test_a_message_never_goes_to_another_project(self):
        other = self.temp / "other"
        other.mkdir()
        self.cli("stop", self.run_.name)
        self.cli("start", "another goal", "--cwd", str(other))
        busy = next(run for run in orch.all_runs() if run.name != self.run_.name)
        self.assertIn("Name the one you mean", self.cli("say", "private"))
        self.assertEqual(busy.unread("orch"), 0)
        self.cli("stop", busy.name)

    def test_a_server_started_through_a_run_is_not_bound_to_it(self):
        other = self.temp / "other"
        other.mkdir()
        self.cli("start", "another goal", "--cwd", str(other))
        self.cli("stop", self.run_.name)
        self.close_tmux()
        subprocess.run([str(self.run_.dir / "bin" / "orch"), "resume"], check=True, capture_output=True,
                       env={**os.environ, "CORTEX_ORCH_PANE": "gone"})
        kept = panes.tmux("show-environment", "-g")[1]
        # Only the names asked about: a failure must not print the whole environment.
        self.assertEqual([line for line in kept.splitlines() if line.startswith(("CORTEX_ORCH_RUN=", "CORTEX_ORCH_PANE="))], [])
        # A shell on that server, standing in the other project, reaches that project's run only.
        out = self.temp / "stop.txt"
        os.chdir(other)
        stop = shlex.join([sys.executable, str(SCRIPTS / "orch.py"), "stop"])
        panes.tmux("new-session", "-d", "-c", str(other), f"{stop} > {shlex.quote(str(out))} 2>&1; echo END >> {shlex.quote(str(out))}")
        end = time.time() + 20
        while time.time() < end and not (out.exists() and "END" in out.read_text()):
            time.sleep(0.1)
        self.assertIn("stopped other-", out.read_text())
        self.assertEqual(self.run_.get("status"), "active")

    def test_what_start_prints_works_where_it_was_printed(self):
        self.cli("stop", self.run_.name)
        elsewhere, project = self.temp / "elsewhere", self.temp / "other"
        elsewhere.mkdir()
        project.mkdir()
        os.chdir(elsewhere)
        said = self.cli("start", "another goal", "--cwd", str(project))
        for verb in ("talk", "stop"):
            line = next(line.split(None, 1)[1] for line in said.splitlines() if line.strip().startswith(verb))
            self.cli(*shlex.split(line)[2:])
            self.assertEqual(self.code, 0, line)

    def test_reviews_need_a_live_run(self):
        self.run_.set("status", "finished")
        (self.temp / "plan.md").write_text("a plan")
        self.assertIn("nobody would do this", self.cli("debate", str(self.temp / "plan.md")))

    def test_the_session_is_set_up_for_people(self):
        self.add("work")
        self.until(lambda: self.run_.panes("worker"), "a worker starts")
        panes.set_up(self.run_)
        target = f"={self.run_.config['session']}:"
        self.assertIn("mouse on", panes.tmux("show-options", "-t", target)[1])
        self.assertIn("history-limit 50000", panes.tmux("show-options", "-t", target)[1])
        self.assertNotIn("50000", panes.tmux("show-options", "-g", "history-limit")[1])
        names = panes.tmux("list-windows", "-t", target, "-F", "#{window_name}")[1].split()
        self.assertEqual(names, ["orch", "workers", "board"])

    def test_one_slot_starts_one_pane(self):
        self.watch.measured = time.time() + 999
        self.run_.set("capacity", {"free": 1 << 30, "total": 4 << 30, "each": 1 << 28, "slots": 1, "panes": {}})
        numbers = [self.add("work") for _ in range(3)]
        for _ in range(5):
            self.watch.tick()
        self.assertEqual([self.status(num) for num in numbers], ["running", "queued", "queued"])

    def test_a_timer_alone_wakes_no_model(self):
        num = self.add("report")
        self.cli("park", f"T{num}", "--until", "2h")
        self.run_.set_pane("orch-g1", seen=time.time() - 9000)
        self.watch.tick()
        self.assertNotIn("Check-in", self.heard("orch-g1"))
        self.assertEqual(self.run_.unread("orch"), 0)

    def test_codex_trust_is_read_without_a_toml_parser(self):
        path = self.temp / "c.toml"
        path.write_text('model = "x"\n[projects."/a b"]\ntrust_level = "trusted"\n[projects."/c"]\nother = 1\n[tui]\ntrust_level = "trusted"\n')
        self.assertEqual(panes.trust_entries(path), {"/a b": {"trust_level": "trusted"}})


class KeyTests(EngineTest):
    """The orch may answer for this run's own folder and press keys; permissions stay with the user."""

    def ask(self, folder):
        (self.run_.dir / "ask-trust").write_text(str(folder))
        num = self.add("report")
        self.until(lambda: "asks" in self.heard("orch-g1"), "the orch is told")
        return num

    def test_the_orch_trusts_its_own_project(self):
        num = self.ask(self.temp / "work")
        self.assertIn(f"orch trust T{num}", self.heard("orch-g1"))
        self.assertEqual(self.run_.get("needs", {}), {})
        self.cli("trust", f"T{num}", pane="orch-g1")
        self.assertEqual(self.code, 0)
        self.until(lambda: self.status(num) == "review", "the worker starts and reports")

    def test_another_folder_is_for_the_user(self):
        num = self.ask(f"{self.temp / 'work'}-other")
        self.assertIn("w1", self.run_.get("needs"))
        self.cli("trust", f"T{num}", pane="orch-g1")
        self.until(lambda: "Could not trust" in self.heard("orch-g1"), "it is refused")
        self.assertIn("❯ No, exit", self.cli("look", f"T{num}"))

    def test_keys_need_the_screen_the_orch_saw(self):
        num = self.add("work")
        self.until(lambda: self.run_.panes("worker") and self.run_.panes("worker")[0]["status"] == "busy", "it works")
        name = self.run_.task(num)["pane"]
        self.cli("keys", f"T{num}", "Enter", "--expect", "not on screen", pane="orch-g1")
        self.until(lambda: "no longer shows" in self.heard("orch-g1"), "it is refused")
        self.cli("keys", f"T{num}", "rm -rf", "--expect", "words", pane="orch-g1")
        self.assertEqual(self.code, 1)
        self.cli("keys", f"T{num}", "Enter", "--expect", "words", pane=name)
        self.assertEqual(self.code, 1)

    def test_permission_prompts_are_never_pressed(self):
        screen = ["Do you want to proceed?", " ❯ 1. Yes", "   2. No", " esc to cancel"]
        with patch.object(panes, "capture", return_value=screen), patch.object(panes, "tmux") as sent:
            self.assertIn("permission", panes.press("%0", ["Enter"], "Do you want"))
            sent.assert_not_called()

    def test_codex_asks_the_same_thing_differently(self):
        screen = ["> You are in /a/project", "", "  Do you trust the contents of this directory?", "",
                  "› 1. Yes, continue", "  2. No, quit", "", "  Press enter to continue"]
        self.assertEqual(panes.trust_folder(screen), "/a/project")
        self.assertIsNone(panes.trust_folder(["Do you trust the plan?", "❯ "]))


class ControlTests(EngineTest):
    """There is one lead at every moment, everyone can tell who, and losing it never stops the run."""

    handoff, rotate = OrchTests.handoff, OrchTests.rotate

    def lead(self):
        return self.run_.get("orch")

    def kill_lead(self):
        name = self.lead()
        self.run_.set_pane(name, exit_code=1)
        panes.kill(self.run_.pane(name)["pane_id"])

    def patrol(self, times=1):
        for _ in range(times):
            self.run_.set("patrolled", 0)
            self.watch.tick()

    def silence(self, name, seconds, **values):
        self.run_.set_pane(name, seen=time.time() - seconds, transcript=None, **values)

    def one_orch_left(self):
        self.until(lambda: [pane["name"] for pane in self.run_.panes("orch")] == [self.lead()], "only the lead is open")

    # -- a lead that is lost
    def test_a_locked_orch_is_interrupted_then_replaced(self):
        self.silence("orch-g1", 7200, status="busy")
        with patch.object(self.watch, "nudge_orch"), patch.object(panes, "ring", return_value="rang"):
            self.patrol()
            self.assertEqual(self.run_.get("suspects")["orch-g1"]["times"], 1)
            self.patrol()
            self.assertIn("poked", self.run_.get("suspects")["orch-g1"])
            self.assertEqual(self.lead(), "orch-g1")
            self.silence("orch-g1", 7200, status="busy")
            self.patrol(2)
        self.until(lambda: self.lead() == "orch-g2", "a new orch leads")
        self.until(lambda: "stopped responding" in self.heard("orch-g2"), "it knows why")
        self.one_orch_left()
        self.assertTrue(list((self.run_.dir / "patrol" / "hangs").iterdir()))

    def test_an_orch_that_never_reads_its_mail_is_replaced(self):
        with patch.object(panes, "ring", return_value="typing"):
            self.run_.send("orch", "user", "hello")
            self.run_.db.execute("UPDATE messages SET created=created-3600")
            self.patrol(2)
        self.until(lambda: "hello" in self.heard("orch-g2"), "the next one reads it")

    def test_an_unanswered_prompt_does_not_hold_the_run(self):
        self.silence("orch-g1", 3600, status="attention", detail="Bash: drop the table?")
        with patch.object(self.watch, "nudge_orch"):
            self.patrol(2)
        self.until(lambda: "drop the table" in self.heard("orch-g2"), "the next one knows what blocked it")
        self.assertIn("Do not try that again", self.heard("orch-g2"))

    def test_unfinished_mail_goes_to_the_next_orch(self):
        self.run_.send("orch", "user", "use blue")
        self.run_.take("orch")
        self.kill_lead()
        self.until(lambda: self.heard(self.lead() or "").count("use blue") and self.lead() != "orch-g1", "it is heard again")
        self.assertIn("may not have acted on it", self.heard(self.lead()))

    def test_an_instruction_outlives_its_reader(self):
        self.cli("say", "never touch the schema")
        self.until(lambda: "schema" in self.heard("orch-g1") and self.run_.pane("orch-g1")["status"] == "idle", "it is dealt with")
        self.assertIn("never touch the schema", self.cli("brief"))

    # -- handing over
    def test_open_questions_survive_a_handover(self):
        self.ask("Keep the API?")
        self.rotate()
        self.until(lambda: self.lead() == "orch-g2", "it takes over")
        self.one_orch_left()
        self.assertIn("Q1", self.run_.get("needs"))

    def test_a_replaced_orch_cannot_steer_anybody(self):
        (self.run_.dir / "no-retire").touch()
        self.add("work")
        self.until(lambda: self.run_.pane("w1") and self.run_.pane("w1")["pane_id"], "a worker is busy")
        self.rotate()
        self.until(lambda: self.lead() == "orch-g2", "it takes over")
        for words in (("say", "w1", "stop"), ("pace", "10m"), ("retire",), ("accept", "T1")):
            self.assertIn("replaced by a newer orch", self.cli(*words, pane="orch-g1"))

    def test_the_successor_must_know_what_is_open(self):
        num = self.add("work")
        self.run_.set("rotation", {"to": "orch-g1", "handoff": "x", "at": time.time()})
        self.assertIn("in a sentence", self.cli("ack", "--open", "none", pane="orch-g1"))
        words = ("--next", "review the first report and go on")
        self.assertIn(f"left out T{num}", self.cli("ack", "--open", "none", *words, pane="orch-g1"))
        self.assertIn("You are now the orch", self.cli("ack", "--open", "T99", *words, pane="orch-g1"))

    def test_the_old_orch_returns_if_the_new_one_fails_early(self):
        (self.run_.dir / "no-retire").touch()
        self.rotate()
        self.until(lambda: self.lead() == "orch-g2", "it takes over")
        term = self.run_.get("term")
        self.assertIn("stays open", self.cli("status"))
        self.kill_lead()
        self.until(lambda: self.lead() == "orch-g1", "the old one leads again")
        self.assertGreater(self.run_.get("term"), term)
        self.until(lambda: "You are the orch again" in self.heard("orch-g1"), "and is told")
        self.one_orch_left()

    def test_a_forgotten_old_orch_is_closed(self):
        (self.run_.dir / "no-retire").touch()
        self.rotate()
        self.until(lambda: self.lead() == "orch-g2", "it takes over")
        with patch.object(handover, "PROVE", 0):
            self.one_orch_left()

    def test_a_crash_at_any_point_leaves_one_lead(self):
        for step in ("rotation", "want_orch"):
            for before in (True, False):
                with self.subTest(step=step, before=before):
                    self.run_.set("orch_crashes", [])
                    if step == "rotation":
                        self.rotate()
                    else:
                        self.kill_lead()
                    real = panes.launch

                    def die(*args, **kwargs):
                        if not before:
                            real(*args, **kwargs)
                            self.run_.set_pane(args[1], pane_id="")  # Its id was not written down yet.
                        raise KeyboardInterrupt

                    was = self.lead()
                    with patch.object(panes, "launch", die), self.assertRaises(KeyboardInterrupt):
                        for _ in range(5):
                            self.watch.tick()
                    self.watch = supervisor.Supervisor(self.run_)  # A new supervisor finds what the old one left.
                    self.until(lambda: self.run_.pane(self.lead()) and not self.run_.get("rotation")
                               and self.orch_pane()["status"] == "idle" and (step == "rotation" or self.lead() != was), "someone leads")
                    self.one_orch_left()

    def test_handovers_that_keep_failing_reach_the_user(self):
        (self.run_.dir / "no-ack").touch()
        self.run_.set("orch_crashes", [time.time()] * 3)
        with patch.object(handover, "ACK_TIMEOUT", 0.5):
            self.rotate()
            self.until(lambda: "keeps failing" in self.run_.get("needs", {}).get("orch", ""), "the user is asked")
        self.assertEqual(self.lead(), "orch-g1")

    # -- running out of usage
    def spend(self, agent, percent):
        self.run_.set(f"usage.{agent}", {"five_hour": {"used_percentage": percent, "resets_at": time.time() + 4 * 3600}})

    def cut_off(self):
        self.run_.set_pane("orch-g1", status="stalled", detail="rate_limit", retry_at=time.time() + 4 * 3600)

    def test_the_other_provider_takes_over_when_usage_is_gone(self):
        self.run_.config["orch"]["model"] = "only-for-claude"
        self.spend("claude", 100)
        self.cut_off()
        self.until(lambda: self.lead() == "orch-g2" and self.orch_pane()["status"] == "idle", "the other one leads")
        self.assertEqual((self.orch_pane()["agent"], self.orch_pane()["model"]), ("codex", "gpt-6.3-astra"))
        self.assertEqual(self.run_.get("orch_crashes", []), [])
        self.one_orch_left()

    def test_with_nowhere_to_go_for_hours_it_sleeps_and_says_so(self):
        self.spend("claude", 100)
        self.spend("codex", 99)
        self.cut_off()
        with patch.object(supervisor, "send_alerts"):
            for _ in range(5):
                self.watch.tick()
        self.assertEqual((self.lead(), self.run_.panes()), (None, []))
        self.assertEqual(sum("sleeps until" in text for text in self.run_.get("alerts")), 1)
        self.assertEqual(sum("no other provider" in text for text in self.run_.get("alerts")), 0)

    def test_with_nowhere_to_go_for_a_few_minutes_it_waits_in_its_pane(self):
        for agent in ("claude", "codex"):
            self.run_.set(f"usage.{agent}", {"five_hour": {"used_percentage": 100, "resets_at": time.time() + 400}})
        self.run_.set_pane("orch-g1", status="stalled", detail="rate_limit", retry_at=time.time() + 460)
        for _ in range(5):
            self.watch.tick()
        self.assertEqual((self.lead(), self.run_.pane("orch-g1")["status"]), ("orch-g1", "stalled"))
        self.assertIsNone(self.run_.get("asleep"))

    def test_it_hands_over_before_usage_runs_out_even_when_pinned(self):
        self.assertTrue(self.run_.get("pin"))
        (self.run_.dir / "usage.json").write_text(json.dumps({"five_hour": {"used_percentage": 87, "resets_at": time.time() + 9000}}))
        self.cli("say", "go on")
        self.until(lambda: "nearly out of usage" in self.heard("orch-g1"), "it is told")
        self.assertIn("runs on codex", self.heard("orch-g1"))

    # -- the engine itself
    def test_one_broken_step_does_not_stop_the_rest(self):
        self.run_.set("heartbeat", 0)
        self.cli("say", "still here?")
        with patch.object(self.watch, "measure", side_effect=RuntimeError("no")), \
                patch.object(panes, "ring", wraps=panes.ring) as ring, self.assertRaisesRegex(RuntimeError, "no"):
            self.watch.tick()
        ring.assert_called_once()
        self.assertLess(supervisor.heartbeat_age(self.run_), 5)
        self.until(lambda: not self.run_.unread("orch"), "the lead session records the wake")

    def test_a_blind_pass_is_no_heartbeat(self):
        self.run_.set("heartbeat", 0)
        with patch.object(panes, "pane_states", return_value=None):
            self.watch.tick()
        self.assertEqual(self.run_.get("heartbeat"), 0)

    def test_a_hung_supervisor_is_replaced(self):
        holder = subprocess.Popen(
            [sys.executable, "-c", "import fcntl,os,sys,time\nf=open(sys.argv[1],'a+');fcntl.flock(f,fcntl.LOCK_EX);f.truncate(0)\n"
             "f.write(str(os.getpid()));f.flush();time.sleep(60)", str(self.run_.dir / "supervisor.lock"), "_supervise"])
        self.addCleanup(holder.wait)
        self.addCleanup(holder.kill)
        end = time.time() + 5
        while orch.lock_holder(self.run_) != holder.pid and time.time() < end:
            time.sleep(0.05)
        self.run_.set("heartbeat", time.time() - 60)
        self.assertEqual(orch.ensure_supervisor(self.run_), "")  # Slow is not hung.
        self.run_.set("heartbeat", time.time() - 600)
        self.assertEqual(orch.ensure_supervisor(self.run_), "supervisor restarted")
        self.assertEqual(orch.ensure_supervisor(self.run_), "")  # And only once.
        self.assertIsNotNone(holder.wait(5))

    def test_a_stranger_with_that_number_is_left_alone(self):
        (self.run_.dir / "supervisor.lock").write_text(str(os.getpid()))
        self.assertFalse(orch.stop_hung(os.getpid(), self.run_))

    def test_a_revival_keeps_the_path_the_run_started_with(self):
        with patch.dict(os.environ, PATH="/bin"):
            self.assertIn(self.run_.config["path"], UNPATCHED(self.run_))

    # -- patrol
    def test_a_hung_worker_is_restarted_and_the_orch_told_once(self):
        num = self.add("work")
        self.until(lambda: self.run_.pane("w1") and self.run_.pane("w1")["status"] == "busy", "it works")
        with patch.object(panes, "ring", return_value="rang"), patch.object(panes, "composer", return_value=""):
            for _ in range(12):  # Four looks are enough, unless a late hook counts as life and starts the count again.
                if self.run_.pane("w1")["status"] != "dead":
                    self.silence("w1", 7200, status="busy")
                    self.patrol()
        self.until(lambda: self.run_.task(num)["pane"] == "w2", "it starts again")
        self.until(lambda: "Patrol restarted" in self.heard("orch-g1"), "the orch knows")
        self.assertEqual(self.heard("orch-g1").count("Patrol restarted"), 1)

    def test_patrol_keeps_to_its_own_folder(self):
        self.patrol(2)
        folder = self.run_.dir / "patrol"
        self.assertEqual(sorted(path.suffix for path in folder.iterdir()), [".json", ".jsonl", ".md"])
        self.assertEqual(json.loads((folder / "now.json").read_text())["lead"], "orch-g1")
        for day in range(1, 12):
            (folder / f"2020-01-{day:02}.jsonl").write_text("")
        next(folder.glob("202[1-9]*.jsonl")).unlink()
        self.patrol()
        self.assertEqual(len(list(folder.glob("*.jsonl"))), 7)

    def test_patrol_from_outside_checks_every_run(self):
        self.assertIn("fine", self.cli("patrol"))
        self.assertTrue((self.temp / "patrol" / "now.json").exists())

    def test_the_orch_sets_the_pace_and_a_new_one_starts_fresh(self):
        self.assertIn("between", self.cli("pace", "1m", pane="orch-g1"))
        self.cli("pace", "10m", pane="orch-g1")
        self.assertEqual(self.run_.get("pace"), 600)
        handover.take_lead(self.run_, "orch-g1", "test")
        self.assertIsNone(self.run_.get("pace"))


class PressureTests(EngineTest):
    """A crowded machine slows down in an orderly way, and whatever is paused comes back."""

    patrol = ControlTests.patrol

    def feel(self, **pressure):
        patcher = patch.object(supervisor.capacity, "pressure", lambda: {**QUIET, **pressure})
        patcher.start()
        self.addCleanup(patcher.stop)

    def memory(self, free):
        self.run_.config["memory"]["reserve_mb"] = 300
        patcher = patch.object(supervisor.capacity, "memory", lambda: (free * supervisor.capacity.MB, 4000 * supervisor.capacity.MB))
        patcher.start()
        self.addCleanup(patcher.stop)

    def lanes(self, count=2):
        nums = [self.add("idle") for _ in range(count)]
        self.until(lambda: all(self.run_.task(num)["progress"] for num in nums), "they work")
        for num in nums:  # So nobody chases the fakes for a report.
            self.run_.set_task(num, waiting="a build", due=time.time() + 900)
        return nums

    def told(self):
        return "\n".join(row["body"] for row in self.run_.rows("SELECT body FROM messages WHERE dest='orch'"))

    def strained_for(self, seconds):
        self.watch.tick()
        self.run_.set("strain", {**self.run_.get("strain"), "since": time.time() - seconds})

    def test_the_orch_is_asked_and_nothing_is_parked_for_it(self):
        first, second = self.lanes()
        self.add("report", "--after", f"T{first}")
        self.feel(io=80)
        self.strained_for(120)
        self.patrol(3)
        self.assertEqual(self.told().count("short of disk"), 1)
        # Other work waits for the first, so the second is the better one to pause.
        self.assertIn(f"To pause one: `orch park T{second}", self.told())
        self.assertFalse([task for task in self.run_.tasks("running") if task["parking"]])

    def test_a_brief_spike_bothers_nobody(self):
        self.lanes()
        self.feel(cpu=95)
        self.patrol()
        self.assertNotIn("short of", self.told())

    def test_a_paused_lane_returns_when_it_is_calm(self):
        num, _ = self.lanes()
        self.feel(io=80)
        self.assertIn("when the machine has room", self.cli("park", f"T{num}", "busy", "--until", "room", pane="orch-g1"))
        self.until(lambda: self.status(num) == "parked", "it hands off")
        self.assertTrue((self.run_.task_dir(num) / "handoff.md").exists())
        self.patrol(4)
        self.assertEqual(self.status(num), "parked")
        self.feel()
        self.patrol()
        self.assertEqual(self.status(num), "parked")  # One calm look is not enough.
        self.patrol()
        self.until(lambda: self.status(num) == "running", "it is back")
        launch = (self.run_.dir / "panes" / self.run_.task(num)["pane"] / "launch.sh").read_text()
        self.assertIn("paused and is on again", launch)

    def test_lanes_return_one_at_a_time_soonest_cache_first(self):
        nums = self.lanes(3)
        for num, idle in zip(nums, (60, 3000, 99999)):
            task = self.run_.task(num)
            self.run_.set_pane(task["pane"], status="reaped", seen=time.time() - idle)
            panes.kill(self.run_.pane(task["pane"])["pane_id"])
            self.run_.set_task(num, status="parked", wake_room=time.time(), session=self.run_.pane(task["pane"])["session"])
        self.add("work")
        self.until(lambda: self.run_.tasks("running"), "something else runs")
        self.run_.set("calm", 1)
        self.watch.now = time.time()
        order = [patrol.bring_back(self.watch)[0][:2] for _ in range(1)]
        self.assertEqual(order, [f"T{nums[1]}"])  # Its cache is about to run out; the last one's already has.
        self.assertEqual(patrol.bring_back(self.watch), [])  # Not until that one has started.

    def test_a_status_line_drawn_as_the_pane_closes_is_no_use_of_the_session(self):
        num = self.lanes(1)[0]
        pane = self.run_.task(num)["pane"]
        self.until(lambda: self.run_.pane(pane)["status"] == "idle", "its turn ends")
        panes.kill(self.run_.pane(pane)["pane_id"])
        self.run_.set_pane(pane, status="reaped", seen=1000.0)
        line = {"context_window": {"total_input_tokens": 77}}
        with patch.object(orch, "caller", return_value=self.run_.pane(pane)), patch.object(orch, "pick", return_value=self.run_), \
                patch("sys.stdin", io.StringIO(json.dumps(line))), contextlib.redirect_stdout(io.StringIO()):
            orch.cmd_status_line(argparse.Namespace(run=None))
        self.assertEqual((self.run_.pane(pane)["seen"], self.run_.pane(pane)["status"]), (1000.0, "reaped"))
        self.assertEqual(self.run_.pane(pane)["tokens"], 77)

    def test_a_leads_status_line_records_its_model_and_effort(self):
        self.run_.db.execute("INSERT INTO panes (name,pane_id,role,agent,model,effort,status,started,seen) "
                             "VALUES ('g9','','orch','claude','opus','medium','idle',1,1)")
        line = {"model": {"id": "claude-opus-5-6"}, "effort": {"level": "high"}}
        with patch.object(orch, "caller", return_value=self.run_.pane("g9")), patch.object(orch, "pick", return_value=self.run_), \
                patch("sys.stdin", io.StringIO(json.dumps(line))), contextlib.redirect_stdout(io.StringIO()):
            orch.cmd_status_line(argparse.Namespace(run=None))
        self.assertEqual(self.run_.get("lead_ran"), {"pane": "g9", "model": "claude-opus-5-6", "effort": "high"})

    def test_memory_danger_is_not_left_to_a_slow_orch(self):
        first, second = self.lanes()
        self.memory(50)
        self.patrol()
        self.assertIn("short of memory", self.told())
        self.assertFalse(any(task["parking"] for task in self.run_.tasks("running")))
        self.run_.set("strain_told", {"at": time.time() - 61, "danger": True})
        self.patrol(3)
        self.until(lambda: len(self.run_.tasks("parked")) == 1, "one is parked")
        self.assertIn("comes back by itself", self.told())
        self.run_.set("strain_told", {"at": time.time() - 61, "danger": True})
        self.patrol(2)
        self.assertEqual(len(self.run_.tasks("running")), 1)  # The last lane always goes on.

    def test_danger_is_announced_even_after_a_milder_warning(self):
        self.lanes()
        self.memory(50)
        self.run_.set("strain_told", {"at": time.time() - 120, "danger": False})
        self.patrol()
        self.assertIn("the first one is parked for you", self.told())
        self.assertFalse(any(task["parking"] for task in self.run_.tasks("running")))

    def test_parked_work_always_has_a_way_back(self):
        num, _ = self.lanes()
        self.assertIn("comes back at", self.cli("park", f"T{num}", "later", pane="orch-g1"))
        self.until(lambda: self.status(num) == "parked", "it hands off")
        self.assertLess(self.run_.task(num)["wake"] - time.time(), supervisor.cache_life(self.run_, "claude"))
        self.run_.set_task(num, wake=None)  # As an older version left it.
        self.patrol(3)
        self.assertEqual(self.told().count(f"T{num} is parked with no scheduled wake"), 1)

    def test_parked_for_hours_without_room_is_raised_again(self):
        num, _ = self.lanes()
        self.feel(io=80)
        self.cli("park", f"T{num}", "busy", "--until", "room", pane="orch-g1")
        self.until(lambda: self.status(num) == "parked", "it hands off")
        self.run_.set_task(num, wake_room=time.time() - 3 * 3600)
        self.patrol(2)
        self.assertEqual(self.told().count("never had room"), 1)

    def test_an_old_handoff_never_passes_for_a_new_one(self):
        num, _ = self.lanes()
        path = self.run_.task_dir(num) / "handoff.md"
        path.write_text("from last time")
        (self.run_.dir / "no-park").touch()
        with patch.object(supervisor, "PARK_GRACE", 1):
            self.cli("park", f"T{num}", "busy", "--until", "2h", pane="orch-g1")
            self.until(lambda: self.status(num) == "parked", "the time is up")
        self.assertFalse(path.exists())
        self.assertTrue(self.run_.task(num)["session"])

    def test_work_whose_pane_vanished_is_picked_up(self):
        num, _ = self.lanes()
        name = self.run_.task(num)["pane"]
        panes.tmux("set-option", "-t", self.run_.pane(name)["pane_id"], "@x", "1")
        self.run_.set_pane(name, status="dead")  # The record says closed, the pane and the task do not.
        self.run_.update("tasks", "num", num, changed=time.time() - 999)
        ident = self.run_.pane(name)["pane_id"]
        self.patrol()
        self.assertNotIn(ident, panes.pane_states(self.run_))
        self.until(lambda: self.run_.task(num)["pane"] != name and self.status(num) == "running", "another worker has it")

    def test_a_late_hook_neither_revives_a_closed_pane_nor_takes_its_mail(self):
        num, _ = self.lanes()
        name = self.run_.task(num)["pane"]
        self.run_.set_pane(name, status="dead")
        self.run_.send(f"T{num}", "orch", "for whoever comes next")
        env = {**os.environ, "CORTEX_ORCH_RUN": str(self.run_.dir), "CORTEX_ORCH_PANE": name}
        for event in ("Stop", "UserPromptSubmit"):
            with patch.dict(os.environ, env), patch.object(orch, "ensure_supervisor"), \
                    patch.object(sys, "stdin", io.StringIO(json.dumps({"hook_event_name": event}))):
                orch.cmd_hook(argparse.Namespace(run=None))
            self.assertEqual(self.run_.pane(name)["status"], "dead", event)
        self.assertEqual(self.run_.unread(f"T{num}"), 1)

    def test_processes_left_by_a_closed_worker_are_reported_not_killed(self):
        env = {**os.environ, "CORTEX_ORCH_RUN": str(self.run_.dir), "CORTEX_ORCH_PANE": "w9"}
        server = subprocess.Popen(["sleep", "60"], env=env)
        self.addCleanup(server.wait)
        self.addCleanup(server.kill)
        self.run_.db.execute("INSERT INTO panes (name,pane_id,role,agent,status,started,seen) VALUES ('w9','%99','worker','claude','reaped',0,0)")
        self.patrol(3)
        self.assertEqual(self.told().count("w9 has closed"), 1)
        self.assertIn(str(server.pid), self.told())
        self.assertIsNone(server.poll())


class CompareTests(EngineTest):
    def test_one_command_gives_two_defended_answers(self):
        self.cli("stop", self.run_.name)
        self.cli("start", "--compare", "which is right?", "--cwd", str(self.temp / "work"))
        self.run_ = next(run for run in orch.all_runs() if run.get("status") == "active")
        self.watch = supervisor.Supervisor(self.run_)
        self.assertEqual([task["pool"] for task in self.run_.tasks()], ["opus", "astra"])
        for num in (1, 2):
            brief = self.run_.task_dir(num) / "brief.md"
            brief.write_text(brief.read_text() + "\nDO: report\n")
        (self.run_.dir / "attack.json").write_text('{"findings": []}')
        self.until(lambda: len(self.run_.rows("SELECT * FROM debates WHERE outcome='pass'")) == 2, "both answers are debated", 40)
        self.until(lambda: self.run_.get("orch"), "only then the orch starts")
        self.assertIn("answer.md", (self.run_.dir / "charter.md").read_text())
        self.until(lambda: self.heard("orch-g1").count("Verdict on") == 2, "it has both verdicts")


class FileTests(EngineTest):
    def git(self, *args):
        return subprocess.run(["git", "-C", str(self.temp / "work"), "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args],
                              capture_output=True, text=True, check=True).stdout

    def test_worktree_changes_are_listed_then_come_home(self):
        self.git("init", "-q")
        self.git("commit", "-q", "--allow-empty", "-m", "first")
        num = self.add("commit", "--worktree")
        self.until(lambda: self.status(num) == "review", "it commits")
        self.assertIn(f"worktrees/T{num}/made.txt", self.cli("files"))
        self.assertIn("Accept it first", self.cli("merge", f"T{num}"))
        self.cli("accept", f"T{num}")
        self.assertIn("is merged into", self.cli("merge", f"T{num}"))
        self.assertTrue((self.temp / "work" / "made.txt").is_file())
        self.assertTrue((self.run_.dir / "worktrees" / f"T{num}").is_dir())  # Kept until the run is long over.
        self.assertIn(str((self.temp / "work" / "made.txt").resolve()), self.cli("files", f"T{num}"))
        self.assertEqual(self.git("status", "--porcelain"), "")
        self.assertIn(f"orch/{self.run_.name}/T{num}", self.git("branch"))

    def test_nothing_builds_on_unmerged_work(self):
        self.git("init", "-q")
        self.git("commit", "-q", "--allow-empty", "-m", "first")
        first = self.add("leave", "--worktree")
        second = self.add("report", "--after", f"T{first}")
        self.until(lambda: self.status(first) == "review", "it is done but not committed")
        self.cli("accept", f"T{first}")
        for _ in range(3):
            self.watch.tick()
        self.assertEqual(self.status(second), "queued")
        self.assertEqual(self.run_.owner(self.run_.task(first))[:2], ("orch", f"orch merge T{first}"))
        # Asked by a pane, the supervisor does it, and commits what a sandboxed worker could not.
        self.run_.set(f"merge.{first}", "asked")
        self.watch.tick()
        self.assertTrue((self.temp / "work" / "left.txt").is_file(), self.run_.get(f"merge.{first}"))
        self.until(lambda: self.status(second) == "review", "now the next one starts")

    def test_a_worktree_will_not_hide_uncommitted_work(self):
        self.git("init", "-q")
        self.git("commit", "-q", "--allow-empty", "-m", "first")
        (self.temp / "work" / "mine.txt").write_text("x")
        brief = self.temp / "brief.md"
        brief.write_text("DO: report\n" + "word " * 20)
        ask = ("add", "t", "--pool", "sonnet", "--brief", str(brief), "--worktree")
        self.assertIn("mine.txt", self.cli(*ask))
        self.assertIn("queued", self.cli(*ask, "--from-commit"))

    def test_a_conflict_leaves_the_checkout_alone(self):
        self.git("init", "-q")
        self.git("commit", "-q", "--allow-empty", "-m", "first")
        num = self.add("commit", "--worktree")
        self.until(lambda: self.status(num) == "review", "it commits")
        self.cli("accept", f"T{num}")
        (self.temp / "work" / "made.txt").write_text("mine\n")
        self.git("add", ".")
        self.git("commit", "-qm", "mine")
        self.assertIn("left as it was", self.cli("merge", f"T{num}"))
        self.assertIn("not merged", self.cli("finish", "done"))
        self.assertEqual((self.temp / "work" / "made.txt").read_text(), "mine\n")
        self.assertEqual(self.git("status", "--porcelain"), "")

    def test_briefs_say_where_things_go(self):
        num = self.add("work", "--out", "docs/answer.md")
        text = (self.run_.task_dir(num) / "brief.md").read_text()
        self.assertIn(str((self.temp / "work" / "docs" / "answer.md").resolve()), text)
        self.assertIn("Never in the project", text)
        self.until(lambda: (self.run_.dir / "README.md").is_file(), "the index is written")
        self.assertIn(f"tasks/T{num}/brief.md", (self.run_.dir / "README.md").read_text())
        self.assertEqual((self.run_.dir.parent / "latest").resolve(), self.run_.dir.resolve())
        self.assertEqual(self.cli("list").count(self.run_.name), 1)


class CodexOrchTests(EngineTest):
    orch_pool = "astra"

    def test_it_hears_reports_from_a_claude_worker(self):
        self.assertEqual(self.orch_pane()["agent"], "codex")
        self.add("report")
        self.until(lambda: "all good" in self.heard("orch-g1"), "the Codex orch hears the report")

    def test_it_is_told_to_rotate_and_hands_over(self):
        self.run_.set("pin", None)
        self.run_.set("window.orch-g1", 1200)  # The fake reports 1000 tokens.
        with patch.object(panes, "codex_usage", return_value=(1000, {}, 1200)):
            self.cli("say", "hello")
            self.until(lambda: "Rotate now" in self.heard("orch-g1"), "it is told")
        handoff = self.temp / "handoff.md"
        handoff.write_text("state " * 50)
        self.cli("rotate", "--handoff", str(handoff), pane="orch-g1")
        self.until(lambda: self.run_.get("orch") == "orch-g2", "a new Codex orch takes over")
        self.until(lambda: self.run_.pane("orch-g1")["status"] == "retired", "the old one closes", 30)
        self.assertNotEqual(self.run_.pane("orch-g1")["session"], self.run_.pane("orch-g2")["session"])

    def test_a_turn_that_dies_silently_is_continued(self):
        with patch.object(supervisor, "BUSY_QUIET", 0.5):
            self.run_.set_pane("orch-g1", status="busy", seen=time.time() - 5)
            self.until(lambda: self.orch_pane()["status"] == "stalled", "the silence is noticed")
        self.run_.set_pane("orch-g1", retry_at=time.time())
        self.until(lambda: "was cut off" in self.heard("orch-g1"), "it is continued")


class PoolTests(EngineTest):
    def test_paid_pools_need_a_clear_yes(self):
        self.assertNotIn("fable", self.run_.config["pools"])
        self.assertIn("fable", orch.load_config(self.temp, extra=("fable",))["pools"])

    def test_the_orch_can_grow_one_pool(self):
        for _ in range(3):
            self.add("work", pool="opus")
        self.until(lambda: len(self.run_.tasks("running")) == 2, "the pool fills")
        self.assertIn("opus pool is full at 2, 1 waiting", self.cli("capacity"))
        self.assertIn("No pool", self.cli("scale", "nope=3"))
        self.cli("scale", "opus=3", pane="orch-g1")
        self.assertEqual(self.run_.config["cap"], self.run_.get("cap", 6))
        self.until(lambda: len(self.run_.tasks("running")) == 3, "the third starts")

    def test_a_swamped_machine_gets_no_more_workers(self):
        for _ in range(3):
            self.add("work")
        with patch.object(supervisor.capacity, "pressure", lambda: {**QUIET, "io": 50.0}):
            self.until(lambda: len(self.run_.tasks("running")) == 2, "two run regardless")
            for _ in range(5):
                self.watch.tick()
            self.assertEqual(len(self.run_.tasks("running")), 2)
            self.assertIn("disk 50%, memory 0%, so no more workers", self.cli("status"))
        self.until(lambda: len(self.run_.tasks("running")) == 3, "the third starts once it is calm")

    def test_ordinary_work_needs_no_pool(self):
        brief = self.temp / "b.md"
        brief.write_text("DO: report\nThis brief has enough words in it to pass the check for thin briefs.\n")
        self.assertIn("queued in sonnet", self.cli("add", "x", "--brief", str(brief)))
        self.assertIn("thinking pool", self.cli("add", "y", "--pool", "opus", "--brief", str(brief)))

    def test_type_into_and_look_at_either_kind_of_pane(self):
        for pool in ("sonnet", "sol"):
            num = self.add("report", pool=pool)
            self.until(lambda: self.run_.task(num)["pane"], "it starts")
            name = self.run_.task(num)["pane"]
            with patch.object(supervisor, "REAP_GRACE", 60), patch.object(self.watch, "reap", lambda: None):
                self.until(lambda: self.run_.pane(name)["status"] == "idle", "its turn ends")
                self.cli("say", name, "/model", "opus", "--now")
                self.until(lambda: "typed: /model opus" in self.heard(name), "it is typed")
                self.until(lambda: "❯" in self.cli("look", f"T{num}"), "its screen can be seen")

    def test_a_codex_revision_resumes_its_session(self):
        num = self.add("report", pool="sol")
        self.until(lambda: self.status(num) == "review" and not self.run_.panes("worker"), "it reports")
        session = self.run_.task(num)["session"]
        self.assertTrue(session)
        self.cli("revise", f"T{num}", "add a source")
        self.until(lambda: self.run_.task(num)["pane"] == "w2" and "reviewed" in self.heard("w2"), "it resumes")
        self.assertEqual(self.run_.pane("w2")["session"], session)

    def test_model_and_effort_reach_codex(self):
        num = self.add("report", "--model", "gpt-x", "--effort", "xhigh", pool="sol")
        self.until(lambda: self.run_.task(num)["pane"], "it starts")
        launch = (self.run_.dir / "panes" / self.run_.task(num)["pane"] / "launch.sh").read_text()
        self.assertIn("--model gpt-x", launch)
        self.assertIn('model_reasoning_effort="xhigh"', launch)


class ReviewTests(EngineTest):
    finding = {"id": "A1", "severity": "major", "claim": "it leaks", "evidence": "x:1"}

    def script(self, **files):
        for name, value in files.items():
            (self.run_.dir / f"{name.replace('_', '-')}.json").write_text(json.dumps(value))

    def ruling(self, value):
        return {"rulings": [{"id": "A1", "ruling": value, "reason": "seen"}]}

    def work(self, pool="sonnet"):
        num = self.add("report", pool=pool)
        self.until(lambda: self.status(num) == "review", "there is work to review")
        return num

    def argue(self, *extra, pool="sonnet", position="rebut", **judges):
        num = self.work(pool)
        self.script(attack={"findings": [self.finding]},
                    defend={"answers": [{"id": "A1", "position": position, "reason": "because"}]}, **judges)
        self.cli("debate", f"T{num}", *extra)
        self.until(lambda: "Verdict on" in self.heard("orch-g1"), "a verdict arrives", 60)
        return self.heard("orch-g1")

    def pools(self, kind):
        return [task["pool"] for task in self.run_.tasks() if task["kind"] == kind]

    def test_both_judges_uphold(self):
        self.assertIn("revise. Send it back", self.argue(judge=self.ruling("upheld")))
        self.assertEqual([self.pools(kind) for kind in ("attack", "defend", "judge")], [["astra"], ["sonnet"], ["opus", "astra"]])

    def test_both_judges_reject(self):
        self.assertIn("pass. Accept it", self.argue(judge=self.ruling("rejected")))

    def test_split_judges_leave_it_to_the_user(self):
        heard = self.argue(judge_claude=self.ruling("upheld"), judge_codex=self.ruling("rejected"))
        self.assertIn("split. The judges did not agree", heard)
        self.assertIn("author: because", heard)
        self.assertNotIn("Send it back", heard)

    def test_a_decision_wakes_an_orch_that_had_given_up(self):
        self.run_.need("D1", "The judges split")
        self.run_.need("orch", "It does not answer")
        self.cli("decide", "D1", "it", "stands")
        self.assertFalse(self.run_.waiting_on_user())

    def test_a_split_stays_visible_until_decided(self):
        self.argue(judge_claude=self.ruling("upheld"), judge_codex=self.ruling("rejected"))
        self.cli("accept", "T1")
        self.cli("finish", "all done")
        self.assertIn("D1: The judges split", self.cli("status"))
        self.assertIn("it leaks", (self.run_.dir / "README.md").read_text() + self.cli("status"))
        self.assertIn("for the user", self.cli("decide", "D1", "fine", pane="orch-g1"))
        self.assertIn("settled", self.cli("decide", "D1", "it", "stands"))
        self.assertNotIn("judges split", self.cli("status"))
        self.assertIn("Decided by the user: it stands", (self.run_.dir / "debates" / "D1" / "verdict.md").read_text())

    def test_one_broken_debate_does_not_stop_the_run(self):
        num = self.work()
        self.script(attack={"findings": [self.finding]}, defend={"answers": [{"id": "A1", "position": "rebut", "reason": "no"}]},
                    judge=self.ruling("upheld"))
        self.cli("debate", f"T{num}")
        real = json.loads
        with patch.object(debate.json, "loads", side_effect=lambda text, **how: {"odd": 1} if '"rulings"' in text and "reason" in text else real(text, **how)):
            self.until(lambda: self.run_.rows("SELECT * FROM debates WHERE outcome='abandoned'"), "it is abandoned", 40)
        self.add("report")
        self.until(lambda: self.run_.tasks()[-1]["status"] == "review", "other work goes on")

    def test_open_points_get_another_round(self):
        self.assertIn("judge 1: unclear, seen", self.argue("--rounds", "2", judge=self.ruling("unclear")))
        self.assertTrue((self.run_.dir / "debates" / "D1" / "round-2" / "judge-2.json").exists())
        self.assertEqual(self.heard("orch-g1").count("\n- [major] it leaks"), 1)

    def test_a_conceded_point_needs_no_judge(self):
        self.assertIn("the author agrees", self.argue(position="concede"))
        self.assertEqual(self.pools("judge"), [])

    def test_a_codex_author_defends_in_its_own_session(self):
        self.argue(pool="astra", judge=self.ruling("rejected"))
        self.assertEqual(self.pools("attack"), ["opus"])
        author, defence = self.run_.task(1), next(task for task in self.run_.tasks() if task["kind"] == "defend")
        self.assertTrue(author["session"])
        self.assertEqual(defence["session"], author["session"])
        launch = (self.run_.dir / "panes" / defence["pane"] / "launch.sh").read_text()
        self.assertIn(" resume ", launch)
        self.assertIn("is being challenged", launch)

    def test_check_is_one_fresh_pane_from_the_other_vendor(self):
        num = self.work()
        self.script(attack={"findings": [self.finding]})
        self.cli("check", f"T{num}")
        self.assertIn("under review", self.cli("revise", f"T{num}", "change it"))
        self.until(lambda: "one reviewer's claims" in self.heard("orch-g1"), "the findings arrive")
        self.assertEqual([task["pool"] for task in self.run_.tasks() if task["debate"]], ["astra"])
        self.script(attack={"findings": []})
        self.cli("check", f"T{num}", "--pool", "opus")
        self.until(lambda: "found nothing wrong" in self.heard("orch-g1"), "the second check passes")

    def test_two_answers_are_checked_against_each_other(self):
        ours, theirs = self.work("opus"), self.work("astra")
        self.script(attack={"findings": []})
        self.assertIn("different answers", self.cli("debate", f"T{ours}", f"T{ours}"))
        self.cli("debate", f"T{ours}", f"T{theirs}")
        self.until(lambda: self.heard("orch-g1").count("pass. Accept it") == 2, "both verdicts arrive")
        self.assertEqual(self.pools("attack"), ["astra", "opus"])
        first = next(task for task in self.run_.tasks() if task["kind"] == "attack")
        self.assertIn(f"T{theirs}/report.md", (self.run_.task_dir(first["num"]) / "brief.md").read_text())

    def test_a_lost_judge_ends_the_debate_cleanly(self):
        num = self.work()
        self.script(attack={"findings": [self.finding]},
                    defend={"answers": [{"id": "A1", "position": "rebut", "reason": "no"}]}, judge={"wrong": 1})
        self.cli("debate", f"T{num}")
        self.until(lambda: len(self.pools("judge")) == 2, "judges are queued", 40)
        self.cli("cancel", f"T{self.run_.tasks()[-1]['num']}")
        self.until(lambda: "abandoned" in self.heard("orch-g1"), "the orch is told")
        self.assertEqual([task["status"] for task in self.run_.tasks() if task["kind"] == "judge"], ["cancelled"] * 2)

    def test_a_plan_reaches_the_builder(self):
        plan = self.work("opus")
        build = self.add("report", "--after", f"T{plan}")
        self.assertIn(f"T{plan}/report.md", (self.run_.task_dir(build) / "brief.md").read_text())


class OneVendorTests(unittest.TestCase):
    def test_reviews_fall_back_when_codex_is_missing(self):
        with patch.object(panes, "find_programs", lambda: {"claude": "claude"}), \
                patch.dict(os.environ, {"XDG_CONFIG_HOME": "/nonexistent"}):
            config = orch.load_config(HERE)
        self.assertEqual((config["judges"], config["review"]["claude"]), (["opus"], "opus"))


class WholeRunTest(EngineTest):
    real_supervisor = True

    def test_the_real_supervisor_does_all_of_it(self):
        numbers = [self.add("report") for _ in range(4)]
        self.until(lambda: all(self.status(num) == "review" for num in numbers), "all work is done", 40)
        self.until(lambda: self.heard("orch-g1").count("all good") == 4, "every report is heard", 40)
        self.assertEqual(self.run_.rows("SELECT body FROM events WHERE kind='error'"), [])
        for num in numbers:
            self.cli("accept", f"T{num}")
        self.cli("finish", "all four are in")
        self.assertIn("all four are in", self.cli("status"))


del EngineTest  # A base class, not a test.

if __name__ == "__main__":
    unittest.main()
