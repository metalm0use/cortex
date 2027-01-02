"""A run started and steered from a T3 thread: one thread, one run; one message, one delivery, whatever is cut off."""

import json
import os
import signal
import stat
import subprocess
import sys
import time
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))  # So `-m unittest tests.orch.test_from_t3` finds it too.
import test_engine
from test_engine import SCRIPTS, orch

import from_t3
from store import Run, all_runs

EngineTest = test_engine.MailTests.__base__  # test_engine removes it from the module.
THREAD = "thread-1"
# The real command in its own process, cut off with SIGKILL at the step named in DIE_AT. The supervisor is a stand-in.
DRIVER = f"""import os, signal, sys
sys.path.insert(0, {str(SCRIPTS)!r})
import orch, from_t3
from_t3.step = lambda name: os.kill(os.getpid(), signal.SIGKILL) if name == os.environ.get("DIE_AT") else None
orch.supervise_command = lambda run: "sleep 600"
sys.argv = ["orch", *sys.argv[1:]]
raise SystemExit(orch.main())
"""


class Case(EngineTest):
    """A run of the test's own stands beside; the view is on, and `t3` is a stand-in that fails."""

    def setUp(self):
        super().setUp()
        self.settings()
        fake = self.temp / "bin" / "t3"
        fake.parent.mkdir()
        fake.write_text("#!/bin/sh\nexit 1\n")
        fake.chmod(0o755)
        patcher = patch.dict(os.environ, {"PATH": f"{fake.parent}{os.pathsep}{os.environ['PATH']}"})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.cwd = self.temp / "project"
        self.cwd.mkdir()
        self.before = {run.name for run in all_runs()}

    def settings(self, **more):
        config = {"memory": {"reserve_mb": 0, "pane_mb": 1}, **more}
        (self.temp / "config" / "cortex" / "orch.json").write_text(json.dumps(config))

    # -- helpers
    def payload(self, **more):
        return {"thread": THREAD, "project": "project-1", "session": "panoptes-1", "goal": "fix the export",
                "messages": ["message-1"], **more}

    def t3(self, *args, stdin, pane=None):
        data = stdin if isinstance(stdin, bytes) else json.dumps(stdin).encode()
        with patch.object(orch, "stdin_bytes", lambda *a: data):
            return self.cli(*args, "--from", "t3", "--stdin", pane=pane)

    def start(self, *extra, stdin=None, pane=None, **more):
        stdin = self.payload(**more) if stdin is None else stdin
        return self.t3("start", "--cwd", str(self.cwd), *extra, stdin=stdin, pane=pane)

    def say(self, message, text="hello", run=None, resume=False, files=(), pane=None):
        return self.t3("say", "orch", "--run", run or self.the_run().name, pane=pane,
                       stdin={"message": message, "text": text, "files": list(files), "resume": resume})

    def stop(self, life, request="request-1", run=None):
        return self.t3("stop", run or self.the_run().name, stdin={"life": life, "request": request})

    def process(self, *args, stdin, die=None):
        env = {**os.environ, "DIE_AT": die or ""}
        process = subprocess.Popen([sys.executable, "-c", DRIVER, *args, "--from", "t3", "--stdin"], env=env, text=True,
                                   cwd=self.temp / "work", stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                   stderr=subprocess.STDOUT)
        process.stdin.write(json.dumps(stdin))
        process.stdin.close()
        self.addCleanup(process.stdout.close)
        self.addCleanup(process.wait)
        self.addCleanup(process.kill)
        return process

    def done(self, process):
        said = process.stdout.read()
        return process.wait(60), said

    def made(self):
        return [run for run in all_runs() if run.name not in self.before]

    def record(self):
        return from_t3.read(THREAD)

    def the_run(self):
        return Run(orch.home() / self.record()["run"])

    def messages(self, run=None):
        return (run or self.the_run()).rows("SELECT * FROM messages WHERE dest='orch' AND sender='user' ORDER BY id")

    def assert_one_live_run(self):
        live = [run for run in self.made() if run.get("status") == "active"]
        self.assertEqual([run.name for run in live], [self.record()["run"]])
        self.assertTrue(orch.panes.session_exists(live[0]))
        self.assertEqual(live[0].get("life"), 1)
        return live[0]


