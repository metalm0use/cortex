"""Change queued work without losing its task number or its place behind other work."""

import json
import subprocess
import time
from unittest.mock import patch

from test_queueing import QueueTest
from test_engine import debate, orch, panes, supervisor
import store
from store import Run


class BriefPartTests(QueueTest):
    marker = "## Added by the engine"

    def start(self, num):
        task = self.run_.task(num)
        with patch.object(panes, "launch") as launch:
            self.assertTrue(self.watch.start(task, self.run_.config["pools"][task["pool"]]))
        return launch.call_args.args[3]

    def test_first_start_after_edit_uses_the_worktree_and_prerequisite_report(self):
        root = self.repo(self.temp / "work")
        odd = "it’s a `file`.py"
        for name, code in ((odd, "def from_base(): pass\n"), ("claimed.py", "def from_claim(): pass\n")):
            (root / name).write_text(code)
        self.git(root, "add", ".")
        self.git(root, "commit", "-qm", "sources")
        self.git(root, "branch", "source-branch")
        (root / odd).write_text("def from_main(): pass\n")
        self.git(root, "commit", "-qam", "main changes")
        prior = self.num(self.queue())
        self.run_.set_task(prior, status="accepted")
        (self.run_.task_dir(prior) / "report.md").write_text(f"See {root / odd}:1 for the definition.\n")
        num = self.num(self.queue("--after", f"T{prior}", "--claim", "claimed.py", "--worktree", "--base", "source-branch"))
        authored = f"Keep my own headings and look for from_base in {odd}.\n\n## Places in the project\n\nMy own note stays."
        self.cli("edit", f"T{num}", "--brief", self.brief(authored))
        source = self.run_.brief(num)
        self.start(num)
        brief = self.run_.brief(num)
        self.assertEqual(self.run_.brief_source(num), source)
        self.assertTrue(brief.startswith(source))
        self.assertEqual(brief.count(self.marker), 1)
        for words in ("map.md", "from_base 1", "from_claim 1", f"{odd}:1", "Places from earlier reports"):
            self.assertIn(words, brief)
        self.assertNotIn("from_main", brief)

    def test_the_brief_names_the_rule_files_that_apply(self):
        root = self.repo(self.temp / "work")
        for name in ("AGENTS.md", "sub/CLAUDE.md", "sub/deep/CONTRIBUTING.md", "other/AGENTS.md", "sub/deep/x.py"):
            (root / name).parent.mkdir(parents=True, exist_ok=True)
            (root / name).write_text("secret words\n")
        (root / "CONTRIBUTING.md").symlink_to("AGENTS.md")
        self.git(root, "add", ".")
        self.git(root, "commit", "-qm", "rules")
        (root / "CLAUDE.md").write_text("untracked\n")
        line = "Project rules · {}. Read those that are not already in your context."
        for words, extra, names in (("Fix sub/deep/x.py.", (), "`AGENTS.md`, `sub/CLAUDE.md`, `sub/deep/CONTRIBUTING.md`"),
                                    ("Look around.", ("--worktree", "--from-commit"), "`AGENTS.md`")):
            num = self.num(self.queue(*extra))
            self.cli("edit", f"T{num}", "--brief", self.brief(f"{words} Change nothing else, keep the tests green and report what you did."))
            self.assertEqual(self.code, 0)
            self.start(num)
            brief = self.run_.brief(num)
            self.assertIn(f"{self.marker}\n\n{line.format(names)}\n", brief)
            self.assertNotIn("secret words", brief)

    def test_rule_files_above_named_folders_and_a_start_folder_are_named(self):
        root = self.repo(self.temp / "work")
        deep = "a/b/c/d/e/f"
        names = [f"{'/'.join(deep.split('/')[:depth])}/AGENTS.md".lstrip("/") for depth in range(7)]
        for name in (*names, "src/parser/CLAUDE.md", "src/parser/lex.py"):
            (root / name).parent.mkdir(parents=True, exist_ok=True)
            (root / name).write_text("rule\n")
        self.git(root, "add", ".")
        self.git(root, "commit", "-qm", "rules")
        brief = " Change nothing else, keep the tests green and report what you did."
        kept = ", ".join(f"`{name}`" for name in (names[0], *names[-5:]))
        for words, extra, shown in (
                ("Rework everything under src/parser/ now.", (), "`AGENTS.md`, `src/parser/CLAUDE.md`"),
                ("Change lex.py now.", ("--cwd", str(root / "src" / "parser")), "`../../AGENTS.md`, `CLAUDE.md`"),
                ("Rework everything under src/parser/ now.", ("--worktree",), "`AGENTS.md`, `src/parser/CLAUDE.md`"),
                (f"Rework everything under {deep}/ now.", (), kept)):
            num = self.num(self.queue(*extra, text=words + brief))
            self.assertEqual(self.code, 0)
            self.start(num)
            self.assertIn(f"Project rules · {shown}. Read", self.run_.brief(num))

    def test_a_live_test_edit_and_revision_keep_the_leads_words(self):
        num = self.num(self.queue("--test", "true"))
        self.start(num)
        self.cli("edit", f"T{num}", "--test", "echo changed")
        self.assertEqual(self.code, 0)
        active = self.run_.brief(num)
        self.assertIn("echo changed", active)
        self.assertEqual(active.count(self.marker), 1)
        self.run_.set_task(num, status="review", session="prior-session")
        self.cli("revise", f"T{num}", "Look at the missing case.")
        self.assertNotIn(self.marker, self.run_.brief(num))
        with patch.object(self.watch, "worth_reopening", return_value=True):
            prompt = self.start(num)
        self.assertIn("updated", prompt)
        self.assertIn("brief.md", prompt)
        self.assertIn("feedback.md", prompt)
        self.assertEqual(self.run_.brief(num), active)

    def test_park_crash_and_move_rebuild_the_brief_with_the_latest_choices(self):
        num = self.num(self.queue())
        source = self.run_.brief(num)
        self.start(num)
        self.run_.set_task(num, status="queued", session="prior-session", parking="paused")
        self.ask("Keep the old plan?")
        self.cli("decide", "Q1", "Use the new plan.")
        with patch.object(self.watch, "worth_reopening", return_value=True):
            prompt = self.start(num)
        self.assertIn("paused", prompt)
        current = self.run_.brief(num)
        self.assertTrue(current.startswith(source))
        self.assertIn("Use the new plan.", current)
        self.assertEqual(current.count(self.marker), 1)
        task = self.run_.task(num)
        supervisor.lost_worker(self.run_, num, task["pane"], "crashed", self.watch.now)
        self.start(num)
        self.assertEqual(self.run_.brief(num), current)
        task = self.run_.task(num)
        supervisor.lost_worker(self.run_, num, task["pane"], "crashed", self.watch.now)
        self.cli("move", f"T{num}", "--pool", "sol")
        self.assertEqual(self.code, 0)
        self.assertEqual(self.run_.brief(num), source)
        self.start(num)
        self.assertEqual(self.run_.brief(num), current)

    def test_every_kind_of_restart_hears_of_a_choice_settled_meanwhile(self):
        num = self.num(self.queue())
        self.assertNotIn("Settled choices are in", self.start(num))  # Its brief carries them: not twice.
        kinds = (("parked", {"parking": "paused"}, True), ("crashed", {"crashes": 1}, True),
                 ("sent back", {"feedback": "again"}, True), ("defence", {"debate": 1}, True),
                 ("crashed, too old to reopen", {"crashes": 1}, False), ("moved or fresh", {}, False))
        for number, (kind, state, reopened) in enumerate(kinds, 1):
            with self.subTest(kind):
                self.run_.set_task(num, **{"status": "queued", "session": "prior" if reopened else None,
                                           "parking": None, "feedback": None, "crashes": 0, "debate": None, **state})
                self.ask(f"Choice {number}?")
                self.cli("decide", f"Q{number}", f"Answer {number}.")
                with patch.object(self.watch, "worth_reopening", return_value=reopened):
                    prompt = self.start(num)
                self.assertIn(f"{self.run_.task_dir(num) / 'brief.md'}", prompt)
                self.assertEqual("Read the updated" in prompt, reopened)
                if kind == "defence":  # A debate's brief has no choices of its own.
                    self.assertIn("Settled choices are in", prompt)
                else:
                    self.assertIn(f"Answer {number}.", self.run_.brief(num))
                    self.assertNotIn("Settled choices are in", prompt)

    def test_a_crash_after_writing_the_generated_brief_leaves_one_copy_on_retry(self):
        num = self.num(self.queue())
        source = self.run_.brief(num)
        write = store.write_atomic

        def interrupted(path, text):
            write(path, text)
            if path.name == "brief.md":
                raise InterruptedError("lost after publishing the file")

        with patch.object(store, "write_atomic", interrupted), self.assertRaises(InterruptedError):
            self.start(num)
        self.assertEqual(self.status(num), "queued")
        self.assertEqual(self.run_.brief_source(num), source)
        self.start(num)
        self.assertTrue(self.run_.brief(num).startswith(source))
        self.assertEqual(self.run_.brief(num).count(self.marker), 1)

    def test_a_run_without_the_setting_uses_the_old_prompt_and_brief(self):
        project_map = self.run_.dir / "map.md"
        self.until(project_map.is_file, "the initial map is published")
        self.assertIn("No Git checkout", project_map.read_text())
        num = self.num(self.queue())
        self.ask("Keep the old plan?")
        self.cli("decide", "Q1", "Use the new plan.")
        self.run_.set(f"rests.{num}", ["Q1"])
        self.run_.config.pop("brief_parts")
        (self.run_.dir / "run.json").write_text(json.dumps(self.run_.config))
        source = self.run_.brief(num)
        self.assertIn("Q1: Use the new plan.", self.start(num))
        self.assertEqual(self.run_.brief(num), source)

    def test_review_links_to_the_original_brief_and_start_adds_no_choices(self):
        num = self.num(self.queue())
        self.ask("Keep the old plan?")
        self.cli("decide", "Q1", "Use the new plan.")
        self.start(num)
        self.run_.set_task(num, status="review")
        debate.open_debate(self.run_, self.run_.task(num), "Check the result.", 1)
        attack = next(task for task in self.run_.tasks() if task["kind"] == "attack")
        text = self.run_.brief(attack["num"])
        self.assertIn("brief-original.md", text)
        self.assertNotIn("Use the new plan.", self.run_.brief_source(num))
        self.assertIn(f"Settled choices are in {self.run_.dir / 'decisions.md'}", self.start(attack["num"]))
        self.assertEqual(self.run_.brief(attack["num"]), text)


