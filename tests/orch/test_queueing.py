"""Queueing work: who may write code, what a new task waits behind, trust asked early, and briefs that change."""

import io
import json
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import test_engine
from test_engine import debate, orch, panes

import claims  # noqa: E402
from store import Run  # noqa: E402

# test_engine removes its base class from the module, so take it from a child.
EngineTest = test_engine.MailTests.__base__

BRIEF = "This brief has enough words in it to pass the check for thin briefs. DO: report\n"


class QueueTest(EngineTest):
    """Nothing is started unless a test ticks, so queued work stays queued."""

    def brief(self, text=BRIEF):
        path = self.temp / "brief.md"
        path.write_text(text)
        return str(path)

    def queue(self, *extra, pool="sonnet", text=BRIEF):
        why = ("--why", "a judgement") if pool in ("opus", "astra") else ()
        return self.cli("add", "a task", "--pool", pool, "--brief", self.brief(text), *why, *extra)

    def num(self, said):
        return int(said.split()[0][1:])

    def git(self, folder, *args):
        subprocess.run(["git", "-C", str(folder), "-c", "user.name=t", "-c", "user.email=t@t", *args],
                       check=True, capture_output=True)

    def repo(self, folder):
        folder.mkdir(parents=True, exist_ok=True)
        self.git(folder, "init", "-q")
        self.git(folder, "commit", "-q", "--allow-empty", "-m", "one")
        return folder


class WorkKindTests(QueueTest):
    def test_an_explicit_kind_and_an_invalid_kind(self):
        num = self.num(self.queue("--work", "fix"))
        task = self.run_.task(num)
        self.assertEqual((task["work_kind"], task["work_by"]), ("fix", "lead"))
        with self.assertRaises(SystemExit) as error:
            self.queue("--work", "invented")
        self.assertEqual(error.exception.code, 2)
        self.assertEqual(len(self.run_.tasks()), 1)

    def test_default_kinds_follow_the_pool_and_prerequisites(self):
        build = self.num(self.queue())
        cases = ((build, "build"), (self.num(self.queue(pool="haiku")), "find"),
                 (self.num(self.queue(pool="opus")), "plan"),
                 (self.num(self.queue("--after", f"T{build}", pool="opus")), "review"))
        for num, kind in cases:
            task = self.run_.task(num)
            self.assertEqual((task["work_kind"], task["work_by"]), (kind, "default"))

    def test_engine_checks_and_debate_stages_get_kinds(self):
        debate.open_debate(self.run_, None, "Review this made-up subject.", 0)
        check, = self.run_.tasks()
        self.assertEqual((check["kind"], check["work_kind"], check["work_by"]), ("attack", "review", "default"))
        for stage, kind in (("defend", "review"), ("judge", "judge")):
            num = self.run_.add_task(stage, "a debate brief", "opus", check["cwd"], kind=stage, debate=1)
            task = self.run_.task(num)
            self.assertEqual((task["work_kind"], task["work_by"]), (kind, "default"))

    def test_launch_and_status_record_the_latest_pane_without_setting_overrides(self):
        num = self.num(self.queue())
        pool = self.run_.config["pools"]["sonnet"]

        def start():
            with patch.object(panes, "place", return_value="%9"):
                self.watch.start(self.run_.task(num), pool)
            return self.run_.task(num)["pane"]

        def status(pane, data):
            with patch("sys.stdin", io.StringIO(json.dumps(data))):
                self.cli("_status", pane=pane)
            self.assertEqual(self.code, 0)

        def recorded():
            task = self.run_.task(num)
            self.assertIsNone(task["model"])
            self.assertIsNone(task["effort"])
            return task["ran_model"], task["ran_effort"]

        first = start()
        defaults = pool["model"], pool["effort"]
        self.assertEqual(recorded(), defaults)
        status(first, {"model": {"display_name": "A model label"}, "effort": {"level": "high"}})
        self.assertEqual(recorded(), (pool["model"], "high"))
        status(first, {"model": {"id": "claude-example"}})
        self.assertEqual(recorded(), ("claude-example", "high"))

        self.run_.set_task(num, status="queued")
        second = start()
        self.assertNotEqual(first, second)
        status(first, {"model": {"id": "old-model"}, "effort": {"level": "high"}})
        self.assertEqual(recorded(), defaults)


