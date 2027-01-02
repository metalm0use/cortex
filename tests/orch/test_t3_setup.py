"""`cortex orch t3 [setup|undo]`: T3 Code's settings, changed only after a yes. A fake `t3` and temporary folders."""

from __future__ import annotations

import contextlib
import io
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
SCRIPTS = ROOT / "skills" / "harness" / "panoptes" / "scripts"
sys.path.insert(0, str(SCRIPTS))

import t3  # noqa: E402

# Projects are kept in FAKE_T3/projects.json, every call in FAKE_T3/calls. FAKE_T3/down or /busy changes the answers.
FAKE = """
import json, os, sys
home, args = os.environ["FAKE_T3"], sys.argv[1:]
with open(home + "/calls", "a") as log:
    log.write(" ".join(args) + "\\n")
def fail(text):
    print(text, file=sys.stderr)
    sys.exit(1)
try:
    projects = json.load(open(home + "/projects.json"))
except OSError:
    projects = {}
if os.path.exists(home + "/down"):
    fail("No running T3 Code server uses this folder. Start T3 Code, then retry.")
if args[0] == "thread":
    folder = args[args.index("--project") + 1]
    if not any(folder == one or folder.startswith(one + "/") for one in projects.values()):
        fail(f"No T3 Code project matches '{folder}'. Pass a project id or a path inside a project.")
    print("[]")
elif args[1] == "add":
    if args[2] in projects.values():
        fail("ProjectAlreadyExistsError: An active project already exists")
    ident = f"id-{len(projects) + 1}"
    projects[ident] = args[2]
    print(f"Added project {ident} (name) at {args[2]}.")
elif args[1] == "remove":
    if os.path.exists(home + "/busy"):
        fail("[10:00] ERROR (#2): ProjectNotEmptyError: Project is not empty.\\n    at somewhere")
    if args[2] not in projects:
        fail("ProjectNotFoundError: No active project found")
    del projects[args[2]]
json.dump(projects, open(home + "/projects.json", "w"))
"""

# As a person might have written it: their own order, spacing and inline lists, and secrets right beside our place.
THEIRS = """{
    "apiKey": "sk-live-abcdefgh12345678",
    "providerInstances": {
        "codex": {"driver": "codex", "enabled": false,
                  "environment": [{"name": "OPENAI_API_KEY", "value": "hunter2-very-secret"}]},
        "claudeAgent": {"driver": "claudeAgent", "config": {}}
    },
    "list": [1,   2, 3],
    "password": "correct-horse-battery"
}
"""
SECRETS = ("sk-live", "hunter2", "correct-horse", "OPENAI_API_KEY", "apiKey")


