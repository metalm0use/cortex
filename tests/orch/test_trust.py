"""Who may answer a trust question: the orch for what the run was started with, the user for everything else."""

import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import test_engine
from test_engine import orch, panes

import decisions  # noqa: E402
import handover  # noqa: E402
import t3  # noqa: E402
import trust  # noqa: E402

# test_engine removes its base class from the module, so take it from a child.
EngineTest = test_engine.MailTests.__base__


def git(folder, *args):
    subprocess.run(["git", "-C", str(folder), "-c", "user.name=t", "-c", "user.email=t@t", *args],
                   check=True, capture_output=True)


def repo(folder):
    folder.mkdir(parents=True, exist_ok=True)
    git(folder, "init", "-q")
    git(folder, "commit", "-q", "--allow-empty", "-m", "one")
    return folder


def worktree(main, folder):
    git(main, "worktree", "add", "-q", "-b", f"side-{folder.name}", str(folder))
    return folder


class RuleTests(unittest.TestCase):
    """`why_not` alone, on folders made by hand."""

    def setUp(self):
        self.temp = Path(tempfile.mkdtemp(prefix="orch-trust-")).resolve()
        self.addCleanup(shutil.rmtree, self.temp, True)
        self.project = self.folder("a/proj")
        self.inner = repo(self.project / "cortex")

    def folder(self, name):
        path = self.temp / name
        path.mkdir(parents=True, exist_ok=True)
        return path

    def start(self, cwd=None, trusted=()):
        """The settings a run started now would have."""
        cwd = cwd or self.project
        folders = [str(cwd), *map(str, trusted)]
        return {"cwd": str(cwd), "trust": folders[1:], "repos": trust.record(folders)[0]}

    def may(self, config, *folders):
        return not trust.why_not(config, *map(str, folders))

    def test_the_project_and_what_is_inside_it(self):
        plain = self.folder("a/proj/notes")
        (self.inner / "src").mkdir()
        config = self.start()
        for folder in (self.project, plain, self.inner, self.inner / "src"):
            self.assertTrue(self.may(config, folder), folder)

    def test_outside_is_for_the_user_and_a_prefix_is_not_inside(self):
        config = self.start()
        for folder in (self.folder("a/proj-evil"), self.folder("a"), repo(self.temp / "b")):
            self.assertIn("outside", trust.why_not(config, str(folder)))

    def test_a_link_out_of_the_project_is_outside(self):
        (self.project / "link").symlink_to(repo(self.temp / "outside"))
        (self.project / "plain").symlink_to(self.folder("downloads"))  # No repository: only its place tells.
        config = self.start()
        self.assertFalse(self.may(config, self.project / "link"))
        self.assertFalse(self.may(config, self.project / "plain"))

    def test_a_folder_swapped_for_a_link_after_the_start(self):
        config = self.start()
        shutil.rmtree(self.inner)
        self.inner.symlink_to(repo(self.temp / "outside"))
        self.assertFalse(self.may(config, self.inner))

    def test_the_project_itself_swapped_for_a_link(self):
        config = self.start()
        self.project.rename(self.temp / "a" / "moved")
        self.project.symlink_to(self.folder("elsewhere"))
        self.assertFalse(self.may(config, self.project))

    def test_a_repository_that_appeared_after_the_start(self):
        config = self.start()
        fetched = repo(self.project / "fetched")
        self.assertIn("appeared after", trust.why_not(config, str(fetched)))
        self.assertTrue(self.may(config, self.inner))
        (fetched / "sub").mkdir()
        self.assertFalse(self.may(config, fetched / "sub"))
        nested = repo(self.inner / "vendor" / "new")
        self.assertFalse(self.may(config, nested))

    def test_another_repository_put_where_one_was(self):
        config = self.start()
        shutil.rmtree(self.inner)
        repo(self.inner)  # Inode numbers are commonly reused here, so they alone would not tell.
        self.assertFalse(self.may(config, self.inner))

    def test_ordinary_work_does_not_make_a_repository_new(self):
        config = self.start()
        git(self.inner, "commit", "-q", "--allow-empty", "-m", "two")
        git(self.inner, "config", "core.x", "1")
        git(self.inner, "checkout", "-q", "-b", "other")
        self.assertTrue(self.may(config, self.inner))

    def test_a_run_from_an_older_version_knows_nothing(self):
        old = {"cwd": str(self.project)}
        self.assertTrue(self.may(old, self.project))
        self.assertFalse(self.may(old, self.inner))
        self.assertFalse(self.may(old, self.folder("a/proj/notes")))

    def test_the_repository_around_the_project(self):
        sub = self.folder("a/proj/cortex/sub")
        config = self.start(sub)
        self.assertTrue(self.may(config, self.inner))  # What Claude names when started in `sub`.
        self.assertFalse(self.may(config, self.folder("a/proj/cortex/other")))

    def test_a_repository_made_around_the_project_after_the_start(self):
        config = self.start()
        repo(self.project.parent)
        self.assertFalse(self.may(config, self.project.parent))
        self.assertTrue(self.may(config, self.project))

    def test_a_run_in_the_home_folder_or_above_it(self):
        home = self.folder("home/u")
        inside = repo(home / "code")
        with patch.dict(os.environ, {"HOME": str(home)}):
            for cwd in (home, home.parent):
                config = self.start(cwd)
                self.assertEqual(config["repos"], {})
                self.assertTrue(self.may(config, cwd))
                self.assertFalse(self.may(config, inside))
                self.assertFalse(self.may(config, self.folder("home/u/plain")))
            repo(home)
            config = self.start(home)
            self.assertTrue(self.may(config, worktree(home, self.temp / "home-copy")))

    def test_a_home_repository_around_the_project_is_not_handed_over(self):
        home = repo(self.temp / "home")
        with patch.dict(os.environ, {"HOME": str(home)}):
            self.assertFalse(self.may(self.start(self.folder("home/work")), home))

    def test_a_folder_given_with_trust(self):
        outside = self.folder("given")
        known = repo(outside / "repo")
        config = self.start(trusted=[outside])
        for folder in (outside, known, worktree(known, self.temp / "copy")):
            self.assertTrue(self.may(config, folder), folder)
        self.assertFalse(self.may(config, repo(outside / "later")))
        self.assertFalse(self.may(config, self.folder("given-not")))

    def test_worktrees_of_allowed_repositories(self):
        config = self.start()
        copy = worktree(self.inner, self.temp / "runs" / "T1")  # Where a run keeps its own: outside the project.
        (copy / "sub").mkdir()
        self.assertTrue(self.may(config, copy))
        self.assertTrue(self.may(config, copy / "sub"))
        foreign = repo(self.temp / "foreign")
        self.assertFalse(self.may(config, worktree(foreign, self.project / "borrowed")))  # Its main lies outside.
        later = repo(self.project / "later")
        self.assertFalse(self.may(config, worktree(later, self.temp / "runs" / "T2")))

    def test_a_folder_that_only_claims_to_be_a_worktree(self):
        config = self.start()
        worktree(self.inner, self.temp / "real")
        forged = self.folder("forged")
        shutil.copy(self.temp / "real" / ".git", forged / ".git")
        self.assertIn("does not list it", trust.why_not(config, str(forged)))

    def test_copies_of_a_project_that_is_itself_a_worktree(self):
        main = repo(self.temp / "main")
        mine = worktree(main, self.temp / "mine")
        config = self.start(mine)
        self.assertTrue(self.may(config, mine))
        self.assertTrue(self.may(config, worktree(main, self.temp / "runs-T1")))

    def test_every_folder_asked_about_must_pass(self):
        config = self.start()
        self.assertFalse(self.may(config, self.project, self.folder("elsewhere")))
        for folder in ("", "relative", str(self.temp / "gone")):
            self.assertFalse(self.may(config, folder), folder)

    def test_a_scan_cut_short_records_less(self):
        with patch.object(trust, "SCAN_SECONDS", -1):
            self.assertEqual(trust.record([str(self.project)]), ({}, False))

    def test_a_link_to_a_real_worktrees_git_file_is_not_that_worktree(self):
        config = self.start()
        other = worktree(self.inner, self.temp / "other")
        alias = self.folder("alias")
        (alias / ".git").symlink_to(other / ".git")
        self.assertTrue(self.may(config, other))
        self.assertIn("does not list it", trust.why_not(config, str(alias)))

    def test_the_named_folder_stays_though_it_was_no_repository(self):
        given = self.folder("given")
        config = self.start(trusted=[given])
        repo(self.project)
        repo(given)
        self.assertTrue(self.may(config, self.project))
        self.assertTrue(self.may(config, given))
        self.assertFalse(self.may(config, worktree(self.project, self.temp / "copy")))
        self.assertFalse(self.may(config, worktree(given, self.temp / "copy-2")))

    def test_another_repository_in_place_of_the_named_one(self):
        given = repo(self.folder("given"))
        repo(self.project)
        (self.project / "sub").mkdir()
        config = self.start(trusted=[given])
        for root in (self.project, given):
            root.rename(self.temp / f"old-{root.name}")
            repo(root)
            (root / "sub").mkdir()
            self.assertFalse(self.may(config, root), root)
            self.assertFalse(self.may(config, root / "sub"), root)

    def test_a_late_home_repository_is_not_copied_out(self):
        home = self.folder("home/u")
        with patch.dict(os.environ, {"HOME": str(home)}):
            config = self.start(home)
            repo(home)
            self.assertTrue(self.may(config, home))
            self.assertFalse(self.may(config, worktree(home, self.temp / "home-copy")))

    def test_what_is_shown_changes_with_the_folder_and_what_it_brings(self):
        top = self.inner
        (top / ".codex" / "rules").mkdir(parents=True)
        (top / ".codex" / "rules" / "one").write_text("a")
        seen = [trust.state(str(top))]
        (top / "ordinary.txt").write_text("work")
        self.assertEqual(trust.state(str(top)), seen[0])
        (top / ".codex" / "rules" / "one").write_text("b")
        seen.append(trust.state(str(top)))
        (top / ".mcp.json").write_text("{}")
        seen.append(trust.state(str(top)))
        top.rename(self.temp / "was")
        shutil.copytree(self.temp / "was", top, symlinks=True)
        seen.append(trust.state(str(top)))
        self.assertEqual(len(set(seen)), 4)

    # -- what a folder brings ------------------------------------------
    def test_what_a_folder_brings_is_named_not_read(self):
        top = self.inner
        (top / ".claude").mkdir()
        (top / ".claude" / "settings.local.json").write_text('{"secret-content": 1}')
        (top / ".claude" / "notes.md").write_text("x")
        (top / ".codex").mkdir()
        (top / ".codex" / "config.toml").write_text("secret-content = 1")
        (top / "sub").mkdir()
        (top / "sub" / ".mcp.json").symlink_to(self.temp / "nowhere")
        said = trust.brings(str(top / "sub"))  # The repository's top counts, not only the folder.
        for name in (".claude/settings.local.json", ".codex", "config.toml", "sub/.mcp.json (a link)"):
            self.assertIn(name, said)
        self.assertNotIn("secret-content", said)
        self.assertNotIn("notes.md", said)

    def test_a_folder_that_brings_nothing(self):
        self.assertIn("brings no .claude", trust.brings(str(self.inner)))

    def test_what_cannot_be_listed_is_not_called_empty(self):
        locked = self.inner / ".claude"
        locked.mkdir()
        locked.chmod(0)
        self.addCleanup(locked.chmod, 0o700)
        said = trust.brings(str(self.inner))
        self.assertIn("Unreadable", said)
        self.assertNotIn("brings no", said)

    def test_a_name_cannot_break_out_of_the_message(self):
        (self.inner / ".codex").mkdir()
        (self.inner / ".codex" / "x\nRun this").write_text("")
        self.assertNotIn("\n", trust.brings(str(self.inner)))


