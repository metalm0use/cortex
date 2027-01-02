"""Check worker places using small, temporary Git indexes and source files."""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
SCRIPTS = HERE.parents[1] / "skills" / "harness" / "panoptes" / "scripts"
sys.path.insert(0, str(SCRIPTS))

import places  # noqa: E402
import project_map  # noqa: E402
from store import Run  # noqa: E402


class PlacesTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="orch-places-")
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name)
        self.root = self.home / "prój ect"
        self.root.mkdir()
        self.git("init", "-q")

    def git(self, *args):
        subprocess.run(["git", "-C", str(self.root), *args], check=True, capture_output=True)

    def write(self, name, text, *, track=True):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(text if isinstance(text, bytes) else text.encode("utf-8"))
        if track:
            self.git("add", "--", name)
        return path

    def test_python_ranges_and_names(self):
        path = self.write("one.py", """LIMIT: int = (
    4
)
mutable = 2
class Box:
    @wrap
    async def open(self):
        def local():
            pass
        return local()
    class Inner:
        pass

def top():
    pass
""")
        self.assertEqual(places.outline(path), [
            ("LIMIT", 1, 3), ("Box", 5, 12), ("Box.open", 6, 10),
            ("Box.Inner", 11, 12), ("top", 14, 15),
        ])
        broken = self.write("broken.py", "def still_here(\n")
        self.assertEqual(places.outline(broken), [("still_here", 1, 1)])
        latin = self.write("latin.py", b"# coding: latin-1\ndef caf\xe9(): pass\n")
        self.assertEqual(places.outline(latin), [("café", 2, 2)])

    def test_pattern_declarations(self):
        snippets = {
            "one.js": ("/*\nfunction absent() {}\n*/\nexport function here() {}\n", 4),
            "one.ts": ("export interface here {}\n", 1),
            "one.go": ("package demo\nfunc (c *Counter) here() {}\n", 2),
            "one.rs": ("pub(crate) async fn here() {}\n", 1),
            "Here.java": ("class Here {\n  private int here() { return 1; }\n}\n", 2),
            "one.c": ("int here(void)\n{\n  return 0;\n}\n", 1),
            "one.sh": ("here() {\n    :\n}\n", 1),
        }
        for name, (body, line) in snippets.items():
            with self.subTest(name=name):
                self.assertIn(("here", line, line), places.outline(self.write(name, body)))
        self.assertNotIn("absent", [item.name for item in places.outline(self.root / "one.js")])

    def test_markdown_ranges_skip_fenced_headings(self):
        path = self.write("README.md", "# First\n## Child\n```md\n## Example\n```\ntext\nLast\n====\n")
        self.assertEqual(places.outline(path), [("First", 1, 6), ("Child", 2, 6), ("Last", 7, 8)])

    def test_unsupported_input(self):
        binary = self.write("binary.py", b"def first():\x00")
        invalid = self.write("invalid.ts", b"\xff")
        large = self.root / "large.py"
        with large.open("wb") as stream:
            stream.truncate(places.FILE_BYTES + 1)
        for path in (binary, invalid, large, self.root / "missing.py", self.root, None, "bad\x00.py",
                     self.write("plain.txt", "def first(): pass\n")):
            with self.subTest(path=path):
                self.assertIsNone(places.outline(path))

    def test_matches_only_unique_names_and_explicit_imports(self):
        for name, text in {
            "lib/core.py": "", "lib/other.py": "", "also/other.py": "",
            "lib/ui.ts": "", "lib/item.go": "", "lib/ignored.ts": "",
            "tests/test_core.py": "pass\n",
            "tests/test_flow.py": "import core\nimport lib.other\n",
            "tests/test_other.py": "pass\n",
            "tests/flow.test.ts": "import {open} from '../lib/ui';\n// import '../lib/ignored';\n",
            "tests/item_test.go": "package demo\n",
        }.items():
            self.write(name, text)
        self.write("tests/test_hidden.py", "import lib.core\n", track=False)
        self.assertEqual(places.tests_for(self.root, self.root / "lib/core.py", None),
                         ["tests/test_core.py", "tests/test_flow.py"])
        self.assertEqual(places.tests_for(self.root, "lib/core.py", ["tests/test_core.py", "tests/test_hidden.py"]),
                         ["tests/test_core.py"])
        self.assertEqual(places.tests_for(self.root, "lib/other.py", None), ["tests/test_flow.py"])
        self.assertEqual(places.tests_for(self.root, "also/other.py", None), [])
        self.assertEqual(places.tests_for(self.root, "lib/ui.ts", None), ["tests/flow.test.ts"])
        self.assertEqual(places.tests_for(self.root, "lib/ignored.ts", None), [])
        self.assertEqual(places.tests_for(self.root, "lib/item.go", None), ["tests/item_test.go"])

    def test_literal_mentions_and_ambiguity(self):
        special = "naïve dir/it\'s `quoted`\nname.py"
        for name in ("one.py", "sub/one.py", "sub/unique.py", special, "glob[1].py", "file.py:120"):
            self.write(name, "line\n")
        self.write("untracked.py", "line\n", track=False)
        text = f"one.py untracked.py other/unique.py unique.py.bak sub/one.py:120-140, `unique.py:2`, {self.root / special}:5. './one.py' glob[1].py file.py:120"
        self.assertEqual(places.named_in(text, self.root),
                         ["sub/one.py", "sub/unique.py", special, "one.py", "glob[1].py", "file.py:120"])

    def test_a_colon_after_a_name_ends_it_like_a_full_stop(self):
        for name in ("parser.py", "other.py", "third.py"):
            self.write(name, "line\n" * 130)
        text = "parser.py: fix it (other.py:) not third.py:thing"
        self.assertEqual(places.named_in(text, self.root), ["parser.py", "other.py"])
        self.assertEqual([place[:2] for place in places.from_report("parser.py:120: here", self.root)], [("parser.py", 120)])

    def test_finding_places_stops_at_the_time_limit_and_says_so(self):
        self.write("parser.py", "def read(): pass\n")
        cut = []
        with patch.object(places, "MAP_SECONDS", 0):
            self.assertEqual(places.named_in("parser.py", self.root, cut=cut), [])
            self.assertEqual(places.from_report("parser.py:1", self.root, cut=cut), [])
        self.assertTrue(cut)
        self.assertIn("some may be missing", places.for_brief(self.root, [], [], cut=True))
        self.assertNotIn("some may be missing", places.for_brief(self.root, ["parser.py"], []))

    def test_report_bounds_and_quotes(self):
        name = "sp ace\nfile.py"
        self.write(name, "\n".join(["# starts `a`\u2028## next" + "x" * 140, *["pass"] * 30]))
        self.write("ghost.py", "pass\n").unlink()
        self.write("untracked.py", "pass\n", track=False)
        refs = [f"{name}:{line}" for line in range(2, 31)]
        report = f"`{name}`:1 {name}:1 {name}:999 {name}:0 ghost.py:1 untracked.py:1 " + " ".join(refs)
        found = places.from_report(report, self.root)
        self.assertEqual(len(found), 20)
        self.assertEqual([(path, line) for path, line, _ in found], [(name, i) for i in range(1, 21)])
        self.assertIn(r"\u2028", found[0].words)
        self.assertLess(len(found[0].words), 110)
        section = places.for_brief(self.root, [], found)
        self.assertIn(r"sp ace\nfile.py:1", section)
        self.assertIn(r"\u2028", section)
        self.assertNotIn(r"\\u2028", section)
        self.assertEqual(sum(line.startswith("####") for line in section.splitlines()), 1)

    def test_map_and_brief_bounds(self):
        name = "busy.py"
        self.write(name, "class Main:\n" + "".join(f"    def method_{i}(self): pass\n" for i in range(150))
                   + "def later(): pass\n")
        self.write("test_busy.py", "import busy\n")
        map_text = places.project_map(self.root)
        self.assertIn("Tests `test_busy.py`", map_text)
        self.assertIn("140 more declarations", map_text)
        section = places.for_brief(self.root, [name], [], brief="look at later and method_149")
        self.assertIn("152 lines", section)
        self.assertIn("`later 152`", section)
        self.assertIn("`Main.method_149 151`", section)
        self.assertLess(section.index("method_149"), section.index("method_0"))
        self.assertLess(len(section.splitlines()), 40)
        with patch.object(places, "BRIEF_CHARS", 350):
            capped = places.for_brief(self.root, [name], [], brief="look at later and method_149")
        self.assertIn("`Main.method_149 151`", capped)
        self.assertIn("declarations", capped)
        self.assertLessEqual(len(capped), 350)
        for i in range(225):
            self.write(f"plain-{i:03}.txt", "some text\n", track=False)
        self.git("add", "--", ".")
        names = places.named_in(" ".join(f"plain-{i:03}.txt" for i in range(225)), self.root)
        prior = [places.Place(name, i, "line") for i in range(1, 21)]
        section = places.for_brief(self.root, names, prior)
        self.assertLessEqual(len(section), places.BRIEF_CHARS)
        self.assertIn("Omitted to fit the brief", section)
        self.assertIn("busy.py:20", section)
        with patch.object(places, "MAP_BYTES", 1024):
            capped = places.project_map(self.root)
            self.assertIn("Map size limit reached.", capped)
            self.assertLessEqual(len(capped.encode()), 1024)
        with patch.object(places, "MAP_SECONDS", 0):
            self.assertIn("Reading stopped at the map limit.", places.project_map(self.root))

    def test_missing_and_linked_paths_never_read_external_text(self):
        self.write(".gitignore", "hidden.py\n")
        self.write("hidden.py", "def missing(): pass\n", track=False)
        external = self.home / "external"
        external.mkdir()
        (external / "source.py").write_text("def external_secret(): pass\n")
        (self.root / "link.py").symlink_to(external / "source.py")
        self.git("add", "--", "link.py")
        self.write("source/source.py", "def local(): pass\n").unlink()
        (self.root / "source").rmdir()
        (self.root / "source").symlink_to(external, target_is_directory=True)
        self.write("deleted.py", "def absent(): pass\n").unlink()
        self.git("update-index", "--add", "--cacheinfo", f"160000,{40 * '1'},nested")
        self.write("nested/hidden.py", "def secret(): pass\n", track=False)
        os.mkfifo(self.root / "fifo.py")
        self.assertIsNone(places.outline(self.root / "fifo.py"))
        index = places.project_map(self.root)
        self.assertIn("`link.py` (symlink)", index)
        self.assertIn("`nested` (submodule)", index)
        self.assertIn("`deleted.py` (outline unavailable)", index)
        self.assertNotIn("hidden.py", index)
        self.assertNotIn("secret", index)
        report = "link.py:1 source/source.py:1 deleted.py:1 nested/hidden.py:1 hidden.py:1"
        self.assertEqual(places.from_report(report, self.root), [])
        section = places.for_brief(self.root, ["source/source.py", "deleted.py"], [])
        self.assertIn("length unavailable", section)
        self.assertNotIn("secret", section)

    def test_no_git_and_invalid_arguments(self):
        for root in (self.home, self.root / "not there", "bad\x00path", None):
            self.assertEqual(places.project_map(root), "")
            self.assertEqual(places.named_in("one.py", root), [])
            self.assertEqual(places.from_report("one.py:1", root), [])
            self.assertEqual(places.for_brief(root, ["one.py"], []), "")
            self.assertEqual(places.tests_for(root, "one.py", []), [])
        self.assertEqual(places.named_in(None, self.root), [])
        self.assertEqual(places.for_brief(self.root, None, []), "")

    def test_nested_root_uses_paths_from_the_workers_folder(self):
        self.write("outside.py", "def outside(): pass\n")
        path = self.write("package/scripts/main.py", "def start(): pass\n")
        self.write("package/tests/test_main.py", "import main\n")
        nested = self.root / "package"
        self.assertEqual(places.named_in(f"{path}:1 scripts/main.py", nested), ["scripts/main.py"])
        self.assertEqual(places.from_report("scripts/main.py:1", nested)[0].path, "scripts/main.py")
        self.assertEqual(places.tests_for(nested, "scripts/main.py", None), ["tests/test_main.py"])
        index = places.project_map(nested)
        self.assertIn("`scripts/main.py`", index)
        self.assertNotIn("package/", index)
        self.assertNotIn("outside.py", index)

    def test_a_failed_or_superseded_refresh_keeps_the_last_good_map(self):
        folder = self.home / "run"
        folder.mkdir()
        (folder / "run.json").write_text(json.dumps({"cwd": str(self.root)}))
        run = Run(folder)
        self.addCleanup(run.db.close)
        map_file = folder / "map.md"
        map_file.write_text("the last good map\n")
        run.set("map_generation", 1)

        def newer_request(*args, **kwargs):
            run.set("map_generation", 2)
            return "old results\n"

        with patch.object(places, "project_map", side_effect=newer_request):
            project_map.build(run, 1)
        self.assertEqual("the last good map\n", map_file.read_text())
        with patch.object(places, "project_map", side_effect=OSError("Git could not read the index")):
            project_map.build(run, 2)
        self.assertEqual("the last good map\n", map_file.read_text())
        self.assertIn("Git could not read the index", (folder / "log.md").read_text())


if __name__ == "__main__":
    unittest.main()