class ThreadFile(Case):
    def test_it_is_private_and_written_only_when_changed(self):
        self.assertIsNone(from_t3.read(THREAD))
        with from_t3.changing(THREAD) as record:
            record["heard"] = 3
        path = Path(from_t3.file_of(THREAD))
        self.assertEqual(path.parent, orch.home() / "t3-threads")
        self.assertEqual((stat.S_IMODE(path.parent.stat().st_mode), stat.S_IMODE(path.stat().st_mode)), (0o700, 0o600))
        self.assertEqual(from_t3.read(THREAD), {**from_t3.blank(THREAD), "heard": 3})
        before = path.stat().st_mtime_ns, path.stat().st_ino
        with from_t3.changing(THREAD):
            pass
        with self.assertRaises(KeyError), from_t3.changing(THREAD) as record:
            record["heard"] = 9
            raise KeyError
        self.assertEqual((path.stat().st_mtime_ns, path.stat().st_ino), before)
        path.write_text("{")
        with self.assertRaises(ValueError):  # It may name a run: never taken for a thread without one.
            from_t3.read(THREAD)

    def test_a_lock_held_is_not_had_twice(self):
        with from_t3.locked(THREAD, "start", wait=False) as first:
            with from_t3.locked(THREAD, "start", wait=False) as second, from_t3.locked(THREAD) as changes:
                self.assertEqual((first, second, changes), (True, False, True))

    def test_the_agent_loads_nothing_heavy_for_it(self):
        code = (f"import sys; sys.path.insert(0, {str(SCRIPTS)!r}); import from_t3\n"
                "with from_t3.changing('x') as record: record['heard'] = 1\n"
                "heavy = ('orch', 'store', 'supervisor', 'decisions', 'subprocess')\n"
                "print([name for name in heavy if name in sys.modules])")
        code = code.replace("import sys;", f"import os, sys; os.environ['CORTEX_ORCH_HOME'] = {str(orch.home())!r};")
        said = subprocess.run([sys.executable, "-I", "-c", code], text=True, capture_output=True, timeout=60)
        self.assertEqual(said.stdout.strip(), "[]", said.stderr)