class WorkMigrationTests(unittest.TestCase):
    def test_opening_an_old_database_adds_the_columns(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder)
            (path / "run.json").write_text("{}")
            with sqlite3.connect(path / "state.db") as db:
                db.execute("CREATE TABLE tasks (num INTEGER PRIMARY KEY, title TEXT, wake_room REAL)")
                db.execute("INSERT INTO tasks VALUES (1, 'an old task', NULL)")
            db.close()
            run = Run(path)
            try:
                task = run.task(1)
                self.assertEqual(task["title"], "an old task")
                for column in ("work_kind", "work_by", "ran_model", "ran_effort"):
                    self.assertIsNone(task[column])
            finally:
                run.db.close()


class ThinkingPoolTests(QueueTest):
    def setUp(self):
        super().setUp()
        self.repo(self.temp / "work")

    def test_a_thinking_pool_writes_no_code_unless_told_to(self):
        said = self.queue("--worktree", pool="opus")
        self.assertEqual(self.code, 1)
        self.assertIn("--hard", said)
        self.assertEqual(self.run_.tasks(), [])
        self.assertIn("queued in opus", self.queue("--worktree", "--hard", pool="opus"))
        self.assertIn("queued in opus", self.queue(pool="opus"))  # Deciding in the project is still fine.

    def test_it_may_when_no_doing_model_is_usable(self):
        for agent in ("claude", "codex"):
            self.run_.set(f"signed_out.{agent}", {"at": time.time()})
        self.assertIn("queued in opus", self.queue("--worktree", pool="opus"))

    def test_a_pool_scaled_to_nothing_builds_nothing(self):
        self.run_.set("pool_max", {name: 0 for name, pool in self.run_.config["pools"].items() if pool["class"] == "do"})
        self.assertIn("queued in opus", self.queue("--worktree", pool="opus"))


    def test_a_provider_builds_for_as_long_as_it_is_given_workers(self):
        for percent, builds in ((85, True), (89, True), (90, False)):
            for agent in ("claude", "codex"):
                found = {"five_hour": {"used_percentage": percent}}
                self.set_usage(agent, found)
            self.queue("--worktree", pool="opus")
            self.assertEqual(self.code, 1 if builds else 0, percent)


class BatchTests(QueueTest):
    NOTE = "One review of the batch"

    def test_a_second_thinking_check_suggests_one_review(self):
        first = self.num(self.queue("--check", "auto"))
        self.assertNotIn(self.NOTE, self.queue("--check", "haiku"))  # A doing model's check is cheap.
        self.assertNotIn(self.NOTE, self.queue())
        said = self.queue("--check", "auto")
        third = self.num(said)
        self.assertIn(self.NOTE, said)
        self.assertIn(f"--pool astra --why \"...\" --after T{first},T{third}", said)

    def test_a_check_already_run_or_closed_does_not_count(self):
        first = self.num(self.queue("--check", "opus"))
        self.run_.set_task(first, status="review")  # Reported and checked: nothing left to save.
        self.assertNotIn(self.NOTE, self.queue("--check", "opus"))
        second = self.num(self.queue("--check", "opus"))
        self.run_.set_task(first, status="cancelled")
        self.run_.set_task(second, status="accepted")
        self.run_.set_task(second - 1, status="cancelled")
        self.assertNotIn(self.NOTE, self.queue("--check", "opus"))