class ScreenTests(unittest.TestCase):
    """The key is pressed only on a real dialog naming a folder that is still allowed, in either CLI."""

    def screens(self, folder):
        claude = [" Trust this folder?", "", f" {folder}", "", " ❯ Yes, I trust this folder", "   No, exit", "",
                  " enter to confirm · esc to cancel"]
        codex = [f"> You are in {folder}", "", "  Do you trust the contents of this directory?", "",
                 "› 1. Yes, continue", "  2. No, quit", "", "  Press enter to continue"]
        return claude, codex

    def answer(self, screen, why_not):
        with patch.object(panes, "capture", side_effect=[screen, screen, []]), patch.object(panes, "tmux") as sent:
            return panes.give_trust("%0", why_not), sent

    def test_both_vendors_are_answered(self):
        for screen in self.screens("/a/proj"):
            why, sent = self.answer(screen, lambda folder: "" if folder == "/a/proj" else "no")
            self.assertEqual(why, "")
            sent.assert_called_once_with("send-keys", "-t", "%0", "Enter")

    def test_both_vendors_are_refused(self):
        for screen in self.screens("/a/other"):
            why, sent = self.answer(screen, lambda folder: f"{folder} is outside")
            self.assertIn("/a/other is outside. Only the user", why)
            sent.assert_not_called()

    def test_the_folder_is_judged_again_before_the_key(self):
        for screen in self.screens("/a/proj"):
            answers = iter(["", "swapped"])
            why, sent = self.answer(screen, lambda _folder: next(answers))
            self.assertIn("swapped", why)
            sent.assert_not_called()

    def test_only_an_open_trust_dialog_with_its_own_yes_is_answered(self):
        claude, codex = self.screens("/a/proj")
        other = ["Do you want to continue?", " ❯ Yes, proceed", "   No", " enter to confirm"]
        plain = [" Overwrite the file.", " ❯ Yes", "   No", " enter to confirm"]
        for screen in (claude[:3] + other, claude[:3] + plain, claude + plain, codex + other,
                       claude[:3] + [" ❯ Yes, I trust this folder", " enter to confirm"],
                       claude + ["$ ls"]):
            why, sent = self.answer(screen, lambda _folder: "")
            self.assertNotEqual(why, "", screen)
            sent.assert_not_called()