class Start(Case):
    def test_the_thread_is_the_runs_lead_thread_before_it_is_live(self):
        said = self.start()
        self.assertEqual(self.code, 0, said)
        run = self.assert_one_live_run()
        first = (f"Run {run.name} started in {self.cwd}. Opus leads, up to 6 workers. T3's 'Full access' does not "
                 "apply: workers follow your Claude and Codex settings.")
        self.assertEqual(said.splitlines()[0], first)
        self.assertEqual(run.config["t3_thread"], {"id": THREAD, "project": "project-1"})
        self.assertEqual((run.config["goal"], run.config["cwd"]), ("fix the export", str(self.cwd)))
        self.assertIn("fix the export", (run.dir / "charter.md").read_text())
        threads = json.loads((run.dir / "t3" / "threads.json").read_text())
        lead = threads["lanes"]["lead"]
        self.assertEqual((threads["project"], lead["id"], lead["own"], lead["title"], len(lead["key"])),
                         ("project-1", THREAD, True, "", 32))
        self.assertEqual(json.loads((run.dir / "t3" / "lead.json").read_text()),
                         {"sessions": ["panoptes-1"], "session": "panoptes-1"})
        self.assertEqual(run.get("t3.said"), ["message-1"])
        self.assertIsNone(run.get("contacts"))
        self.assertEqual(run.get("want_orch"), {"why": "start"})

    def test_options_and_the_same_prompt_again(self):
        said = self.start("--max", "2", "--orch", "fable")
        self.assertIn("Fable leads, up to 2 workers", said)
        said = self.start()
        self.assertEqual(self.code, 0, said)
        self.assertIn("already there", said)
        self.assertEqual(len(self.made()), 1)

    def test_while_one_start_goes_on_another_gets_75(self):
        with from_t3.locked(THREAD, "start"):
            said = self.start()
        self.assertEqual((self.code, self.made()), (orch.NOT_YET, []), said)
        self.assertIn("being started", said)

    def test_two_starts_at_once_make_one_run(self):
        args = ("start", "--cwd", str(self.cwd))
        both = [self.process(*args, stdin=self.payload()) for _ in range(2)]
        ended = [self.done(one) for one in both]
        self.assertIn(sorted(code for code, _ in ended), ([0, 0], [0, orch.NOT_YET]), ended)
        self.assert_one_live_run()
        self.assertEqual(len(self.made()), 1)

    def cut(self, die):
        code, said = self.done(self.process("start", "--cwd", str(self.cwd), stdin=self.payload(), die=die))
        self.assertEqual(code, -signal.SIGKILL, said)

    def one_run_and_one_delivery(self):
        self.say("message-2", "and the import")
        self.assertEqual(self.code, 0)
        self.say("message-2", "and the import")
        self.assert_one_live_run()
        self.assertEqual([row["body"].splitlines()[0] for row in self.messages()], ["and the import"])

    def test_killed_before_the_thread_names_the_run(self):
        for die, left in (("checked", 0), ("made", 1), ("files", 1)):
            with self.subTest(die):
                self.cut(die)
                orphans = [run for run in self.made() if run.get("status") is None]
                self.assertEqual(len(orphans), left)
                self.assertFalse(self.record() and self.record()["run"])
                for orphan in orphans:  # Nothing brings it up, and it stands in nobody's way.
                    self.assertIn("did not finish", self.cli("resume", orphan.name))
                    self.assertIn("did not finish", self.say("message-9", run=orphan.name))
                    self.assertIn("not started", self.cli("list"))
                    self.cli("patrol")
                    self.assertIsNone(orphan.get("status"))
                    self.assertFalse(orch.panes.session_exists(orphan))
                    self.assertEqual(self.messages(orphan), [])
                self.start()
                self.assertEqual(self.code, 0)
                self.one_run_and_one_delivery()
                self.forget()

    def test_killed_after_the_thread_names_the_run(self):
        for die, status in (("linked", None), ("active", "active"), ("live", "active")):
            for way in ("start", "say", "patrol", "resume"):
                if way == "patrol" and status is None or die == "live" and way != "start":
                    continue
                with self.subTest(die=die, way=way):
                    self.cut(die)
                    run = self.the_run()
                    self.assertEqual(run.get("status"), status)
                    if way == "start":
                        self.assertIn("already there", self.start())
                    elif way == "patrol":
                        self.cli("patrol")
                    elif way == "resume":
                        self.cli("resume", run.name)
                    else:
                        self.say("message-2", "and the import")
                    self.assertEqual([one.name for one in self.made()], [run.name])
                    self.assertTrue(orch.panes.session_exists(run), way)
                    self.one_run_and_one_delivery() if way != "resume" else None
                    self.forget()

    def test_a_patrol_passes_over_a_run_that_ends_as_it_is_checked(self):
        for code, said in ((0, "No open runs to check."), (-9, "its check ended with -9")):
            with self.subTest(code), patch.object(orch.subprocess, "run",
                                                  lambda *a, **k: subprocess.CompletedProcess(a, code, "", "")):
                self.assertIn(said, self.cli("patrol"))

    def forget(self):
        """Back to a thread without a run, for the next case."""
        for run in self.made():
            orch.panes.tmux("kill-session", "-t", f"={run.config['session']}")
            self.before.add(run.name)
        for kind in ("json", "lock", "start"):
            Path(from_t3.file_of(THREAD, kind)).unlink(missing_ok=True)

    def test_a_cut_off_start_is_not_taken_for_the_folders_run(self):
        self.start()
        real = self.the_run()
        self.stop(1)
        self.forget()
        self.cut("files")  # Newer, in the same folder, and without a status.
        os.chdir(self.cwd)
        self.assertEqual(self.cli("resume").split()[:2], ["resumed", real.name])
        [orphan] = self.made()
        self.assertEqual((orphan.get("status"), orch.panes.session_exists(orphan)), (None, False))

    def test_a_thread_file_that_cannot_be_read_starts_nothing(self):
        with from_t3.changing(THREAD) as record:
            record["run"] = "some-run"
        Path(from_t3.file_of(THREAD)).write_text("{")
        self.assertIn("cannot be read, so nothing is started", self.start())
        self.assertEqual((self.code, self.made()), (1, []))

    def test_a_run_that_is_gone_is_not_replaced(self):
        with from_t3.changing(THREAD) as record:
            record["run"] = "no-such-run"
        self.assertIn("no longer on disk", self.start())
        self.assertEqual((self.code, self.made()), (1, []))