class Setup(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)
        self.bin, self.state, self.work = self.tmp / "bin", self.tmp / "fake", self.tmp / "work"
        self.settings = self.tmp / "t3" / "userdata" / "settings.json"
        for folder in (self.bin, self.state, self.work, self.settings.parent, self.tmp / "home"):
            folder.mkdir(parents=True)
        for name, body in (("t3", FAKE), ("cortex", "")):
            (self.bin / name).write_text(f"#!{sys.executable}\n{body}")
            (self.bin / name).chmod(0o755)
        self.cortex = str(self.bin / "cortex")
        env = patch.dict(os.environ, {"PATH": str(self.bin), "HOME": str(self.tmp / "home"), "T3CODE_HOME": str(self.tmp / "t3"),
                                      "FAKE_T3": str(self.state)})
        env.start()
        self.addCleanup(env.stop)
        for name in ("CORTEX_ORCH_PANE", "XDG_CONFIG_HOME"):
            os.environ.pop(name, None)
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(self.work)

    # -- helpers ----------------------------------------------------------
    def run_step(self, step=None, answer=None, terminal=True):
        """(result, output). answer: what is typed at the question, or a function that runs then."""
        asked = []

        def typed(prompt):
            asked.append(prompt)
            return answer() if callable(answer) else answer

        out = io.StringIO()
        with patch("builtins.input", typed), patch.object(sys, "stdin") as stdin, contextlib.redirect_stdout(out):
            stdin.isatty.return_value = terminal
            done = t3.setup(step, False)
        self.asked = asked
        return done, out.getvalue()

    def stopped(self, step="setup"):
        with self.assertRaises(t3.Stop) as caught:
            self.run_step(step, "y")
        return str(caught.exception)

    def write(self, text):
        self.settings.write_bytes(text.encode())

    def text(self):
        return self.settings.read_bytes().decode()

    def data(self):
        return json.loads(self.text())

    def backups(self):
        return sorted(self.settings.parent.glob("settings.json.backup-*"))

    def calls(self):
        path = self.state / "calls"
        return path.read_text().splitlines() if path.exists() else []

    def projects(self):
        path = self.state / "projects.json"
        return json.loads(path.read_text()) if path.exists() else {}

    def entry(self):
        return {"driver": "acpRegistry", "displayName": "Panoptes", "enabled": True,
                "config": {"source": "local", "commandPath": self.cortex, "commandArgs": ["orch", "t3-agent"]}}

    # -- asking -----------------------------------------------------------
    def test_shows_then_asks_and_a_no_changes_nothing(self):
        self.write(THEIRS)
        for answer in ("n", "", "nope"):
            done, out = self.run_step("setup", answer)
            self.assertFalse(done)
            self.assertEqual(len(self.asked), 1)
        self.assertEqual((self.text(), self.backups(), self.projects()), (THEIRS, [], {}))
        for wanted in (str(self.settings), '+    "panoptes": {', self.cortex, f"{self.settings}.backup-",
                       f"t3 project add {self.work}", "will show:", "will keep:", "not perfectly", "reaches a run",
                       "Nothing changed."):
            self.assertIn(wanted, out)

    def test_end_of_input_is_a_no(self):
        def interrupted():
            raise EOFError

        self.write(THEIRS)
        self.assertFalse(self.run_step("setup", interrupted)[0])
        self.assertEqual(self.text(), THEIRS)

    def test_no_terminal_means_no_change(self):
        self.write(THEIRS)
        done, out = self.run_step("setup", "y", terminal=False)
        self.assertEqual((done, self.asked, self.text(), self.projects()), (False, [], THEIRS, {}))
        self.assertIn("--yes", out)

    def test_nothing_else_of_the_file_is_printed(self):
        self.write(THEIRS)
        out = self.run_step("setup", "y")[1] + self.run_step("undo", "n")[1] + self.run_step()[1]
        for secret in SECRETS:
            self.assertNotIn(secret, out)

    def test_a_file_on_one_line_is_not_printed_either(self):
        self.write('{"apiKey":"sk-live-abcdefgh12345678","providerInstances":{}}')
        self.assertNotIn("sk-live", self.run_step("setup", "y")[1])
        self.assertEqual(self.data()["providerInstances"]["panoptes"], self.entry())
        self.assertEqual(self.text().count("\n"), 0)

    # -- the rest of the file ----------------------------------------------
    def test_all_else_stays_byte_for_byte_and_undo_gives_the_same_file(self):
        for before in (THEIRS, THEIRS.replace("\n", "\r\n"), '{\n  "a": 1\n}\n', '{"providerInstances":{"x":{}},"b":[ ]}',
                       '{}', '{\n  "providerInstances": {}\n}', '{\n\t"z": 1,\n\t"a": {"b": "}{,"}\n}\n'):
            self.write(before)
            self.assertTrue(self.run_step("setup", "y")[0])
            after = self.text()
            self.assertEqual(self.data()["providerInstances"]["panoptes"], self.entry(), before)
            old = json.loads(before)
            rest = {key: value for key, value in self.data().items() if key != "providerInstances"}
            self.assertEqual(rest, {key: value for key, value in old.items() if key != "providerInstances"})
            self.assertEqual("\r\n" in after, "\r\n" in before)
            if len(before) > 30:  # Every line of theirs is still there, as it was.
                self.assertLessEqual(set(before.splitlines()) - {'{"providerInstances":{"x":{}},"b":[ ]}',
                                                                 '  "providerInstances": {}'}, set(after.splitlines()))
            self.assertTrue(self.run_step("undo", "y")[0])
            self.assertEqual(self.text(), before)

    def test_mode_and_link_stay(self):
        real = self.tmp / "dotfiles.json"
        real.write_text(THEIRS)
        real.chmod(0o640)
        self.settings.symlink_to(real)
        self.run_step("setup", "y")
        self.assertTrue(self.settings.is_symlink())
        self.assertEqual(stat.S_IMODE(real.stat().st_mode), 0o640)
        self.assertIn("panoptes", real.read_text())
        [backup] = self.backups()
        self.assertEqual((backup.read_text(), stat.S_IMODE(backup.stat().st_mode), backup.is_symlink()), (THEIRS, 0o600, False))

    def test_a_backup_is_never_written_over(self):
        self.write(THEIRS)
        with patch.object(t3.time, "strftime", return_value="20260101-000000"):
            self.run_step("setup", "y")
            changed = self.text()
            self.run_step("undo", "y")
        first, second = self.backups()
        self.assertEqual((first.read_text(), second.read_text()), (THEIRS, changed))

    def test_a_new_file_never_goes_over_one_that_appeared(self):
        self.write("theirs")
        with self.assertRaises(FileExistsError):
            t3.create(str(self.settings), b"ours", 0o600)
        self.assertEqual(self.text(), "theirs")

    def test_a_file_that_cannot_be_edited_is_left(self):
        for bad in ('{"a": 1,}', '// mine\n{}', '[1]', '"x"', '{"a": NaN}', '{"providerInstances": []}',
                    '{"providerInstances": {}, "providerInstances": {}}', '{"providerInstances": {"a": 1, "a": 2}}', ""):
            self.write(bad)
            for step in ("setup", "undo"):
                self.assertIn("Nothing changed", self.stopped(step), bad)
            self.assertEqual((self.text(), self.backups()), (bad, []))
        self.assertEqual([call for call in self.calls() if call.startswith("project")], [])

    def test_no_settings_folder(self):
        shutil.rmtree(self.tmp / "t3")
        self.assertIn("Start T3 Code once", self.stopped())
        self.assertFalse((self.tmp / "t3").exists())

    def test_a_file_not_written_yet_is_made_private(self):
        done, out = self.run_step("setup", "y")
        self.assertTrue(done)
        self.assertIn("nothing to back up", out)
        self.assertEqual(self.data(), {"providerInstances": {"panoptes": self.entry()}})
        self.assertEqual(stat.S_IMODE(self.settings.stat().st_mode), 0o600)

    def test_changed_while_asked(self):
        for before in (THEIRS, None):
            self.settings.unlink(missing_ok=True)
            if before:
                self.write(before)

            def meanwhile():
                self.write('{"new": true}')
                return "y"

            with self.assertRaises(t3.Stop) as caught:
                self.run_step("setup", meanwhile)
            self.assertIn("changed while you were asked", str(caught.exception))
            self.assertEqual((self.text(), self.backups(), self.projects()), ('{"new": true}', [], {}))

    def test_changed_between_the_backup_and_the_write(self):
        self.write(THEIRS)
        real = t3.create

        def create(path, data, mode):
            real(path, data, mode)
            if path.endswith(".tmp"):
                self.write('{"new": true}')

        with patch.object(t3, "create", create):
            self.assertIn("changed while", self.stopped())
        self.assertEqual(self.text(), '{"new": true}')
        self.assertEqual(list(self.settings.parent.glob("*.tmp")), [])

    def test_a_write_that_fails_leaves_the_file(self):
        self.write(THEIRS)
        with patch.object(t3.os, "replace", side_effect=OSError(28, "No space left on device")):
            self.assertIn("No space left", self.stopped())
        self.assertEqual(self.text(), THEIRS)
        self.assertEqual(list(self.settings.parent.glob("*.tmp")), [])

    # -- our entry and others ----------------------------------------------
    def test_already_there(self):
        self.write(THEIRS)
        self.run_step("setup", "y")
        after, backups = self.text(), self.backups()
        done, out = self.run_step("setup", "y")
        self.assertEqual((done, self.asked, self.text(), self.backups()), (True, [], after, backups))
        self.assertIn("Already set up", out)

    def test_ours_is_updated_and_keeps_what_was_added_to_it(self):
        mine = self.entry()
        mine.update(enabled=False, displayName="My view", environment=[{"name": "K", "value": "hunter2"}])
        mine["config"].update(commandPath="/old/cortex", customModels=["hunter2-model"])
        self.write(json.dumps({"providerInstances": {"panoptes": mine}}, indent=2))
        done, out = self.run_step("setup", "y")
        self.assertTrue(done)
        mine.update(enabled=True)
        mine["config"]["commandPath"] = self.cortex
        self.assertEqual(self.data()["providerInstances"]["panoptes"], mine)
        self.assertIn('-  "config.commandPath": "/old/cortex"', out)
        self.assertNotIn("hunter2", out)
        out = self.run_step("undo", "y")[1]
        self.assertNotIn("hunter2", out)
        mine.update(enabled=False)
        mine["config"]["commandPath"] = "/old/cortex"
        self.assertEqual(self.data(), {"providerInstances": {"panoptes": mine}}, "it was there before, so it stays")
        self.assertEqual(list(self.settings.parent.glob("panoptes-setup*")), [])

    def test_undo_leaves_what_was_changed_since_setup(self):
        mine = self.entry()
        mine["enabled"] = False
        del mine["config"]["commandPath"]
        self.write(json.dumps({"providerInstances": {"panoptes": mine}}, indent=2))
        self.run_step("setup", "y")
        (self.bin / "other").write_text("")
        now = self.data()
        now["providerInstances"]["panoptes"]["enabled"] = False
        self.write(json.dumps(now, indent=2))
        out = self.run_step("undo", "y")[1]
        self.assertIn("since setup stays", out)
        self.assertEqual(self.data(), {"providerInstances": {"panoptes": mine}})

    def test_undo_without_a_record_of_making_the_entry_leaves_it(self):
        before = json.dumps({"providerInstances": {"panoptes": self.entry()}})
        self.write(before)
        self.run_step("setup", "y")
        out = self.run_step("undo", "y")[1]
        self.assertIn("it stays", out)
        self.assertEqual((self.text(), self.backups()), (before, []))

    def test_one_of_the_same_name_that_is_not_ours(self):
        for other in ({"driver": "codex", "config": {}}, {"driver": "acpRegistry", "config": {"source": "registry"}},
                      {"driver": "acpRegistry", "config": {"source": "local", "commandPath": "/x/agent.py"}}, "text"):
            before = json.dumps({"providerInstances": {"panoptes": other}})
            self.write(before)
            self.assertIn("left alone", self.stopped())
            out = self.run_step("undo", "y")[1]
            self.assertIn("it stays", out)
            self.assertEqual((self.text(), self.backups()), (before, []))

    def test_no_cortex_on_the_path(self):
        (self.bin / "cortex").unlink()
        self.write(THEIRS)
        self.assertIn("no `cortex` command", self.stopped())
        self.assertEqual(self.text(), THEIRS)

    def test_the_installed_cortex_by_its_full_path(self):
        self.write("{}")
        os.environ["PATH"] = os.path.relpath(self.bin)
        self.run_step("setup", "y")
        self.assertEqual(self.data()["providerInstances"]["panoptes"]["config"]["commandPath"], self.cortex)

    # -- undo -------------------------------------------------------------
    def test_undo_keeps_what_changed_since(self):
        self.write(THEIRS)
        self.run_step("setup", "y")
        now = self.data()
        now["later"] = True  # T3 or the user writes the file again, in its own layout.
        now["providerInstances"]["new"] = {"driver": "codex"}
        self.write(json.dumps(now, indent=2))
        done, out = self.run_step("undo", "n")
        self.assertEqual((done, len(self.asked), self.data()), (False, 1, now))
        self.assertIn('-    "panoptes": {', out)
        self.assertTrue(self.run_step("undo", "y")[0])
        del now["providerInstances"]["panoptes"]
        self.assertEqual(self.data(), now)
        self.assertEqual(self.projects(), {})
        self.assertEqual(self.run_step("undo", "y")[1], "Nothing to undo.\n")

    def test_undo_takes_out_the_section_only_if_setup_made_it(self):
        self.write('{\n  "a": 1\n}\n')
        self.run_step("setup", "y")
        self.run_step("undo", "y")
        self.assertEqual(self.data(), {"a": 1})
        self.write('{"providerInstances": {}}')
        self.run_step("setup", "y")
        self.run_step("undo", "y")
        self.assertEqual(self.data(), {"providerInstances": {}})

    def test_undo_without_a_terminal(self):
        self.write("{}")
        self.run_step("setup", "y")
        after = self.text()
        done, _ = self.run_step("undo", "y", terminal=False)
        self.assertEqual((done, self.text(), len(self.projects())), (False, after, 1))

    # -- the project -------------------------------------------------------
    def test_a_project_is_added_after_the_same_yes_and_removed_by_undo(self):
        self.write("{}")
        self.run_step("setup", "y")
        self.assertEqual((len(self.asked), self.projects()), (1, {"id-1": str(self.work)}))
        out = self.run_step("undo", "y")[1]
        self.assertIn("t3 project remove id-1", out)
        self.assertEqual(self.projects(), {})
        self.assertEqual(list(self.settings.parent.glob("panoptes-setup*")), [])

    def test_a_project_that_was_there_is_neither_added_nor_removed(self):
        (self.state / "projects.json").write_text(json.dumps({"theirs": str(self.tmp)}))
        self.write("{}")
        out = self.run_step("setup", "y")[1]
        self.assertNotIn("project add", out)
        self.run_step("undo", "y")
        self.assertEqual(self.projects(), {"theirs": str(self.tmp)})
        self.assertEqual([call for call in self.calls() if call.startswith("project")], [])

    def test_entry_there_but_no_project(self):
        self.write("{}")
        self.run_step("setup", "y")
        os.chdir(self.tmp / "home")
        self.assertFalse(self.run_step("setup", "n")[0])
        self.assertEqual(len(self.projects()), 1)
        self.assertTrue(self.run_step("setup", "y")[0])
        self.assertEqual(len(self.projects()), 2)
        self.run_step("undo", "y")
        self.assertEqual(self.projects(), {})

    def test_server_not_answering(self):
        (self.state / "down").touch()
        self.write("{}")
        done, out = self.run_step("setup", "y")
        self.assertTrue(done)
        self.assertIn("run this again", out)
        self.assertEqual([call for call in self.calls() if call.startswith("project")], [])

    def test_a_project_with_threads_stays_and_is_tried_again(self):
        self.write("{}")
        self.run_step("setup", "y")
        (self.state / "busy").touch()
        done, out = self.run_step("undo", "y")
        self.assertFalse(done)
        self.assertIn("stays: T3 Code would not remove it (Project is not empty.)", out)
        self.assertNotIn("--force", " ".join(self.calls()))
        self.assertEqual(self.data(), {})
        (self.state / "busy").unlink()
        self.assertTrue(self.run_step("undo", "y")[0])
        self.assertEqual(self.projects(), {})

    def test_a_project_the_user_removed_is_forgotten(self):
        self.write("{}")
        self.run_step("setup", "y")
        (self.state / "projects.json").write_text("{}")
        done, out = self.run_step("undo", "y")
        self.assertTrue(done)
        self.assertIn("gone already", out)
        self.assertEqual(self.run_step("undo", "y")[1], "Nothing to undo.\n")

    # -- would it work ------------------------------------------------------
    def test_status_says_what_is_missing_and_changes_nothing(self):
        self.write(THEIRS)
        done, out = self.run_step()
        self.assertFalse(done)
        self.assertIn('has no "panoptes" provider', out)
        self.assertIn("no T3 Code project covers", out)
        self.assertEqual((self.text(), self.projects(), self.asked), (THEIRS, {}, []))
        self.run_step("setup", "y")
        done, out = self.run_step()
        self.assertTrue(done, out)
        self.assertIn("would work", out)

        config = self.tmp / "home" / ".config" / "cortex" / "orch.json"
        config.parent.mkdir(parents=True)
        config.write_text('{"t3": "off"}')
        self.assertIn("switched off", self.run_step()[1])
        config.unlink()
        (self.state / "down").touch()
        self.assertIn("could not be asked: No running", self.run_step()[1])
        (self.state / "down").unlink()
        now = self.data()
        now["providerInstances"]["panoptes"]["enabled"] = False
        self.write(json.dumps(now))
        self.assertIn("is disabled", self.run_step()[1])
        now["providerInstances"]["panoptes"].update(enabled=True)
        now["providerInstances"]["panoptes"]["config"]["commandPath"] = "/gone/cortex"
        self.write(json.dumps(now))
        self.assertIn("is not there", self.run_step()[1])
        (self.bin / "t3").unlink()
        self.assertIn("t3 is not on your PATH", self.run_step()[1])

    # -- the command line -----------------------------------------------------
    def orch(self, *args, **env):
        return subprocess.run([sys.executable, str(SCRIPTS / "orch.py"), "t3", *args], capture_output=True, text=True,
                              stdin=subprocess.DEVNULL, env={**os.environ, **env}, timeout=60)

    def test_command_line(self):
        self.write(THEIRS)
        found = self.orch("setup")
        self.assertEqual((found.returncode, self.text()), (1, THEIRS))
        self.assertIn("no terminal", found.stdout)
        self.assertEqual(self.orch("setup", "--yes").returncode, 0)
        self.assertIn("panoptes", self.data()["providerInstances"])
        self.assertEqual(self.orch().returncode, 0)
        self.assertEqual(self.orch("undo", "--yes").returncode, 0)
        self.assertEqual(self.text(), THEIRS)
        self.write("[]")
        found = self.orch("setup", "--yes")
        self.assertEqual(found.returncode, 1)
        self.assertIn("does not hold a JSON object", found.stderr)
        self.assertNotIn("Traceback", found.stderr)

    def test_a_pane_of_a_run_is_refused(self):
        self.write(THEIRS)
        for step in ("setup", "undo"):
            found = self.orch(step, "--yes", CORTEX_ORCH_PANE="w1")
            self.assertEqual(found.returncode, 1)
            self.assertIn("pane of a run", found.stderr)
        self.assertEqual((self.text(), self.calls()), (THEIRS, []))


if __name__ == "__main__":
    unittest.main()
