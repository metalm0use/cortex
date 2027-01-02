"""Who may answer an agent's question whether to trust a folder: the orch, or only the user.

Trusting a folder lets it run its own hooks and servers. The orch answers for the folder the run was started in, for
what `--trust` added, for what is inside those, and for worktrees of any of them. A repository inside counts only if
it was there when the run started: a later one may be somebody else's code. Whatever cannot be told is for the user.
"""

import hashlib
import json
import os
import time
from collections import deque
from pathlib import Path

SCAN_SECONDS = 10       # a repository the scan did not reach counts as new, so stopping early is safe
LISTED = 20             # names shown of what a folder brings


def too_wide(folder: Path) -> bool:
    """The home folder or above it: far too much to hand over, so only that exact folder counts."""
    return Path.home().resolve().is_relative_to(folder)


def mark(repo: Path) -> list[int] | None:
    """What tells this repository from another put at the same path later, or None when that cannot be read.

    Inode numbers alone are reused at once after a delete, so the time of a file Git writes only when it makes the
    repository goes with them.
    """
    git = repo / ".git"
    try:
        made = git / "description" if git.is_dir() else git
        return [repo.stat().st_ino, git.stat().st_ino, made.stat().st_mtime_ns if made.exists() else 0]
    except OSError:
        return None


def record(roots: list[str]) -> tuple[dict, bool]:
    """The repositories inside and around these folders now, and whether all were looked at. Shallow ones come first."""
    found, end = {}, time.monotonic() + SCAN_SECONDS
    queue = deque(root for root in roots if not too_wide(Path(root)))
    for root in queue:
        found.update({str(place_): mark(place_) for place_ in around(Path(root))})
    for root in roots:  # The folders themselves, the home folder too: looking at one costs no search.
        if os.path.lexists(Path(root, ".git")):
            found[root] = mark(Path(root))
    while queue:
        if time.monotonic() > end:
            return found, False
        folder = queue.popleft()
        try:
            with os.scandir(folder) as entries:
                for entry in entries:
                    if entry.name == ".git":
                        found[folder] = mark(Path(folder))
                    elif entry.is_dir(follow_symlinks=False):
                        queue.append(entry.path)
        except OSError:
            continue  # Not recorded, so a repository in there is asked about.
    return found, True


def holding(folder: Path) -> Path | None:
    """The nearest folder, this one or above, that is the top of a repository."""
    return next((place for place in (folder, *folder.parents) if os.path.lexists(place / ".git")), None)


def main_of(top: Path) -> tuple[Path | None, bool]:
    """For a linked worktree, its main repository and whether that one lists it. (None, True) for anything else.

    Anybody can write a `.git` file naming a repository, or link to a real one's, so its own record of the worktree
    must name this very folder.
    """
    link = top / ".git"
    if not link.is_file():
        return None, True
    try:
        inside = (top / link.read_text(encoding="utf-8").partition("gitdir:")[2].strip()).resolve()
        if inside.parent.name != "worktrees" or inside.parent.parent.name != ".git":
            return None, True  # A submodule or the like: a repository of its own.
        back = inside / (inside / "gitdir").read_text(encoding="utf-8").strip()
        listed = not link.is_symlink() and back.name == ".git" and back.parent.resolve() == top.resolve()
        return inside.parent.parent.parent, listed
    except (OSError, ValueError):
        return None, False


def roots_of(config: dict) -> list[Path]:
    """The folders the user handed over, leaving out one that has since become a link to somewhere else."""
    found = [Path(text) for text in (config["cwd"], *config.get("trust", []))]
    return [root for root in found if root.resolve() == root]


def around(root: Path) -> list[Path]:
    """What an agent started in this folder is asked about: the repository holding it, and that one's main one."""
    top = holding(root)
    if not top or too_wide(top):
        return []
    main, listed = main_of(top)
    return [top, *([main] if main and listed else [])]


def unchanged(known: dict, repo: Path) -> bool:
    """Whether this repository was there when the run started and is still the same one."""
    return bool(known.get(str(repo))) and known[str(repo)] == mark(repo)


def same(config: dict, root: Path) -> bool:
    """False if a repository the user handed over has since had another put in its place.

    A folder that was none then stays the one the user named, whatever is made in it.
    """
    known = config.get("repos")
    return known is None or str(root) not in known or not os.path.lexists(root / ".git") or unchanged(known, root)


def exact(config: dict, root: Path) -> set[Path]:
    """The folder itself and the repositories around it, if those are the ones that were there when the run started.

    An older run recorded nothing, and for it they stand as they are.
    """
    known = config.get("repos")
    found = {repo for repo in around(root) if repo != root and (known is None or unchanged(known, repo))}
    return found | {root} if same(config, root) else found