class Refusals(Case):
    def assert_refused(self, words, said):
        self.assertEqual((self.code, said.strip(), self.made()), (1, words, []))
        self.assertEqual(self.record()["refused"], words)
        self.assertIsNone(self.record()["run"])
        self.assertEqual([path for path in orch.home().iterdir() if path.name.startswith("project-")], [])

    def test_the_view_is_off(self):
        self.settings(t3="off")
        self.assert_refused(from_t3.VIEW_OFF, self.start())
        self.settings()
        self.start()  # The next message tries again.
        self.assertEqual((self.code, self.record()["refused"]), (0, None))

    def test_the_folder_is_not_trusted(self):
        claude = self.temp / "claude"
        claude.mkdir(exist_ok=True)
        (claude / ".claude.json").write_text(json.dumps({"projects": {}}))
        words = (f"Claude Code does not trust {self.cwd} yet. On that machine, run `claude` there once and accept, "
                 "then write here again.")
        self.assert_refused(words, self.start())
        with patch.object(orch.panes, "trusts", lambda agent, folder: False if agent == "codex" else True):
            said = self.start("--orch", "astra")
        self.assert_refused(words.replace("Claude Code", "Codex").replace("`claude`", "`codex`"), said)
        (claude / ".claude.json").write_text("not json")  # Unknown: it starts, and a dialog shows as "needs you".
        self.start()
        self.assertEqual(self.code, 0)

    def tapped(self, **more):
        """What the thread's card showed, with the user's yes to it."""
        card = self.record()["trust"]
        return {**{name: card[name] for name in ("agent", "folder", "digest")}, "request": "request-1", **more}

    def test_a_yes_to_the_folder_as_it_was_shown_starts_the_run(self):
        claude = self.temp / "claude"
        claude.mkdir(exist_ok=True)
        (claude / ".claude.json").write_text(json.dumps({"projects": {}}))
        (self.cwd / ".mcp.json").write_text("{}")
        self.start()
        self.assertIn(".mcp.json", self.record()["trust"]["brings"])
        yes = self.tapped()
        for wrong in ({"agent": "codex"}, {"folder": str(self.temp)}, {"digest": "0" * 64}):
            self.start(trust={**yes, **wrong})
            self.assertEqual((self.code, self.made()), (1, []), wrong)
        (self.cwd / ".claude").mkdir()
        (self.cwd / ".claude" / "settings.json").write_text("{}")
        self.start(trust=yes)  # It brings more than the card said.
        self.assertEqual((self.code, self.made()), (1, []))
        yes = self.tapped()
        self.assertEqual("", "" if self.start(trust=yes) and self.code == 0 else "not started")
        run = self.assert_one_live_run()
        self.assertEqual({name: yes[name] for name in ("agent", "folder", "digest")}, run.config["lead_trust"])
        self.assertIsNone(self.record()["trust"])
        self.assertIn("request-1", run.rows("SELECT body FROM events WHERE kind='trust'")[0]["body"])
        self.assertEqual({"projects": {}}, json.loads((claude / ".claude.json").read_text()))  # Claude's to write.

    def test_a_yes_for_codex_lets_it_lead(self):
        with patch.object(orch, "programs_here", lambda: {"claude": "/bin/claude", "codex": "/bin/codex"}), \
                patch.object(orch.panes, "codex_trusts", lambda folder: False), \
                patch.object(orch.panes, "trusts", lambda agent, folder: agent != "codex"):
            self.start("--orch", "astra")
            self.assertEqual((self.code, self.record()["trust"]["agent"]), (1, "codex"))
            said = self.start("--orch", "astra", trust=self.tapped())
        self.assertEqual(self.code, 0, said)
        self.assertEqual("astra", self.assert_one_live_run().config["orch"]["pool"])

    def test_the_home_folder_gets_no_card(self):
        claude = self.temp / "claude"
        claude.mkdir(exist_ok=True)
        (claude / ".claude.json").write_text(json.dumps({"projects": {}}))
        with patch.dict(os.environ, {"HOME": str(self.cwd)}):
            self.start()
        self.assertEqual((self.code, self.record()["trust"], self.made()), (1, None, []))

    def test_a_yes_of_another_shape_is_refused(self):
        good = {"agent": "claude", "folder": "/a", "digest": "d", "request": "r"}
        for bad in ("/", None, {}, {**good, "more": 1}, {**good, "agent": "sh"}, {**good, "digest": 1}, {**good, "request": "-x"}):
            self.assertIn("`trust` is not what it should be", self.start(trust=bad))
            self.assertEqual((self.code, self.made()), (1, []))

    def test_a_folder_of_no_project_names_the_parent_that_can_be_trusted_once(self):
        claude = self.temp / "claude"
        claude.mkdir(exist_ok=True)
        (claude / ".claude.json").write_text(json.dumps({"projects": {}}))
        parent = self.temp / "t3" / "scratch"
        self.cwd = parent / "2026-01-01-make-a-list-0a1b2c3d"
        self.cwd.mkdir(parents=True)
        with patch.dict(os.environ, {"T3CODE_HOME": str(self.temp / "t3")}):
            said = from_t3.NOT_TRUSTED_SCRATCH.format(program="Claude Code", folder=self.cwd, command="claude", parent=parent)
            self.assert_refused(said, self.start())
            self.assertIn(f"run `claude` once in {parent} and accept", said)
            self.assertIn("every folder under", said)
            (self.cwd / ".git").mkdir()  # A parent's trust does not cover a repository: the folder itself is named.
            self.assert_refused(f"Claude Code does not trust {self.cwd} yet. On that machine, run `claude` there once and "
                                "accept, then write here again.", self.start())

    def test_a_program_is_missing(self):
        with patch.object(orch, "programs_here", lambda: {"claude": "fake"}):
            said = self.start("--orch", "astra")
        self.assert_refused("`codex` was not found, so Astra cannot lead. Pick another leader in a new thread, or "
                            "install it.", said)
        which = orch.shutil.which
        with patch.object(orch.shutil, "which", lambda name: None if name == "tmux" else which(name)):
            said = self.start()
        self.assert_refused(from_t3.NO_TMUX, said)

    def test_there_is_not_enough_memory(self):
        self.settings(memory={"reserve_mb": 768, "pane_mb": 350})
        with patch.object(orch.capacity, "memory", lambda: (600 * orch.capacity.MB, 4096 * orch.capacity.MB)):
            said = self.start()
        open_ = next(iter(self.before))
        self.assert_refused(f"Not enough memory: 600 MB free, a run needs about 1,500. Open now: {open_}. Stop one, or "
                            "try later.", said)

    def test_anything_else_is_its_own_first_line(self):
        said = self.start("--orch", "nobody")
        self.assert_refused(said.strip(), said)
        self.assertIn("No pool nobody", said)

    def test_who_types_it_and_what_comes_with_it(self):
        def none(words, said):
            self.assertEqual((self.code, self.made(), self.record()), (1, [], None), said)
            self.assertIn(words, said)

        none("T3's own agent", self.start(pane="orch-g1"))
        for mark in ("CLAUDECODE", "CODEX_THREAD_ID", "AI_AGENT", "CORTEX_ORCH_RUN", "CORTEX_ORCH_PANE"):
            with patch.dict(os.environ, {mark: "1"}):
                none("T3's own agent", self.start())
        for stray in (("--trust", str(self.cwd)), ("do it",), ("--limit", "opus=1M"), ("--one-vendor",),
                      ("--model", "x"), ("--use", "fable"), ("--attach",), ("--long",), ("--size", "small")):
            none("does not take", self.start(*stray))
        none("goes with --from t3", self.cli("start", "goal", "--stdin"))
        none("add --stdin", self.cli("start", "--from", "t3", "--cwd", str(self.cwd)))
        for cwd in ("relative", str(self.temp / "nowhere"), ""):
            none("--cwd", self.t3("start", "--cwd", cwd, stdin=self.payload()))
        for bad in (b"not json", b"[]", b"[" * 100000):
            none("stdin", self.start(stdin=bad))
        for name, value in (("thread", "-rf"), ("thread", ""), ("thread", "a b"), ("thread", 7), ("thread", "x" * 201),
                            ("project", ["p"]), ("session", "a\nb"), ("goal", "  "), ("goal", "x" * 200_001),
                            ("goal", "\ud800"), ("messages", []), ("messages", "message-1"), ("messages", [1])):
            none(f"`{name}`", self.start(stdin={**self.payload(), name: value}))
        none("exactly these fields", self.start(stdin={**self.payload(), "trusted": "/"}))