class TrustTests(QueueTest):
    def setUp(self):
        super().setUp()
        self.other = self.repo(self.temp / "outside" / "repo")

    def claude_knows(self, *folders):
        config = self.temp / "claude"
        config.mkdir(exist_ok=True)
        entries = {str(folder.resolve()): {"hasTrustDialogAccepted": True} for folder in folders}
        (config / ".claude.json").write_text(json.dumps({"projects": entries}))

    def codex_knows(self, *folders):
        config = self.temp / "codex"
        config.mkdir(exist_ok=True)
        (config / "config.toml").write_text("".join(
            f'[projects."{folder.resolve()}"]\ntrust_level = "trusted"\n' for folder in folders))

    def needs(self):
        return {key: text for key, text in self.run_.get("needs", {}).items() if key.startswith("trust ")}

    def test_an_untrusted_folder_is_asked_about_when_queued(self):
        self.claude_knows(self.temp / "outside")  # A parent does not cover a repository inside it.
        said = self.queue("--cwd", str(self.other))
        self.assertIn("queued in sonnet", said)
        key = f"trust {self.other.resolve()}"
        self.assertEqual(list(self.needs()), [key])
        self.assertIn(self.needs()[key], said)

    def test_more_work_there_does_not_alert_again(self):
        self.claude_knows()
        self.queue("--cwd", str(self.other))
        alerts = len(self.run_.get("alerts", []))
        self.assertIn("does not trust", self.queue("--cwd", str(self.other)))
        self.assertEqual(len(self.run_.get("alerts", [])), alerts)

    def test_codex_trust_of_the_folder_itself_is_enough(self):
        sub = self.other / "sub"
        sub.mkdir()
        self.codex_knows(sub)
        self.queue("--cwd", str(sub), pool="sol")
        self.assertEqual(self.needs(), {})

    def test_a_provider_asked_for_meanwhile_keeps_the_need(self):
        self.claude_knows()
        self.codex_knows()
        self.queue("--cwd", str(self.other))
        self.claude_knows(self.other)
        folder, real = str(self.other.resolve()), panes.trusts

        def another_is_queued(agent, where):
            self.run_.set("trust", {folder: ["claude", "codex"]})
            return real(agent, where)

        with patch.object(panes, "trusts", another_is_queued):
            self.watch.tidy_needs()
        self.assertTrue(self.needs())

    def test_the_need_goes_once_trust_is_given_and_not_before(self):
        self.claude_knows()
        self.queue("--cwd", str(self.other))
        self.watch.tidy_needs()
        self.assertTrue(self.needs())
        (self.temp / "claude" / ".claude.json").write_text("{half written")
        self.watch.tidy_needs()
        self.assertTrue(self.needs())  # Not knowing is not trust.
        self.claude_knows(self.other)
        self.watch.tidy_needs()
        self.assertEqual(self.needs(), {})
        self.assertEqual(self.run_.get("trust"), {})

    def test_the_need_goes_with_the_last_open_work_there(self):
        self.claude_knows()
        elsewhere = self.repo(self.temp / "outside" / "second")
        first = self.num(self.queue("--cwd", str(self.other)))
        second = self.num(self.queue("--cwd", str(self.other)))
        self.queue("--cwd", str(elsewhere))
        self.run_.set_task(first, status="cancelled")
        self.watch.tidy_needs()
        self.assertEqual(len(self.needs()), 2)  # The second task still waits for it.
        self.run_.set_task(second, status="accepted")
        self.watch.tidy_needs()
        self.assertEqual(list(self.needs()), [f"trust {elsewhere.resolve()}"])
        self.assertEqual(list(self.run_.get("trust")), [str(elsewhere.resolve())])
        self.queue("--cwd", str(self.other))  # New work there asks again.
        self.watch.tidy_needs()
        self.assertEqual(len(self.needs()), 2)

    def test_a_started_worktree_task_keeps_the_need_of_its_repository(self):
        self.claude_knows()
        num = self.num(self.queue("--cwd", str(self.other), "--worktree"))
        linked = self.temp / "linked"
        self.git(self.other, "worktree", "add", "-q", "-b", "side", str(linked))
        self.run_.set_task(num, status="running", cwd=str(linked))
        self.watch.tidy_needs()
        self.assertTrue(self.needs())

    def test_both_providers_must_be_trusted(self):
        self.claude_knows()
        self.codex_knows()
        self.queue("--cwd", str(self.other))
        said = self.queue("--cwd", str(self.other), pool="sol")
        self.assertIn("`claude` and `codex`", said)
        self.claude_knows(self.other)
        self.watch.tidy_needs()
        self.assertTrue(self.needs())
        self.codex_knows(self.other)
        self.watch.tidy_needs()
        self.assertEqual(self.needs(), {})

    def test_codex_is_asked_about_too(self):
        self.codex_knows()
        self.queue("--cwd", str(self.other), pool="sol")
        self.assertIn("`codex`", next(iter(self.needs().values())))

    def test_a_worktree_is_asked_about_its_main_repository(self):
        self.claude_knows()
        linked = self.temp / "linked"
        self.git(self.other, "worktree", "add", "-q", "-b", "side", str(linked))
        self.queue("--cwd", str(linked), "--worktree")
        self.assertEqual(list(self.needs()), [f"trust {self.other.resolve()}"])

    def test_nothing_is_said_when_trusted_unknown_or_the_runs_own(self):
        self.queue("--cwd", str(self.other))  # No settings file at all.
        self.queue("--cwd", str(self.other), pool="sol")
        self.claude_knows()
        self.repo(self.temp / "work")
        self.queue()
        (self.temp / "work" / "sub").mkdir()
        self.queue("--cwd", str(self.temp / "work" / "sub"))
        self.claude_knows(self.other)
        self.queue("--cwd", str(self.other))
        plain = self.temp / "outside" / "plain"
        plain.mkdir()
        self.claude_knows(self.temp / "outside")  # A parent does cover a plain folder.
        self.queue("--cwd", str(plain))
        self.assertEqual(self.needs(), {})
        self.assertIs(panes.claude_trusts(plain), True)

    def test_the_settings_file_is_only_read(self):
        self.claude_knows()
        path = self.temp / "claude" / ".claude.json"
        before = path.read_bytes(), path.stat().st_mtime_ns
        self.queue("--cwd", str(self.other))
        self.watch.tidy_needs()
        self.assertEqual((path.read_bytes(), path.stat().st_mtime_ns), before)


    def codex_need(self, *subs):
        """Codex work queued in these folders of a repository it does not know yet."""
        self.codex_knows()
        folders = [self.other / sub for sub in subs]
        for folder in folders:
            folder.mkdir(exist_ok=True)
            self.queue("--cwd", str(folder), pool="sol")
        self.assertEqual(list(self.needs()), [f"trust {self.other.resolve()}"])
        return folders

    def test_trusting_the_folder_asked_about_ends_the_need(self):
        sub, = self.codex_need("sub")
        self.codex_knows(sub)
        self.watch.tidy_needs()
        self.assertEqual(self.needs(), {})
        self.assertEqual(self.run_.get("trust"), {})

    def test_every_folder_asked_about_must_be_trusted(self):
        sub, more = self.codex_need("sub", "more")
        self.codex_knows(sub)
        self.watch.tidy_needs()
        self.assertTrue(self.needs())
        self.codex_knows(sub, more)
        self.watch.tidy_needs()
        self.assertEqual(self.needs(), {})

    def test_trusting_the_repository_covers_the_folders_in_it(self):
        self.codex_need("sub", "more")
        self.codex_knows(self.other)
        self.watch.tidy_needs()
        self.assertEqual(self.needs(), {})

    def test_a_need_on_record_in_the_old_shape_still_goes(self):
        self.codex_need("sub")
        self.run_.set("trust", {str(self.other.resolve()): ["codex"]})
        self.codex_knows(self.other)
        self.watch.tidy_needs()
        self.assertEqual(self.needs(), {})

    def odd_claude(self):
        root = str(self.other.resolve())
        return ["[]", '"text"', '{"projects": []}', '{"projects": null}', json.dumps({"projects": {root: "x"}}),
                json.dumps({"projects": {root: {"hasTrustDialogAccepted": "yes"}}})]

    def odd_codex(self):
        root = self.other.resolve()
        return ["projects = ['x']", "projects = 1", f'projects."{root}" = "x"', f'[projects."{root}"]\ntrust_level = 1\n']

    def settings(self, agent, text):
        config = self.temp / agent
        config.mkdir(exist_ok=True)
        (config / {"claude": ".claude.json", "codex": "config.toml"}[agent]).write_text(text)

    def test_settings_of_another_shape_are_unknown(self):
        for agent, texts in (("claude", self.odd_claude()), ("codex", self.odd_codex())):
            for text in texts:
                with self.subTest(agent=agent, text=text):
                    self.settings(agent, text)
                    self.assertIsNone(panes.trusts(agent, self.other))
                    said = self.queue("--cwd", str(self.other), pool={"claude": "sonnet", "codex": "sol"}[agent])
                    self.assertEqual(self.code, 0, said)
                    self.assertEqual(self.needs(), {})
        self.assertIs(panes.codex_trusts(self.other), False)  # Unsure about starting there means no.

    def test_an_odd_entry_for_another_folder_changes_nothing(self):
        self.codex_knows(self.other)
        with open(self.temp / "codex" / "config.toml", "a") as handle:
            handle.write('[projects."/elsewhere"]\ntrust_level = 1\n')
        self.assertIs(panes.trusts("codex", self.other), True)

    def test_a_need_waits_while_the_settings_have_another_shape(self):
        self.codex_need("sub")
        self.settings("codex", "projects = ['x']")
        self.watch.tidy_needs()
        self.assertTrue(self.needs())

    def test_a_failing_trust_note_does_not_fail_an_add_that_has_queued(self):
        with patch.object(panes, "trusts", side_effect=RuntimeError("no git")):
            said = self.queue("--cwd", str(self.other))
        self.assertEqual(self.code, 0, said)
        self.assertIn("queued in sonnet", said)
        self.assertEqual(len(self.run_.tasks()), 1)