def place(config: dict, path: Path) -> str:
    """'' if the orch may answer for this resolved path, else why not."""
    roots = roots_of(config)
    if any(path in exact(config, root) for root in roots):
        return ""
    top = holding(path)
    if top:
        main, listed = main_of(top)
        if not listed:
            return "says it is a worktree of a repository that does not list it"
        if main:
            # Copies of a repository are only as known as it is.
            if "repos" in config and not unchanged(config["repos"], main.resolve()):
                return "is a worktree of a repository that appeared or changed after the run started"
            return place(config, main.resolve())
    why = "is outside this run's project"
    for root in roots:
        # A run from an older version recorded nothing, so nothing inside its folder can be told apart.
        if too_wide(root) or "repos" not in config or not path.is_relative_to(root):
            continue
        if not top or top == root or not top.is_relative_to(root):
            if same(config, root):
                return ""
        elif unchanged(config["repos"], top):
            return ""
        why = "is in a repository that appeared after the run started, or whose age cannot be told"
    return why


def why_not(config: dict, *folders: str) -> str:
    """'' if the orch may answer for all of these folders, else what is wrong with the first that it may not.

    Every part of the engine that decides this asks here. Paths are resolved now, not when the question was raised,
    since a link or folder can be swapped in between.
    """
    for folder in folders:
        try:
            if not folder or not os.path.isabs(folder) or not os.path.isdir(folder):
                return f"{folder or 'the folder'} could not be read"
            path = Path(folder).resolve()
            why = place(config, path)
        except (OSError, ValueError, RuntimeError, RecursionError):
            return f"{folder} could not be read"
        if why:
            return f"{folder} {why}"
    return ""


def shown(name: str) -> str:
    """A file name from a repository nobody has vetted, fit to sit in a message."""
    return "".join(char if char.isprintable() else "?" for char in name)[:200]


def entries(folder: Path, wanted, found: list, unread: list) -> None:
    try:
        with os.scandir(folder) as listing:
            names = sorted(entry.name for entry in listing if wanted(entry.name))
    except FileNotFoundError:
        return
    except OSError:
        unread.append(str(folder))
        return
    found += [str(folder / name) for name in names]


def carried(*folders: str) -> tuple[list[str], list[str]]:
    """The files that starting in these folders would run or let change permissions, and what could not be listed."""
    looked, found, unread = [], [], []
    for text in filter(None, folders):
        folder = Path(text).resolve()
        top = holding(folder) or folder
        main = main_of(top)[0]
        for place_ in (folder, *folder.parents[:len(folder.relative_to(top).parts)], *([main] if main else [])):
            if place_ not in looked:
                looked.append(place_)
    for folder in looked:
        entries(folder / ".claude", lambda name: name.startswith("settings") and name.endswith(".json"), found, unread)
        for name in (".mcp.json", ".codex"):
            path = folder / name
            try:
                path.lstat()
            except FileNotFoundError:
                continue
            except OSError:
                unread.append(str(path))
                continue
            found.append(str(path))
            if name == ".codex":
                entries(path, lambda _name: True, found, unread)
    return found, unread


def stamp(path: str) -> list:
    """What a file or folder is now, without reading it. The time of its last change cannot be set back."""
    try:
        return [[info.st_dev, info.st_ino, info.st_mode, info.st_size, info.st_mtime_ns, info.st_ctime_ns]
                for info in (os.lstat(path), os.stat(path))]
    except OSError:
        return []


def look(*folders: str) -> tuple[str, bool]:
    """A digest of which folders a question is about and what they bring, and whether all of it was looked at.

    Not all, if something could not be listed or stamped, or a linked folder below what is carried was not entered:
    what changes there would leave the digest as it was.
    """
    try:
        found, unread = carried(*folders)
        missed = []
        inside = [os.path.join(top, name) for path in found if os.path.isdir(path)
                  for top, below, files in os.walk(path, onerror=missed.append) for name in (*below, *files)]
        whole = not (unread or missed) and not any(
            os.path.islink(path) and os.path.isdir(path) for path in set(inside) - set(found))
        seen = []
        for text in filter(None, folders):
            folder = Path(text).resolve()
            info, top = folder.stat(), holding(folder)
            made = top and mark(top)
            whole = whole and not (top and made is None)
            seen.append([str(folder), info.st_dev, info.st_ino, str(top), made])
        stamps = [[path, stamp(path)] for path in sorted({*found, *inside})]
        whole = whole and all(what for _path, what in stamps)
        seen += stamps + unread
    except (OSError, ValueError, RuntimeError, RecursionError):
        return "", False  # Never equal to what was shown: see the caller.
    return hashlib.sha256(json.dumps(seen).encode()).hexdigest(), whole


def state(*folders: str) -> str:
    """The digest alone, to see that a yes is still about what was shown."""
    return look(*folders)[0]


def brings(*folders: str) -> str:
    """Names, never contents, of what starting in these folders would run or let change permissions."""
    found, unread = carried(*folders)
    linked = [path + (" (a link)" if os.path.islink(path) else "") for path in found]
    said = []
    if linked:
        more = f" and {len(linked) - LISTED} more" if len(linked) > LISTED else ""
        said.append(f"It brings: {', '.join(map(shown, linked[:LISTED]))}{more}.")
    if unread:
        said.append(f"Unreadable, so it may bring more: {', '.join(map(shown, unread[:LISTED]))}.")
    return " ".join(said) or "It brings no .claude/settings*.json, .mcp.json or .codex/."