class TrustNote(Case):
    """What the thread says of a folder Codex does not trust."""

    def started(self, **more):
        with patch.object(orch, "programs_here", lambda: {"claude": "/bin/claude", "codex": "/bin/codex"}), \
                patch.object(orch.panes, "codex_trusts", lambda folder: False), \
                patch.object(orch.panes, "trusts", lambda agent, folder: True), \
                patch.object(orch.trust, "why_not", lambda *a: None):
            self.settings(**more)
            return self.start(messages=["m1"])

    def test_one_plain_sentence(self):
        output = self.started()
        self.assertIn("Codex does not trust this folder yet, so the lead is asked to answer that for its Codex "
                      "workers.", output)
        self.assertNotIn("orch is asked", output)
        self.assertNotIn("A Codex orch", output)

    def test_none_when_no_codex_worker_can_run(self):
        pools = json.loads((SCRIPTS.parent / "assets" / "pools.json").read_text())["pools"]
        output = self.started(pools={name: None for name, pool in pools.items() if pool.get("agent") == "codex"
                                     } | {"spare": {"agent": "codex", "model": "m", "off": True}})
        self.assertIn("started in", output)
        self.assertNotIn("Codex does not trust", output)


class Say(Case):
    def setUp(self):
        super().setUp()
        self.start()
        self.run_two = self.the_run()

    def test_one_message_one_delivery_and_equal_words_are_two(self):
        said = self.say("message-2", "go on")
        self.assertIn(f"sent to orch in {self.run_two.name}", said)
        self.assertEqual(self.say("message-2", "go on").strip(), "already delivered")
        self.say("message-3", "go on")
        rows = self.messages()
        under = orch.decisions.reminder(self.run_two, from_t3=True)
        self.assertEqual([row["body"] for row in rows], [f"go on{under}"] * 2)
        ids = [row["id"] for row in rows]
        self.assertEqual((self.run_two.get("relayed"), self.run_two.get("t3.typed")), (ids, ids))
        self.assertEqual(self.run_two.get("t3.said"), ["message-1", "message-2", "message-3"])
        self.assertIsNone(self.run_two.get("contacts"))

    def test_only_the_last_500_ids_are_kept(self):
        self.run_two.set("t3.said", [f"m{number}" for number in range(500)])
        self.say("next")
        said = self.run_two.get("t3.said")
        self.assertEqual((len(said), said[0], said[-1]), (500, "m1", "next"))

    def test_two_agents_deliver_it_once(self):
        args = ("say", "orch", "--run", self.run_two.name)
        stdin = {"message": "message-2", "text": "go on", "files": [], "resume": False}
        ended = [self.done(one) for one in [self.process(*args, stdin=stdin) for _ in range(2)]]
        self.assertEqual([code for code, _ in ended], [0, 0], ended)
        self.assertEqual(sum("already delivered" in said for _, said in ended), 1, ended)
        self.assertEqual(len(self.messages()), 1)

    def cut(self, die, resume=False):
        stdin = {"message": "message-2", "text": "go on", "files": [], "resume": resume}
        code, said = self.done(self.process("say", "orch", "--run", self.run_two.name, stdin=stdin, die=die))
        self.assertEqual(code, -signal.SIGKILL, said)

    def test_killed_after_the_delivery_is_on_record(self):
        self.cut("delivered")
        self.assertEqual(self.say("message-2", "go on").strip(), "already delivered")
        self.assertEqual((self.code, len(self.messages())), (0, 1))

    def test_a_resume_cut_off_is_finished_by_the_same_message_only(self):
        for die, life in (("delivered", 2), ("resumed", 3)):
            with self.subTest(die):
                self.stop(self.run_two.get("life"), request=die)
                self.run_two.set("t3.said", [])
                self.cut(die, resume=True)
                self.say("message-2", "go on", resume=True)
                run = self.run_two
                self.assertEqual((self.code, run.get("status"), run.get("t3.resume")), (0, "active", None))
                self.assertTrue(orch.panes.session_exists(self.run_two))
                self.assertGreaterEqual(self.run_two.get("life"), life)
        self.assertEqual(len(self.messages()), 2)
        life = self.run_two.get("life")
        self.stop(life, request="later")
        self.say("message-2", "go on", resume=True)  # It was resumed for once, so it does not undo a later stop.
        self.assertEqual(self.run_two.get("status"), "stopped")

    def test_a_stop_overtakes_a_resume_that_was_cut_off(self):
        self.stop(1)
        self.cut("delivered", resume=True)
        self.cli("stop", self.run_two.name)
        self.say("message-2", "go on", resume=True)
        self.assertEqual((self.code, self.run_two.get("status")), (0, "stopped"))

    def test_a_stopped_run_is_taken_up_only_when_asked(self):
        self.stop(1)
        self.say("message-2", "go on")
        self.assertEqual(self.run_two.get("status"), "stopped")
        said = self.say("message-3", "now", resume=True)
        self.assertEqual((self.code, self.run_two.get("status"), self.run_two.get("life")), (0, "active", 2), said)
        self.say("message-4", "more", resume=True)  # Already running: its life stays.
        self.assertEqual(self.run_two.get("life"), 2)

    def test_it_uses_the_runs_own_path(self):
        self.run_two.set("heartbeat", 0)
        seen = []
        with patch.object(orch, "ensure_supervisor", lambda run: seen.append(os.environ["PATH"]) or ""), \
                patch.dict(os.environ, {"PATH": "/usr/bin:/bin"}):
            self.say("message-2")
        self.assertEqual(seen, [self.run_two.config["path"]])

    def test_attachments_come_apart_from_the_words(self):
        folder = self.temp / "t3home" / "userdata" / "attachments"
        path = str(folder / f"{THREAD}-1-txt.txt")
        self.say("message-2", "see [notes.txt](t3-context://a)", files=[path])
        self.assertEqual(self.messages()[-1]["body"], f"see [notes.txt](t3-context://a)\n(Attached in T3: {path})"
                         + orch.decisions.reminder(self.run_two, from_t3=True))
        for bad in ("/etc/passwd", f"{folder}/../x", "relative.txt", f"{folder}/a\nb", f"{folder}/sub/x"):
            said = self.say("message-3", files=[bad])
            self.assertIn("`files`", said, bad)
            self.assertEqual(self.code, 1)
        self.assertEqual(len(self.messages()), 1)

    def test_what_is_refused(self):
        name = self.run_two.name
        good = {"message": "message-2", "text": "go on", "files": [], "resume": False}
        for words, args, pane in (("T3's own agent", ("say", "orch", "--run", name), "orch-g1"),
                                  ("say orch --from t3", ("say", "T1", "--run", name), None),
                                  ("say orch --from t3", ("say", "orch"), None),
                                  ("does not take", ("say", "orch", "more words", "--run", name), None),
                                  ("does not take", ("say", "orch", "--now", "--run", name), None),
                                  ("No run named", ("say", "orch", "--run", "nothing"), None)):
            self.assertIn(words, self.t3(*args, stdin=good, pane=pane))
            self.assertEqual(self.code, 1)
        with patch.dict(os.environ, {"CLAUDECODE": "1"}):
            self.assertIn("T3's own agent", self.say("message-2"))
        for name_, value in (("resume", 1), ("text", "x" * 60_001), ("message", ""), ("files", "a")):
            self.assertIn(f"`{name_}`", self.t3("say", "orch", "--run", name, stdin={**good, name_: value}))
        self.assertIn("no words", self.say("message-2", "  "))
        self.settings(t3="off")
        self.assertEqual(self.say("message-2").strip(), from_t3.NOT_PASSED)
        self.assertEqual(self.messages(), [])