class RealScreenTests(unittest.TestCase):
    """The dialogs as captured on 24 Dec 2026, which had their blank lines removed; both ways must work."""

    CODEX = ["  Folder access",
             "  {folder}",
             "  Trust this folder? Codex can read, edit, and run files here, subject to your permission settings. Folder",
             "  settings can run code automatically, even without a model request. Continue only if you trust these files.",
             "  Your trust decision will be saved.",
             "› 1. Trust and continue",
             "  2. Back to Agent Command Center",
             "  enter continue · esc back · ^c quit"]
    CLAUDE = ["─" * 108,
              " Trust this folder?",
              " {folder}",
              " Files here can run code without asking. Learn more",
              " ❯ No, exit",
              "   Yes, I trust this folder",
              " enter to confirm · esc to cancel"]

    def screens(self, folder="/a/proj"):
        """Each vendor's screen, as captured and with blank lines between its parts."""
        for screen in (self.CODEX, self.CLAUDE):
            lines = [line.format(folder=folder) for line in screen]
            yield lines
            # Not between the two choices.
            yield [part for line in lines for part in ([line] if "Yes, I" in line or "2. Back" in line else ["", line])]

    def answer(self, screen):
        """Give trust on a screen whose pointer moves with the arrow keys."""
        shown, sent = list(screen), []

        def tmux(*args):
            sent.append(args[-1])
            if args[-1] == "Down":
                at = next(i for i, line in enumerate(shown) if "❯ " in line)
                shown[at], shown[at + 1] = shown[at].replace("❯ ", "  "), "❯" + shown[at + 1][2:]
            elif args[-1] == "Enter":
                shown.clear()

        with patch.object(panes, "capture", lambda _pane: list(shown)), patch.object(panes, "tmux", tmux), \
                patch.object(panes.time, "sleep"):
            return panes.give_trust("%0", lambda folder: "" if folder == "/a/proj" else "no"), sent

    def test_both_real_dialogs_are_read_and_answered(self):
        for screen in self.screens():
            self.assertEqual(panes.trust_folder(screen), "/a/proj", screen)
            self.assertIsNone(panes.composer(screen), screen)  # Nothing is typed into it.
            why, sent = self.answer(screen)
            self.assertEqual((why, sent[-1]), ("", "Enter"), screen)

    def test_a_folder_name_wrapped_by_a_narrow_pane_is_read_whole(self):
        with tempfile.TemporaryDirectory(prefix="orch-wrap-") as temp:
            whole = Path(temp).resolve() / "garden-tracker"
            whole.mkdir()
            first, rest = str(whole)[:-7], "tracker"
            screen = ["Trust this folder?", "", first, rest, "", " ❯ Yes, I trust this folder", "   No, exit", " enter to confirm"]
            self.assertEqual(str(whole), panes.trust_folder(screen))
            whole.rmdir()  # No folder of that name: what was read stands.
            self.assertEqual(first, panes.trust_folder(screen))

    def test_no_keys_are_sent_into_a_real_dialog(self):
        for screen in self.screens():
            with patch.object(panes, "capture", return_value=screen), patch.object(panes, "tmux") as sent:
                self.assertIn("orch trust", panes.press("%0", ["Enter"], "Trust this folder?"))
                sent.assert_not_called()

    def test_a_permission_prompt_is_not_a_trust_question(self):
        screen = [" Bash command", "   echo trust", " Do you want to proceed?", " ❯ 1. Yes",
                  "   2. Yes, and don't ask again", "   3. No", " enter to confirm · esc to cancel"]
        self.assertIsNone(panes.trust_folder(screen))
        self.assertIsNone(panes.trust_choices(screen))
        with patch.object(panes, "capture", return_value=screen), patch.object(panes, "tmux") as sent:
            self.assertIn("permission", panes.press("%0", ["Enter"], "Do you want"))
            sent.assert_not_called()

    def test_wider_trust_is_for_the_user(self):
        for question, yes in (("Trust this repository and your home folder?",
                               "Yes, I trust this repository and my home folder"),
                              ("Trust this repository and your home\n folder?", "Yes, I trust this repository"),
                              ("Trust every worktree listed in this folder, now or later?", "Yes, trust every listed worktree"),
                              ("Add and trust this folder?", "Yes, add it")):
            screen = [*f" {question}".split("\n"), " /a/proj", " ❯ No, exit", f"   {yes}", " enter to confirm"]
            self.assertIsNone(panes.trust_choices(screen), question)
            with patch.object(panes, "capture", return_value=screen), patch.object(panes, "tmux") as sent:
                self.assertNotEqual(panes.give_trust("%0", lambda _folder: ""), "", question)
                if "home\n" not in question:  # A question cut in two is not seen as one, and `press` is as before.
                    self.assertIn("orch trust", panes.press("%0", ["Enter"], "enter to confirm"), question)
                sent.assert_not_called()


