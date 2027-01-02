"""The hot-spot script counts code changes and pairs, and leaves noise out."""

import subprocess
import sys
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "skills/engineering/improve-codebase-architecture/scripts/hotspots.py"


def git(repo, *args):
    subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t", *args], check=True, capture_output=True)


def look(*args):
    return subprocess.run([sys.executable, str(SCRIPT), *map(str, args)], text=True, capture_output=True)


def test_counts_changes_and_pairs(tmp_path):
    git(tmp_path, "init", "-q")
    for turn in range(3):
        for name in ("a.py", "b c.py", "notes.md"):
            (tmp_path / name).write_text(f"{turn}\n")
        if turn == 0:
            (tmp_path / "gone.py").write_text("x")
        else:
            (tmp_path / "gone.py").unlink(missing_ok=True)
        git(tmp_path, "add", "-A")
        git(tmp_path, "commit", "-qm", "x")
    said = look(tmp_path).stdout
    assert "3 commits" in said
    assert "      3      1  a.py" in said
    assert "3  100%  a.py  +  b c.py" in said
    assert "notes.md" not in said and "gone.py" not in said
    assert "notes.md" in look(tmp_path, "--all").stdout


def test_says_so_outside_a_repository(tmp_path):
    done = look(tmp_path)
    assert done.returncode and "not a git repository" in done.stderr