class EditTests(QueueTest):
    def test_change_dependencies_pool_and_order_without_cancelling(self):
        old = self.num(self.queue())
        new = self.num(self.queue())
        changed = self.num(self.queue("--after", f"T{old}", "--claim", "old-label"))
        self.cli("edit", f"T{changed}", "--after", f"T{new}", "--pool", "sol",
                 "--title", "Updated review", "--claim", "new-label", "--first",
                 "--brief", self.brief("The revised instructions contain enough words and tell the worker to review the examples."),
                 "--test", "true")
        self.assertEqual(self.code, 0)
        task = self.run_.task(changed)
        self.assertEqual((task["title"], task["pool"], task["deps"]), ("Updated review", "sol", f"[{new}]"))
        self.assertNotIn(changed, [task["num"] for task in self.run_.ready()])
        self.run_.set_task(new, status="accepted")
        self.assertEqual([task["num"] for task in self.run_.ready()][:2], [changed, old])
        brief = (self.run_.task_dir(changed) / "brief.md").read_text()
        self.assertIn(f"T{new}, ", brief)
        self.assertNotIn(f"T{old}, ", brief)
        self.assertIn("The revised instructions", brief)
        self.assertIn("## Where things go", brief)
        self.assertIn("true", brief)
        self.assertEqual([row["name"] for row in self.run_.rows("SELECT name FROM claims WHERE task=?", changed)], ["new-label"])
        self.assertEqual(len(self.run_.tasks()), 3)

    def test_named_pool_stays_until_the_lead_allows_another(self):
        num = self.num(self.queue())
        self.run_.set("usage.claude", {"signed_out": True})
        with patch.object(self.watch, "start") as start:
            self.watch.dispatch()
            start.assert_not_called()
            self.assertEqual(self.run_.task(num)["pool"], "sonnet")
            self.cli("edit", f"T{num}", "--or", "sol")
            self.assertEqual(self.code, 0)
            self.watch.dispatch()
            start.assert_called_once()
            self.assertEqual(self.run_.task(num)["pool"], "sol")

    def test_an_old_unmarked_task_can_still_change_provider(self):
        num = self.num(self.queue())
        self.run_.set(f"routed.{num}", None)
        self.run_.set("usage.claude", {"signed_out": True})
        with patch.object(self.watch, "start") as start:
            self.watch.dispatch()
        start.assert_called_once()
        self.assertEqual(self.run_.task(num)["pool"], "sol")

    def test_an_invalid_edit_leaves_the_whole_task_as_it_was(self):
        first = self.num(self.queue())
        second = self.num(self.queue("--after", f"T{first}"))
        before = self.run_.task(first), self.run_.brief(first)
        for dep in (first, second, 999):
            said = self.cli("edit", f"T{first}", "--after", f"T{dep}", "--pool", "sol", "--first",
                            "--title", "A replacement title", "--test", "true")
            self.assertNotEqual(self.code, 0, said)
            self.assertEqual((self.run_.task(first), self.run_.brief(first)), before)
            self.assertIsNone(self.run_.get(f"first.{first}"))
            self.assertIsNone(self.run_.get(f"test.{first}"))

    def test_a_question_can_replace_dependencies_and_can_be_cleared(self):
        self.ask("Which label should the example have?")
        first = self.num(self.queue())
        second = self.num(self.queue("--after", f"T{first}"))
        said = self.cli("edit", f"T{second}", "--after", "Q1")
        self.assertEqual(self.code, 0, said)
        self.assertEqual(self.run_.undecided(second), ["Q1"])
        self.assertIn("Decisions Q1", self.run_.brief(second))
        said = self.cli("edit", f"T{second}", "--after", "none")
        self.assertEqual(self.code, 0, said)
        self.assertFalse(self.run_.undecided(second))
        self.assertNotIn("## Builds on", self.run_.brief(second))

    def test_a_failing_test_change_does_not_publish_the_brief_or_claims(self):
        num = self.num(self.queue("--claim", "old-label"))
        path = self.run_.task_dir(num) / "brief.md"
        before = path.read_text()
        with patch.object(orch.testrun, "replace", side_effect=OSError("cannot update tests")):
            with self.assertRaises(OSError):
                self.cli("edit", f"T{num}", "--brief", self.brief("New directions for this worker contain enough words for the brief to pass."),
                         "--claim", "new-label", "--test", "true")
        self.assertEqual(path.read_text(), before)
        self.assertEqual(self.run_.brief(num), before)
        self.assertEqual([row["name"] for row in self.run_.rows("SELECT name FROM claims WHERE task=?", num)], ["old-label"])

    def test_a_start_selected_before_an_edit_uses_no_old_settings(self):
        first = self.num(self.queue())
        second = self.num(self.queue())
        old = self.run_.task(second)
        self.cli("edit", f"T{second}", "--after", f"T{first}", "--claim", "next-label")
        with patch.object(panes, "launch") as launch:
            self.assertFalse(self.watch.start(old, self.run_.config["pools"]["sonnet"]))
        launch.assert_not_called()
        self.assertIsNone(self.run_.row("SELECT held FROM claims WHERE task=?", second)["held"])

    def test_a_cancel_replaces_all_waits_or_changes_nothing(self):
        first = self.num(self.queue())
        waiting = self.num(self.queue("--after", f"T{first}"))
        replacement = self.num(self.queue())
        said = self.cli("cancel", f"T{first}")
        self.assertNotEqual(self.code, 0, said)
        self.assertIn(f"T{waiting} waits", said)
        self.assertEqual(self.status(first), "queued")
        said = self.cli("cancel", f"T{first}", "--for", f"T{waiting}")
        self.assertNotEqual(self.code, 0, said)
        self.assertEqual(self.status(first), "queued")
        said = self.cli("cancel", f"T{first}", "--for", f"T{replacement}")
        self.assertEqual(self.code, 0, said)
        self.assertEqual(self.status(first), "cancelled")
        self.assertEqual(self.run_.task(waiting)["deps"], f"[{replacement}]")
        self.assertIn(f"T{replacement}, ", self.run_.brief(waiting))
        self.assertNotIn(f"T{first}, ", self.run_.brief(waiting))
        said = self.queue("--after", f"T{first}")
        self.assertNotEqual(self.code, 0, said)
        self.assertIn(f"orch cancel T{first} --for T{replacement}", said)

    def test_debate_cancellation_blocks_its_dependents_until_repaired(self):
        ident = debate.open_debate(self.run_, None, "Review this made-up subject.", 0)
        review, = self.run_.tasks()
        first = review["num"]
        waiting = self.num(self.queue("--after", f"T{first}"))
        replacement = self.num(self.queue())
        debate.abandon(self.run_, ident, "The review was withdrawn.")
        self.assertEqual(self.status(waiting), "blocked")
        said = self.cli("cancel", f"T{first}", "--for", f"T{replacement}")
        self.assertEqual(self.code, 0, said)
        self.assertEqual(self.status(waiting), "queued")
        self.assertEqual(self.run_.task(waiting)["deps"], f"[{replacement}]")

    def test_the_board_shows_queue_age_and_a_review_is_named_once(self):
        review = self.num(self.queue(pool="opus"))
        build = self.num(self.queue(pool="sol"))
        self.run_.set_task(review, work_kind="review")
        self.run_.update("tasks", "num", review, created=time.time() - 7505)
        self.run_.set("usage.claude", {"signed_out": True})
        with patch.object(self.watch, "start", return_value=True) as start:
            self.watch.dispatch()
        self.assertEqual(start.call_args.args[0]["num"], build)
        self.assertIn("queued 2h 5m, put off 1", supervisor.board(self.run_))
        self.watch.notice_queue()
        self.watch.notice_queue()
        reopened = Run(self.run_.dir)
        notices = reopened.rows("SELECT body FROM messages WHERE body LIKE ?", f"Review T{review} %")
        self.assertEqual(len(notices), 1)

    def test_an_explicit_branch_controls_the_worktree_and_where_it_merges(self):
        repo = self.repo(self.temp / "work")
        main = self.git_output(repo, "branch", "--show-current")
        self.git(repo, "switch", "-c", "release")
        (repo / "release.txt").write_text("Release contents\n")
        self.git(repo, "add", "release.txt")
        self.git(repo, "commit", "-qm", "release")
        self.git(repo, "switch", main)
        num = self.add("idle", "--worktree", "--base", "release")
        self.until(lambda: self.status(num) == "running", "the release worker starts")
        tree = self.run_.dir / "worktrees" / f"T{num}"
        self.assertTrue((tree / "release.txt").is_file())
        (tree / "change.txt").write_text("Worker changes\n")
        self.git(tree, "add", "change.txt")
        self.git(tree, "commit", "-qm", "work")
        said = self.cli("report", "done", "-m", "made the change", pane=self.run_.task(num)["pane"])
        self.assertEqual(self.code, 0, said)
        said = self.cli("accept", f"T{num}")
        self.assertEqual(self.status(num), "accepted", said)
        said = self.cli("merge", f"T{num}")
        self.assertNotEqual(self.code, 0, said)
        self.assertIn("must land on release", said)
        self.assertFalse((repo / "change.txt").exists())
        self.git(repo, "switch", "release")
        said = self.cli("merge", f"T{num}")
        self.assertEqual(self.code, 0, said)
        self.assertTrue((repo / "change.txt").is_file())

    def test_a_commit_base_is_pinned_even_when_the_checkout_has_advanced(self):
        repo = self.repo(self.temp / "work")
        old = self.git_output(repo, "rev-parse", "HEAD")
        self.git(repo, "commit", "--allow-empty", "-qm", "later")
        num = self.add("idle", "--worktree", "--base", "HEAD~1")
        self.until(lambda: self.status(num) == "running", "the worker starts from the older commit")
        tree = self.run_.dir / "worktrees" / f"T{num}"
        self.assertEqual(self.git_output(tree, "rev-parse", "HEAD"), old)
        self.assertEqual(self.run_.get(f"base.{num}")["branch"], self.git_output(repo, "branch", "--show-current"))

    def test_an_edit_during_worktree_creation_returns_the_unused_branch(self):
        repo = self.repo(self.temp / "work")
        main = self.git_output(repo, "branch", "--show-current")
        self.git(repo, "switch", "-c", "release")
        self.git(repo, "commit", "--allow-empty", "-qm", "release")
        self.git(repo, "switch", main)
        num = self.num(self.queue("--worktree", "--base", "release"))
        chosen = self.run_.task(num)
        pool = self.run_.config["pools"]["sonnet"]
        make = self.watch.worktree

        def make_then_edit(task):
            path = make(task)
            if self.run_.task(num)["title"] != "Updated":
                said = self.cli("edit", f"T{num}", "--title", "Updated")
                self.assertEqual(self.code, 0, said)
            return path

        with patch.object(self.watch, "worktree", make_then_edit), patch.object(panes, "launch") as launch:
            self.assertFalse(self.watch.start(chosen, pool))
        launch.assert_not_called()
        self.assertEqual(self.git_output(repo, "branch", "--list", "orch/*"), "")
        with patch.object(panes, "launch"):
            self.assertTrue(self.watch.start(self.run_.task(num), pool))

    def git_output(self, folder, *args):
        return subprocess.check_output(["git", "-C", str(folder), *args], text=True).strip()