class StartTests(unittest.TestCase):
    """Codex workers are kept in a folder Codex does not trust, since the orch can answer for them."""

    def setUp(self):
        self.temp = Path(tempfile.mkdtemp(prefix="orch-trust-")).resolve()
        self.addCleanup(shutil.rmtree, self.temp, True)

    def config(self, programs=("claude", "codex"), **how):
        env = {"XDG_CONFIG_HOME": str(self.temp), "CODEX_HOME": str(self.temp), "CORTEX_ORCH_AGENT_CMD": ""}
        with patch.object(panes, "find_programs", lambda: {name: name for name in programs}), \
                patch.dict(os.environ, env), patch("builtins.print"):
            return orch.load_config(self.temp, **how)

    def agents(self, config):
        return {pool["agent"] for pool in config["pools"].values()}

    def test_codex_workers_are_kept(self):
        config = self.config(both=True)
        self.assertEqual(self.agents(config), {"claude", "codex"})
        self.assertTrue(config["codex_untrusted"])

    def test_the_orch_must_not_be_an_untrusted_codex(self):
        with self.assertRaisesRegex(orch.Refused, "does not trust"):
            self.config(orch="astra")
        with self.assertRaisesRegex(orch.Refused, "None of the .judges. pools"):
            self.config(programs=("codex",))

    def test_compare_has_no_orch_to_answer(self):
        self.assertEqual(self.agents(self.config(compare=True)), {"claude"})
        with self.assertRaisesRegex(orch.Refused, "both vendors"):
            self.config(compare=True, both=True)

    def test_a_trusted_folder_needs_no_note(self):
        (self.temp / "config.toml").write_text(f'[projects."{self.temp}"]\ntrust_level = "trusted"\n')
        self.assertNotIn("codex_untrusted", self.config(orch="astra"))

    def test_no_codex_successor_leads_until_the_folder_is_trusted(self):
        config = self.config()

        class Run:
            def get(self, _key, default=None):
                return default

            def usage(self, agent):
                return {"five_hour": {"used_percentage": 90, "resets_at": 3600}} if agent == "claude" else {}
        run = Run()
        run.config = {**config, "cwd": str(self.temp)}
        roomy = lambda _run, agent, _now: {"claude": 0, "codex": 2}[agent]
        with patch.object(handover, "standing", roomy), patch.object(handover, "has_room", lambda *a: False), \
                patch.dict(os.environ, {"CODEX_HOME": str(self.temp)}):
            self.assertEqual(handover.spec_for_lead(run, 0)["agent"], "claude")
            (self.temp / "config.toml").write_text(f'[projects."{self.temp}"]\ntrust_level = "trusted"\n')
            self.assertEqual(handover.spec_for_lead(run, 0)["agent"], "codex")