class ReviseTests(QueueTest):
    def test_a_lone_dash_reads_the_feedback_from_standard_input(self):
        num = self.num(self.queue())
        for typed, code in (("Add the missing test.\n", 0), (" \n", 1)):
            self.run_.set_task(num, status="review")
            with patch.object(sys, "stdin", io.StringIO(typed)):
                said = self.cli("revise", f"T{num}", "-")
            self.assertEqual(self.code, code, said)
        self.assertEqual((self.run_.task_dir(num) / "feedback.md").read_text(), "Add the missing test.\n")


class EditTests(QueueTest):
    NEW = "A different brief that is also long enough to pass the check for thin briefs.\n"
    TRAP = ("Keep this.\n\n## Builds on\n\nRead these first:\nmine\n\n## Where things go\n\nalso mine, and this "
            "sentence is long enough to pass the thin check.\n")

    def read(self, num):
        return (self.run_.task_dir(num) / "brief.md").read_text()

    def edit(self, num, text):
        return self.cli("edit", f"T{num}", "--brief", self.brief(text))

    def test_the_brief_changes_and_what_add_wrote_stays(self):
        num = self.num(self.queue("--out", "made.txt"))
        tail = self.read(num)[len(BRIEF.rstrip()):]
        self.assertIn("made.txt", tail)
        self.assertIn(f"T{num} has the new brief", self.edit(num, self.NEW))
        self.assertEqual(self.read(num), self.NEW.rstrip() + tail)

    def test_headings_of_the_users_own_do_not_cut(self):
        first = self.num(self.queue())
        second = self.num(self.queue("--after", f"T{first}", text=self.TRAP))
        tail = self.read(second)[len(self.TRAP.rstrip()):]
        self.assertIn(f"- T{first}", tail)
        self.edit(second, self.TRAP)
        self.assertEqual(self.read(second), self.TRAP.rstrip() + tail)
        self.edit(second, self.NEW)
        self.assertEqual(self.read(second), self.NEW.rstrip() + tail)

    def test_it_is_refused_once_the_task_has_started(self):
        num = self.add("idle")
        self.until(lambda: self.status(num) == "running", "it starts")
        said = self.edit(num, self.NEW)
        self.assertEqual(self.code, 1)
        self.assertIn("orch say", said)
        self.assertIn("orch revise", said)
        self.assertNotIn("different", self.read(num))
        self.run_.set_task(num, status="queued")  # Sent back: queued again, but not new.
        self.edit(num, self.NEW)
        self.assertEqual(self.code, 1)

    def test_it_is_refused_for_a_session_with_no_pane(self):
        num = self.num(self.queue())
        before = self.read(num)
        self.run_.set_task(num, session="previous", pane=None)
        self.edit(num, self.NEW)
        self.assertEqual(self.code, 1)
        self.assertEqual(self.read(num), before)

    def test_a_start_between_the_look_and_the_write_is_seen(self):
        num = self.num(self.queue())
        real = orch.read_brief

        def starts_meanwhile(value):
            self.run_.set_task(num, status="running", pane="w1")
            return real(value)

        with patch.object(orch, "read_brief", starts_meanwhile):
            self.edit(num, self.NEW)
        self.assertEqual(self.code, 1)
        self.assertNotIn("different", self.read(num))

    def test_a_thin_brief_is_refused_and_only_the_orch_may_edit(self):
        num = self.num(self.queue())
        self.assertIn("too thin", self.edit(num, "do it"))
        self.add("work")
        self.until(lambda: self.run_.pane("w1"), "a worker starts")
        self.assertIn("Workers may only", self.cli("edit", f"T{num}", "--brief", self.brief(self.NEW), pane="w1"))


