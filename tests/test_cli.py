import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from typer.testing import CliRunner


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from cortex_cli import main


def load_small_installer(root: Path):
    """The real installer, minus the one skill with a huge payload."""
    module = REAL_LOAD_INSTALLER(root)
    load_all = module.load_skills
    module.load_skills = lambda: [s for s in load_all() if s.skill_id != "presentation/frontend-slides"]
    return module


REAL_LOAD_INSTALLER = main.load_installer


class CliTestCase(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.tmp = Path(temp.name)
        self.codex = self.tmp / "codex" / "skills"
        self.claude = self.tmp / "claude" / "skills"
        env = {
            "HOME": str(self.tmp / "home"),
            "USERPROFILE": str(self.tmp / "home"),
            "CODEX_HOME": str(self.codex.parent),
            "CLAUDE_HOME": str(self.claude.parent),
            "CORTEX_ROOT": str(ROOT),
            "COLUMNS": "200",
        }
        self.start(patch.dict(os.environ, env))
        self.start(patch.object(main, "load_installer", load_small_installer))
        # The vault checks have their own tests and rewrite files in the repo.
        self.start(patch.object(main, "run_checks", return_value=True))

    def start(self, patcher) -> None:
        patcher.start()
        self.addCleanup(patcher.stop)

    def cortex(self, *args: str) -> str:
        result = CliRunner().invoke(main.app, list(args))
        self.assertEqual(result.exit_code, 0, result.output)
        return result.output


class InstallTests(CliTestCase):
    def test_install_everything_then_status_is_current(self) -> None:
        self.cortex("install")

        output = self.cortex("status", "--all")

        self.assertIn("current", output)
        for state in ("stale", "missing", "orphan", "unmanaged"):
            self.assertNotIn(state, output)

    def test_install_repairs_an_edited_package(self) -> None:
        self.cortex("install", "prompting/patterns")
        installed = next(self.claude.glob("*/scripts/prompt_lint.py"))
        original = installed.read_bytes()
        installed.write_text("edited\n", encoding="utf-8")

        self.assertIn("stale", self.cortex("status"))
        self.cortex("install", "prompting/patterns")

        self.assertEqual(installed.read_bytes(), original)

    def test_full_install_prunes_only_this_vaults_orphans(self) -> None:
        self.cortex("install", "pcap", "--agents", "claude")
        installer = main.load_installer(ROOT)
        (package,) = self.claude.iterdir()
        orphan = self.claude / "gone-skill"
        foreign = self.claude / "other-vault"
        handmade = self.claude / "handmade"
        for target, vault_root in ((orphan, str(ROOT)), (foreign, str(self.tmp / "elsewhere"))):
            shutil.copytree(package, target)
            data = installer.read_json(target / installer.METADATA_FILE)
            data.update(source_skill_id="gone/skill", install_name=target.name, vault_root=vault_root)
            installer.write_json(target / installer.METADATA_FILE, data)
        handmade.mkdir()
        (handmade / "SKILL.md").write_text("mine\n", encoding="utf-8")

        self.cortex("install", "--agents", "claude")

        self.assertFalse(orphan.exists())
        self.assertTrue(foreign.is_dir())
        self.assertEqual((handmade / "SKILL.md").read_text(encoding="utf-8"), "mine\n")

    def test_unmanaged_folder_with_a_skill_name_is_not_overwritten(self) -> None:
        self.cortex("install", "pcap", "--agents", "claude")
        (package,) = self.claude.iterdir()
        shutil.rmtree(package)
        package.mkdir()
        (package / "SKILL.md").write_text("mine\n", encoding="utf-8")

        output = self.cortex("install", "pcap", "--agents", "claude")

        self.assertIn("left alone", output)
        self.assertEqual((package / "SKILL.md").read_text(encoding="utf-8"), "mine\n")

    def test_dry_run_writes_nothing(self) -> None:
        self.cortex("install", "pcap", "--dry-run")

        self.assertFalse(self.codex.exists())
        self.assertFalse(self.claude.exists())

    def test_remove_deletes_named_packages_only(self) -> None:
        self.cortex("install", "pcap", "ja4")

        self.cortex("remove", "pcap", "--yes")

        for home in (self.codex, self.claude):
            self.assertEqual([path.name for path in home.iterdir()], ["ja4"])


class CommandSurfaceTests(unittest.TestCase):
    def test_retired_command_names_its_replacement(self) -> None:
        result = CliRunner().invoke(main.app, ["sync"])

        self.assertNotEqual(result.exit_code, 0)
        self.assertIn("cortex install", result.output)

    def test_ok_check_does_not_write(self) -> None:
        generated = [ROOT / "skills" / "meta" / name / "SKILL.md" for name in ("index", "source-manifest")]
        before = [(path.read_bytes(), path.stat().st_mtime_ns) for path in generated]

        # Pass or fail depends on the state of the vault; writing must not.
        with patch.dict(os.environ, {"CORTEX_ROOT": str(ROOT)}):
            CliRunner().invoke(main.app, ["ok", "--check"])

        self.assertEqual([(path.read_bytes(), path.stat().st_mtime_ns) for path in generated], before)


if __name__ == "__main__":
    unittest.main()