class Stop(Case):
    def setUp(self):
        super().setUp()
        self.start()
        self.run_two = self.the_run()

    def stopped(self):
        return self.run_two.get("status") == "stopped" and not orch.panes.session_exists(self.run_two)

    def test_the_same_tap_twice_stops_once(self):
        for _ in range(2):
            self.assertIn("stopped", self.stop(1))
            self.assertEqual(self.code, 0)
            self.assertTrue(self.stopped())
        self.assertEqual(len(self.run_two.rows("SELECT id FROM events WHERE kind='run' AND body='stopped'")), 1)

    def test_a_card_from_before_a_resume_stops_nothing(self):
        self.stop(1)
        self.cli("resume", self.run_two.name)
        for life, request in ((1, "request-1"), (1, "request-2"), (2, "request-1")):
            self.assertEqual(self.stop(life, request).strip(), "Not stopped: the run was resumed since.")
            self.assertEqual((self.code, self.run_two.get("status")), (1, "active"))
        self.stop(2, "request-3")
        self.assertTrue(self.stopped())

    def test_the_engine_bringing_a_run_back_is_no_new_life(self):
        with orch.contextlib.redirect_stdout(orch.io.StringIO()):
            orch.resume(self.run_two, by_user=False)
        self.assertEqual(self.run_two.get("life"), 1)

    def test_a_run_from_before_counts_as_life_0(self):
        self.run_two.db.execute("DELETE FROM kv WHERE key='life'")
        self.assertIn("stopped", self.stop(0))
        self.assertTrue(self.stopped())

    def test_killed_after_the_stop_is_on_record(self):
        self.run_two.set_pane("w1", status="idle") if self.run_two.pane("w1") else None
        stdin = {"life": 1, "request": "r"}
        code, said = self.done(self.process("stop", self.run_two.name, stdin=stdin, die="stopped"))
        self.assertEqual(code, -signal.SIGKILL, said)
        self.assertEqual(self.run_two.get("status"), "stopped")
        self.assertTrue(orch.panes.session_exists(self.run_two))
        self.stop(1, "r")
        self.assertEqual(self.code, 0)
        self.assertTrue(self.stopped())

    def test_what_is_refused(self):
        for bad in ({"life": "1", "request": "r"}, {"life": True, "request": "r"}, {"life": 1, "request": ""},
                    {"life": 1}):
            self.t3("stop", self.run_two.name, stdin=bad)
            self.assertEqual(self.code, 1, bad)
        with patch.dict(os.environ, {"CLAUDECODE": "1"}):
            self.assertIn("T3's own agent", self.stop(1))
        self.assertIn("orch stop RUN", self.t3("stop", stdin={"life": 1, "request": "r"}))
        self.assertEqual(self.run_two.get("status"), "active")


if __name__ == "__main__":
    unittest.main()