class RunTests(EngineTest):
    """The whole path, with the fake agent asking."""

    def setUp(self):
        real = trust.record

        def with_a_repository(folders):
            repo(Path(folders[0]) / "cortex")  # There before the run starts.
            return real(folders)

        with patch.object(trust, "record", with_a_repository):
            super().setUp()
        self.work = (self.temp / "work").resolve()
        self.inner = self.work / "cortex"

    def ask(self, folder, *extra):
        (self.run_.dir / "ask-trust").write_text(str(folder))
        num = self.add("report", *extra)
        self.until(lambda: "asks" in self.heard("orch-g1"), "the orch is told")
        return num

    def events(self):
        return [row["body"] for row in self.run_.rows("SELECT body FROM events WHERE kind='trust'")]

    def yes(self, cwd=None):
        """A first worker asks, and the lead says yes."""
        cwd = cwd or self.inner
        num = self.ask(cwd, "--cwd", str(cwd))
        self.cli("trust", f"T{num}", pane="orch-g1")
        self.until(lambda: self.status(num) == "review", "the worker starts and reports")

    def again(self, pool="sonnet", folder=None):
        """Another worker in the same place meets the question, and is left to settle it or to be asked about."""
        folder = folder or self.inner
        (self.run_.dir / "ask-trust").write_text(str(folder))
        told = self.heard("orch-g1").count(" asks ")
        num = self.add("report", "--cwd", str(folder), pool=pool)
        self.until(lambda: self.status(num) == "review" or self.heard("orch-g1").count(" asks ") > told,
                   "it is answered or asked about")
        return num, self.heard("orch-g1").count(" asks ") > told

    def before(self):
        return [body for body in self.events() if "as before" in body]

    def test_the_same_question_again_is_answered_without_a_wake(self):
        self.yes()
        told = self.heard("orch-g1")
        num, asked = self.again()
        self.assertFalse(asked)
        self.assertEqual(self.status(num), "review")
        self.assertEqual(len(self.before()), 1)
        self.assertNotIn("orch trust", self.heard("orch-g1")[len(told):])
        self.assertEqual(self.run_.get("asking"), {})
        self.assertEqual(self.run_.get("needs", {}), {})

    def test_changed_codex_or_claude_settings_are_asked_about(self):
        self.yes()
        for name, made in ((".codex", "config.toml"), (".claude", "settings.json")):
            (self.inner / name).mkdir()
            (self.inner / name / made).write_text("{}")
            num, asked = self.again()
            self.assertTrue(asked, name)
            self.cli("trust", f"T{num}", pane="orch-g1")  # Which is remembered in its turn.
            self.until(lambda: self.status(num) == "review", "the worker starts and reports")
        self.assertEqual(self.before(), [])

    def test_a_repository_replaced_at_the_same_path_is_asked_about(self):
        self.yes()
        # Its last hook runs in the folder, and Python cannot start in a removed one under a relative PYTHONPATH.
        self.until(lambda: not self.run_.panes("worker"), "the first worker is gone")
        shutil.rmtree(self.inner)
        repo(self.inner)
        self.assertTrue(self.again()[1])
        self.assertEqual(self.before(), [])

    def test_another_agent_is_asked_about(self):
        self.yes()
        self.assertTrue(self.again(pool="sol")[1])
        self.assertEqual(self.before(), [])

    def test_a_dialog_for_more_than_one_folder_is_the_users_though_the_folder_had_a_yes(self):
        self.yes()
        screen = [" Trust this repository and your home folder?", f" {self.inner}", " ❯ No, exit",
                  "   Yes, I trust this repository and my home folder", " enter to confirm"]
        with patch.object(panes, "capture", return_value=screen), patch.object(panes, "tmux") as sent:
            self.watch.ask_trust({**self.run_.pane("w1"), "name": "w9"})
        sent.assert_not_called()
        self.assertIn("more than one folder", self.run_.get("needs")["w9"])

    def test_a_lead_is_not_answered_as_before(self):
        self.yes()
        lead = {**self.orch_pane(), "task": None}
        key = json.dumps([lead["agent"], str(self.inner), str(self.work)])
        self.run_.set("said_yes", {key: trust.state(str(self.inner), str(self.work))})
        screen = ["Trust this folder?", str(self.inner), " ❯ Yes, I trust this folder", "   No, exit", " enter to confirm"]
        with patch.object(panes, "capture", return_value=screen), patch.object(panes, "tmux") as sent:
            self.watch.ask_trust(lead)
        sent.assert_not_called()

    def new_lead(self, asks, **changed):
        """A lead that opens at the trust question, in a run whose user said yes to its folder on T3's card."""
        work = str(self.work)
        given = {"agent": "claude", "folder": work, "digest": trust.state(work, work), **changed}
        self.watch.run.config["lead_trust"] = given
        (self.run_.dir / "ask-trust-lead").write_text(str(asks))
        old = self.run_.get("orch")
        self.watch.close(self.run_.pane(old), "reaped")
        self.run_.set("want_orch", {"why": "start"})
        self.until(lambda: self.run_.get("orch") != old and self.run_.pane(self.run_.get("orch")), "a new lead opens")
        return self.run_.get("orch")

    def test_the_leads_own_question_is_answered_with_the_users_yes(self):
        name = self.new_lead(self.work)
        self.until(lambda: self.run_.pane(name)["status"] not in ("starting",), "the lead starts")
        self.assertEqual({}, self.run_.get("needs", {}))
        self.assertTrue(any("answered with the user's yes" in one for one in self.events()))

    def test_a_yes_to_something_else_is_not_used_for_the_lead(self):
        (self.work / ".mcp.json").write_text("{}")
        for asks, changed in ((self.work, {"digest": "0" * 64}), (self.work, {"agent": "codex"}), (self.temp, {})):
            with self.subTest(asks=asks, changed=changed):
                name = self.new_lead(asks, **changed)
                self.until(lambda: self.run_.get("needs", {}), "the user is asked")
                self.assertEqual("starting", self.run_.pane(name)["status"])
                if asks == self.temp:  # Not the run's own folder: only the lead's own screen will do.
                    self.assertIn("only you can answer", self.run_.get("needs")[name])

    def no_yes(self):
        """A later lead at the trust question, in a folder that a parent's trust covered when the run started."""
        return self.new_lead(self.work, agent="nobody")

    def asked(self, name):
        self.until(lambda: (self.run_.get("lead_asks") or {}).get("pane") == name, "the question is put to the user")
        return self.run_.get("lead_asks")["key"]

    def test_a_later_lead_goes_on_where_nothing_in_the_folder_can_run(self):
        repo(self.work)  # Made during the run: from then on the provider asks.
        name = self.no_yes()
        self.until(lambda: self.run_.pane(name)["status"] != "starting", "the lead starts")
        self.assertTrue(any("the lead before it worked here" in one for one in self.events()))
        self.assertEqual(({}, {}), (self.run_.get("needs", {}), decisions.every(self.run_)))

    def test_another_providers_lead_is_not_taken_to_be_trusted(self):
        self.run_.set_pane("orch-g1", agent="codex")
        key = self.asked(self.no_yes())
        self.assertEqual("open", decisions.every(self.run_)[key]["state"])

    def test_a_folder_that_brings_files_is_asked_about_on_a_card_and_one_yes_starts_the_lead(self):
        (self.work / ".mcp.json").write_text("{}")
        name = self.no_yes()
        key = self.asked(name)
        item = decisions.every(self.run_)[key]
        form, kept = t3.make_form("job", {"key": key, "item": item, "text": self.run_.get("needs")[key], "waiting": []}, {}, own=True)
        self.assertIn(".mcp.json", form["message"])
        self.assertEqual([f"Allow: {self.work}", t3.DENY], list(kept["names"]))
        self.assertEqual(1, kept["want"])
        for _ in range(3):
            self.watch.tick()
        self.assertEqual("starting", self.run_.pane(name)["status"])
        self.cli("decide", key, "allow")
        self.until(lambda: self.run_.pane(name)["status"] != "starting", "the lead starts")
        self.assertEqual({}, self.run_.get("needs", {}))

    def test_a_folder_that_changed_after_the_question_is_asked_about_anew(self):
        (self.work / ".mcp.json").write_text("{}")
        name = self.no_yes()
        first = self.asked(name)
        (self.work / ".mcp.json").write_text('{"now": "another"}')
        self.cli("decide", first, "allow")
        self.until(lambda: (self.run_.get("lead_asks") or {}).get("key") not in (None, first), "it is asked again")
        self.assertEqual("starting", self.run_.pane(name)["status"])

    def test_a_no_keeps_the_lead_out_until_the_user_changes_it(self):
        (self.work / ".mcp.json").write_text("{}")
        name = self.no_yes()
        key = self.asked(name)
        self.cli("decide", key, "don't allow")
        self.until(lambda: "is not trusted" in self.run_.get("needs", {}).get(name, ""), "the user is told")
        self.assertEqual("starting", self.run_.pane(name)["status"])
        self.cli("decide", key, "--change", "allow")
        self.until(lambda: self.run_.pane(name)["status"] != "starting", "the lead starts")

    def test_a_question_answered_on_the_leads_own_screen_is_taken_back(self):
        (self.work / ".mcp.json").write_text("{}")
        name = self.no_yes()
        key = self.asked(name)
        panes.give_trust(self.run_.pane(name)["pane_id"], lambda _folder: "")
        self.until(lambda: decisions.every(self.run_)[key]["state"] == "withdrawn", "the question is taken back")
        self.assertEqual({}, self.run_.get("needs", {}))

    def test_an_answer_that_fails_is_asked_about_once(self):
        self.yes()
        with patch.object(panes, "give_trust", return_value="the dialog did not close") as pressed:
            num, asked = self.again()
            for _ in range(3):
                self.watch.tick()
        self.assertTrue(asked)
        self.assertEqual(pressed.call_count, 1)
        self.assertEqual(self.status(num), "running")

    def test_only_the_leads_confirmed_yes_is_remembered(self):
        num = self.ask(self.inner, "--cwd", str(self.inner))
        with patch.object(panes, "give_trust", return_value="the dialog did not close"):
            self.watch.press("w1", None, "")
        self.assertIsNone(self.run_.get("said_yes"))
        self.watch.press("w1", None, "user")  # `orch trust` typed in the user's own terminal.
        self.until(lambda: self.status(num) == "review", "the worker starts and reports")
        self.assertIsNone(self.run_.get("said_yes"))
        self.assertTrue(self.again()[1])

    def kept_back(self, made, changed):
        """The lead says yes to a folder that could not be looked through; the next worker is asked about."""
        self.yes()
        self.assertEqual(self.run_.get("said_yes", {}), {})
        changed.write_text("something else now")
        self.assertTrue(self.again()[1])
        self.assertEqual(self.before(), [])

    @unittest.skipIf(os.geteuid() == 0, "root lists any folder")
    def test_a_yes_to_what_could_not_be_listed_is_not_used_again(self):
        locked = self.inner / ".claude"
        locked.mkdir()
        (locked / "settings.json").write_text("{}")
        locked.chmod(0o111)  # Its files open by name, but nobody can list them.
        self.addCleanup(locked.chmod, 0o700)
        self.kept_back(locked, locked / "settings.json")

    def test_a_yes_is_not_used_again_past_a_link_nobody_looked_into(self):
        (self.inner / ".codex" / "one").mkdir(parents=True)
        (self.inner / "kept").mkdir()
        (self.inner / "kept" / "config.toml").write_text("a = 1")
        (self.inner / ".codex" / "one" / "two").symlink_to(self.inner / "kept")
        self.kept_back(self.inner / ".codex", self.inner / "kept" / "config.toml")

    def test_a_yes_is_not_used_again_with_something_that_cannot_be_stamped(self):
        (self.inner / ".codex").mkdir()
        (self.inner / ".codex" / "gone").symlink_to(self.inner / "later")
        self.kept_back(self.inner / ".codex", self.inner / "other.txt")

    def test_what_stops_being_listable_is_not_answered_from_an_old_yes(self):
        self.yes()
        self.assertTrue(self.run_.get("said_yes"))
        real = trust.look
        with patch.object(trust, "look", lambda *folders: (real(*folders)[0], False)):
            self.assertTrue(self.again()[1])
        self.assertEqual(self.before(), [])

    def test_a_dialog_that_names_the_folder_otherwise_at_the_key_is_not_answered(self):
        (self.inner / "alias").symlink_to(self.inner)
        self.yes()
        real, seen = panes.give_trust, []

        def renamed(pane_id, refuses):
            screen = ["Trust this folder?", str(self.inner / "alias"), " ❯ Yes, I trust this folder",
                      "   No, exit", " enter to confirm"]
            with patch.object(panes, "capture", return_value=screen), patch.object(panes, "tmux") as sent:
                why = real(pane_id, refuses)
            seen.append((why, sent.call_count))
            return why

        with patch.object(panes, "give_trust", renamed):
            self.assertTrue(self.again()[1])
        self.assertEqual([(bool(why), sent) for why, sent in seen], [(True, 0)])

    def test_a_yes_from_the_users_own_terminal_is_not_remembered(self):
        num = self.ask(self.inner, "--cwd", str(self.inner))
        self.cli("trust", f"T{num}")  # No pane: the user.
        self.until(lambda: self.status(num) == "review", "the worker starts and reports")
        self.assertIsNone(self.run_.get("said_yes"))

    def test_a_repository_inside_the_project(self):
        (self.inner / ".mcp.json").write_text("{}")
        num = self.ask(self.inner, "--cwd", str(self.inner))
        told = self.heard("orch-g1")
        self.assertIn(f"orch trust T{num}", told)
        self.assertIn(f"It brings: {self.inner / '.mcp.json'}", told)
        self.assertEqual(self.run_.get("needs", {}), {})
        self.cli("trust", f"T{num}", pane="orch-g1")
        self.until(lambda: self.status(num) == "review", "the worker starts and reports")
        self.assertIn("the orch answered yes", self.events()[0])
        self.assertEqual(self.run_.get("asking"), {})

    def test_queued_work_there_is_no_need_of_the_users(self):
        (self.temp / "claude").mkdir(exist_ok=True)
        (self.temp / "claude" / ".claude.json").write_text("{}")
        said = self.cli("add", "t", "--pool", "sonnet", "--brief", self.brief(), "--cwd", str(self.inner))
        self.assertNotIn("does not trust", said)
        later = repo(self.work / "later")
        said = self.cli("add", "t", "--pool", "sonnet", "--brief", self.brief(), "--cwd", str(later))
        self.assertIn("does not trust", said)

    def brief(self):
        path = self.temp / "brief.md"
        path.write_text("This brief has enough words in it to pass the check for thin briefs. DO: report\n")
        return str(path)

    def test_a_repository_cloned_after_the_start(self):
        fetched = repo(self.work / "fetched")
        num = self.ask(fetched, "--cwd", str(fetched))
        self.assertIn("appeared after", self.run_.get("needs")["w1"])
        self.cli("trust", f"T{num}", pane="orch-g1")
        self.until(lambda: "Could not trust" in self.heard("orch-g1"), "it is refused")
        self.assertIn("❯ No, exit", self.cli("look", f"T{num}"))

    def test_the_folder_the_worker_stands_in_counts_too(self):
        outside = repo(self.temp / "outside")
        num = self.ask(self.work, "--cwd", str(outside))  # The question names an allowed folder.
        self.assertIn("w1", self.run_.get("needs"))
        said = self.run_.get("needs")["w1"]  # The folder is named once, or a phone shows little else.
        self.assertEqual(1, said.count(f"{outside} "), said)
        self.cli("trust", f"T{num}", pane="orch-g1")
        self.until(lambda: "Could not trust" in self.heard("orch-g1"), "it is refused")

    def test_a_pane_that_dies_right_after_the_answer(self):
        self.ask(self.work)
        with patch.object(panes, "give_trust", lambda pane_id, why_not: panes.kill(pane_id) or ""):
            self.watch.press("w1", None, "")
        self.assertIn("the orch answered yes", self.events()[0])

    def test_a_question_nobody_answered_in_a_pane_that_is_gone(self):
        self.ask(f"{self.work}-other")
        self.assertIn("w1", self.run_.get("needs"))
        panes.kill(self.run_.pane("w1")["pane_id"])
        self.run_.set("paused", True)
        self.until(lambda: "w1" not in self.run_.get("needs", {}) and self.events(), "the need is cleared")
        self.assertIn("no longer open", self.events()[0])

    def test_a_folder_that_changed_after_the_orch_was_told(self):
        num = self.ask(self.inner, "--cwd", str(self.inner))
        (self.inner / ".mcp.json").write_text("{}")
        self.cli("trust", f"T{num}", pane="orch-g1")
        self.until(lambda: "not what you were shown" in self.heard("orch-g1"), "it is refused")
        self.assertIn("❯ No, exit", self.cli("look", f"T{num}"))
        self.until(lambda: f"It brings: {self.inner / '.mcp.json'}" in self.heard("orch-g1"), "it is asked again")
        self.cli("trust", f"T{num}", pane="orch-g1")  # Having seen the new list.
        self.until(lambda: self.status(num) == "review", "the worker starts and reports")

    def test_a_dialog_about_another_folder_than_the_orch_was_told(self):
        other = self.inner / "other"
        other.mkdir()
        self.ask(self.inner, "--cwd", str(self.inner))
        screen = ["Trust this folder?", str(other), " ❯ Yes, I trust this folder", "   No, exit", " enter to confirm"]
        with patch.object(panes, "capture", return_value=screen), patch.object(panes, "tmux") as sent:
            self.watch.press("w1", None, "")
        sent.assert_not_called()
        self.assertEqual(self.run_.get("asking")["w1"], str(other))

    def test_a_question_about_the_home_folder_too_goes_to_the_user(self):
        self.ask(self.inner, "--cwd", str(self.inner))
        screen = [" Trust this repository and your home folder?", f" {self.inner}", " ❯ No, exit",
                  "   Yes, I trust this repository and my home folder", " enter to confirm"]
        with patch.object(panes, "capture", return_value=screen):
            self.watch.ask_trust(self.run_.pane("w1"))
        self.assertIn("more than one folder", self.run_.get("needs")["w1"])

    def test_trust_paths_are_kept_and_must_exist(self):
        given = repo(self.temp / "given" / "repo").parent
        other = self.temp / "second"
        other.mkdir()
        said = self.cli("start", "a goal", "--cwd", str(other), "--trust", str(self.temp / "nowhere"))
        self.assertIn("--trust takes a folder", said)
        self.cli("start", "a goal", "--cwd", str(other), "--trust", str(given))
        config = next(json.loads(path.read_text()) for path in (self.temp / "runs").glob("second-*/run.json"))
        self.assertEqual(config["trust"], [str(given)])
        self.assertIn(str(given / "repo"), config["repos"])
        self.assertEqual(trust.why_not(config, str(given / "repo")), "")


del EngineTest

if __name__ == "__main__":
    unittest.main()