class OrderTests(QueueTest):
    def test_holders_and_earlier_queued_work_are_named_in_order(self):
        self.assertNotIn("starts after", self.queue("--claim", "tests"))  # Nothing is in its way yet.
        second = self.queue("--claim", "tests")
        third = self.queue("--claim", "tests/a.py")
        self.assertIn("It starts after T1 (tests)", second)
        self.assertIn("It starts after T1, T2 (tests/a.py)", third)

    def test_a_held_claim_comes_first(self):
        holder = self.add("idle", "--claim", "src")
        self.until(lambda: self.status(holder) == "running", "it holds src")
        self.queue("--claim", "src")
        self.assertIn(f"It starts after T{holder}, T2 (src)", self.queue("--claim", "src,docs"))

    def test_a_wait_that_does_not_exist_is_not_named(self):
        holder = self.add("idle", "--claim", "x")
        self.until(lambda: self.status(holder) == "running", "it holds x")
        self.queue("--claim", "x,y")  # Held back by x, so it holds nothing yet.
        said = self.queue("--claim", "y")
        self.assertIn("queued in sonnet", said)
        self.assertNotIn("starts after", said)


    def test_a_running_task_that_holds_nothing_is_not_named(self):
        holder = self.add("idle", "--claim", "y")
        self.until(lambda: self.status(holder) == "running", "it holds y")
        other = self.add("idle")
        self.until(lambda: self.status(other) == "running", "another runs")
        claims.ask(self.run_, other, ["x", "y"])  # Held back by y, so x is still free.
        said = self.queue("--claim", "x")
        self.assertNotIn("starts after", said)

    def test_a_running_task_next_in_line_is_named(self):
        holder = self.add("idle", "--claim", "y")
        self.until(lambda: self.status(holder) == "running", "it holds y")
        other = self.add("idle")
        self.until(lambda: self.status(other) == "running", "another runs")
        claims.ask(self.run_, other, ["y"])
        self.assertIn(f"It starts after T{holder}, T{other} (y)", self.queue("--claim", "y"))


    def queued_after(self, first, second):
        """What the second task is told when each rests on those questions."""
        for text in ("Keep or drop?", "Red or blue?"):
            self.ask(text)
        self.queue("--claim", "tests", "--after", first)
        return self.queue("--claim", "tests", "--after", second)

    def test_a_task_waiting_for_the_same_question_is_named(self):
        self.assertIn("It starts after T1 (tests)", self.queued_after("Q1", "Q1"))

    def test_a_task_waiting_for_fewer_questions_is_named(self):
        self.assertIn("It starts after T1 (tests)", self.queued_after("Q1", "Q1,Q2"))

    def test_a_task_waiting_for_an_extra_question_is_not_named(self):
        said = self.queued_after("Q1,Q2", "Q1")
        self.assertIn("queued in sonnet", said)
        self.assertNotIn("starts after", said)


class FinishTests(QueueTest):
    def test_an_earlier_result_is_kept(self):
        result, old = self.run_.dir / "result.md", self.run_.dir / "result-old.md"
        self.cli("finish", "the first answer")
        self.assertFalse(old.exists())
        for text in ("the second answer", "the third answer"):
            self.run_.set("status", "active")
            self.cli("finish", text)
        self.assertEqual(result.read_text(), "the third answer\n")
        kept = old.read_text()
        self.assertLess(kept.index("the first answer"), kept.index("the second answer"))


# The base runs its own tests elsewhere.
del EngineTest

if __name__ == "__main__":
    unittest.main()
