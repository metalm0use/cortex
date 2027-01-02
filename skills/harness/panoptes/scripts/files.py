"""Where things go: which files each task made, one index of them, and bringing worktrees home."""

from __future__ import annotations

import contextlib
import os
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import project_map
from store import Run, home, write_atomic

# Only what Python writes by itself. Anything else somebody put in such a folder is work like any other.
CACHES = ":(glob)**/__pycache__/**/*.py[co]"
PROJECT = (".", ":(exclude,glob)**/__pycache__/**/*.py[co]")  # What a worktree's work consists of.
KEEP_DAYS = 14          # a merged worktree stays this long after its run has finished
RECHECK = 86400         # one that has to stay is looked at again this much later
TIDY_SECONDS = 30       # no new removal starts after this, so live runs are not kept waiting
READ_SECONDS = 60       # for reading the state of a folder: a Git filter that hangs must not hang its reader
_until: float | None = None  # While set, when every Git command has to have ended.
NAMED = 20              # leftover files named; a dependency folder holds thousands


def git(folder: str, *args: str, env: dict | None = None, exact: bool = False,
        feed: bytes | None = None) -> tuple[bool, str]:
    """`exact` keeps every byte of a name, to reach that file. Pass such a name through `shown` before saying it."""
    command = ["git", "-C", folder, *args]
    if _until is None:
        result = subprocess.run(command, capture_output=True, env=env, input=feed)
    else:
        result = bounded(command, env, feed)
    out = result.stdout if result.returncode == 0 else result.stderr or result.stdout
    # A path can hold a carriage return or end in a newline: translate nothing, and drop only Git's own line end.
    return result.returncode == 0, out.decode("utf-8", "surrogateescape" if exact else "backslashreplace").removesuffix("\n")


def bounded(command: list[str], env: dict | None, feed: bytes | None) -> subprocess.CompletedProcess:
    """Run Git by `_until`, or end it with its filters and hooks: they would hold its output open."""
    child = subprocess.Popen(command, stdin=subprocess.PIPE if feed is not None else subprocess.DEVNULL,
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env, start_new_session=True)
    try:
        out, err = child.communicate(feed, timeout=max(0.0, _until - time.monotonic()))
    except BaseException as exc:
        with contextlib.suppress(OSError):
            os.killpg(child.pid, signal.SIGKILL)
        child.kill()
        child.wait()
        for pipe in (child.stdin, child.stdout, child.stderr):
            if pipe:
                pipe.close()
        if not isinstance(exc, subprocess.TimeoutExpired):
            raise
        return subprocess.CompletedProcess(command, 124, b"", b"Git did not finish in time")
    return subprocess.CompletedProcess(command, child.returncode, out, err)


def shown(path: str | Path) -> str:
    """A name that can be stored and printed."""
    return os.fsencode(path).decode("utf-8", "backslashreplace").replace("\r", "\\r")


def identity(path: str) -> str:
    """Like `shown`, but one line, and no two names give the same text: a backslash in the name itself is doubled."""
    text = os.fsencode(path).replace(b"\\", b"\\\\").decode("utf-8", "backslashreplace")
    return text.replace("\r", "\\r").replace("\n", "\\n")


def cache(path: str | Path) -> bool:
    """The same rule as CACHES, for a name already in hand."""
    parts = Path(path).parts
    return "__pycache__" in parts[:-1] and Path(path).suffix in (".pyc", ".pyo")


def need(folder: str, *args: str, env: dict | None = None, exact: bool = False, feed: bytes | None = None) -> str:
    done, said = git(folder, *args, env=env, exact=exact, feed=feed)
    if not done:
        raise RuntimeError(f"git {args[0]} failed in {folder}:\n{said}")
    return said


def where(run: Run, num: int, cwd: str, worktree: bool, out: str | None) -> str:
    """The part of every brief that keeps admin files out of the project and real work findable."""
    folder = run.task_dir(num)
    place = "your own git worktree, which you start in. Commit there" if worktree else cwd
    return (f"\n\n## Where things go\n\n"
            f"- Project files: {place}. Change only what the task needs.\n"
            f"- The deliverable, if it is not a project file: {out or folder / 'out'}\n"
            f"- Report, handoff, notes and scratch files: {folder}. Never in the project.\n"
            f"- Name every deliverable when you report: `--made PATH`, once per file.\n")


def pick_base(repo: str, ref: str) -> dict:
    """Record the starting ref and the local branch where accepted work can land."""
    branch = ref.removeprefix("refs/heads/")
    if git(repo, "show-ref", "--verify", "--quiet", f"refs/heads/{branch}")[0]:
        return {"branch": branch}
    found, commit = git(repo, "rev-parse", "--verify", "--quiet", "--end-of-options", f"{ref}^{{commit}}")
    if not found:
        raise RuntimeError(f"No Git branch or commit {shown(ref)} in {repo}.")
    branch = need(repo, "branch", "--show-current")
    if not branch or not git(repo, "merge-base", "--is-ancestor", commit, "HEAD")[0]:
        raise RuntimeError(f"{shown(ref)} is outside the current branch's history in {repo}. Give the local branch "
                           "to land on, or run add in a checkout of that branch.")
    return {"commit": commit, "branch": branch}


def remember_base(run: Run, num: int, repo: str, tree: str | None = None) -> None:
    done, commit = git(tree or repo, "rev-parse", "HEAD")  # What the worktree got, even if the checkout has moved on.
    if done:
        start = run.get(f"start_base.{num}")
        run.set(f"base.{num}", {"repo": repo, "commit": commit, **({"branch": start["branch"]} if start else {})})


def record(run: Run, task: dict, made: list[str], seen: dict | None) -> list[str]:
    """Save which files a task made. Committed and uncommitted worktree changes both count."""
    # A later report may leave out what an earlier one named or listed, say behind a new ignore rule. Deleting that with
    # the worktree would still lose it.
    earlier = run.get(f"files.{task['num']}", [])
    run.set(f"made.{task['num']}", sorted({*run.get(f"made.{task['num']}", []), *earlier, *made}))
    found = {str(Path(path)) for path in made}
    found |= {str(path) for path in (run.task_dir(task["num"]) / "out").rglob("*") if path.is_file()}
    base = run.get(f"base.{task['num']}")
    if task["worktree"] and base and Path(task["cwd"]).is_dir():
        for args in (("diff", "--name-only", "-z", "--ignore-submodules=none", base["commit"]),
                     ("ls-files", "--others", "--exclude-standard", "-z")):
            done, names = git(task["cwd"], *args, exact=True)
            if done:
                found |= {str(Path(task["cwd"]) / name) for name in names.split("\0")
                          if name and not cache(name)}
    run.set(f"files.{task['num']}", sorted(found))
    if task["worktree"] and base:
        # What the report is about. Only this may be accepted and merged.
        run.set(f"reviewed.{task['num']}", seen)
    return sorted(found)


def pin(run: Run, task: dict) -> dict | None:
    """The snapshot a report is about. It can be slow, so take it before locking the database."""
    if not task["worktree"] or not run.get(f"base.{task['num']}"):
        return None
    try:
        return snapshot(run, task)
    except RuntimeError as exc:
        run.log("error", f"T{task['num']}: {exc}")  # Accepting tries again and says why.
        return None


def uncommitted_report(task: dict) -> str:
    """What to tell the lead about work outside the branch, checked in the reporting pane."""
    if not task["worktree"]:
        return ""
    tree, num = task["cwd"], task["num"]
    status = ("status", "--short", "--untracked-files=all", "--ignore-submodules=none")
    ok, changed = git(tree, "--no-optional-locks", *status, "--", *PROJECT)
    if not ok or not changed:
        return ""
    command = shlex.join(("git", "-C", tree, *status))
    return (f"\nT{num} has uncommitted changes in {tree}. `orch accept T{num}` then `orch merge T{num}` commits and lands them."
            f"\nSee changed and untracked files with `{command}`. If you commit first, review the new HEAD when accept "
            "flags it and accept again.")


def snapshot_env(run: Run, tree: str, index: Path) -> dict:
    """Git writes here and only reads the repository, which a sandboxed pane may not write to."""
    objects = run.dir / "snapshots" / "objects"
    objects.mkdir(parents=True, exist_ok=True)
    return {**os.environ, "GIT_INDEX_FILE": str(index), "GIT_OBJECT_DIRECTORY": str(objects),
            "GIT_ALTERNATE_OBJECT_DIRECTORIES": str((Path(tree) / need(tree, "rev-parse", "--git-path", "objects")).resolve())}


def hidden(tree: str, env: dict, content: str) -> list[str]:
    """Edits Git was told not to look for. Neither `add -A` nor removing a worktree notices them. Spoils the index."""
    entries = [entry.split(" ", 1) for entry in need(tree, "ls-files", "-v", "-z", env=env, exact=True).split("\0") if entry]
    flagged = {"assume-unchanged": [path for tag, path in entries if tag.islower()],
               # A sparse checkout leaves these files out, which loses nothing.
               "skip-worktree": [path for tag, path in entries if tag in "Ss" and os.path.lexists(os.path.join(tree, path))]}
    if not any(flagged.values()):
        return []
    # A flagged file may keep the size and time Git remembers. Entries written anew remember neither, so it has to read them.
    wanted = {path for paths in flagged.values() for path in paths}
    staged = need(tree, "ls-files", "-s", "-z", env=env, exact=True).split("\0")
    need(tree, "update-index", "-z", "--index-info", env=env,
         feed=b"".join(os.fsencode(entry) + b"\0" for entry in staged if entry and entry.split("\t", 1)[1] in wanted))
    for flag, paths in flagged.items():
        need(tree, "update-index", f"--no-{flag}", "-z", "--stdin", env=env,
             feed=b"".join(os.fsencode(path) + b"\0" for path in paths))
    need(tree, "add", "-A", "--sparse", "--", *PROJECT, env=env)
    found = need(tree, "diff-tree", "-r", "-z", "--no-renames", "--name-only", content,
                 need(tree, "write-tree", env=env), env=env, exact=True)
    return [f"  {shown(path)}  (git update-index --no-{flag} -- <path>)"
            for path in found.split("\0") if path for flag, paths in flagged.items() if path in paths]


def new_side(tree: str, env: dict, command: str, *args: str) -> dict[str, list[str]]:
    """Path to [mode, object] on the newer side of a raw Git comparison."""
    raw = need(tree, command, "-r", "-z", "--no-renames", "--ignore-submodules=none", *args, env=env, exact=True).split("\0")
    return {path: [meta.split()[1], meta.split()[3]] for meta, path in zip(raw[::2], raw[1::2])}


def snapshot(run: Run, task: dict) -> dict:
    """The commit, branch and exact content of a worktree now, committed or not. Its index is left alone."""
    num, tree = task["num"], task["cwd"]
    base = run.get(f"base.{num}")
    if not base or not Path(tree, ".git").is_file():
        raise RuntimeError(f"T{num}'s worktree is missing from {tree}, so nothing can be landed from it. "
                           f"Look for its work on branch orch/{run.name}/T{num} before you cancel it.")
    if git(tree, "rev-parse", "--verify", "--quiet", "MERGE_HEAD")[0]:
        raise RuntimeError(f"{tree} has a merge under way. It has to be finished first.")
    unmerged = sorted({entry.split("\t", 1)[1] for entry in need(tree, "ls-files", "-u", "-z").split("\0") if entry})
    if unmerged:
        raise RuntimeError(f"T{num} has unmerged files in {tree}: {', '.join(unmerged)}. Finish or abort the rebase, "
                           "cherry-pick or merge there first.")
    (run.dir / "snapshots").mkdir(exist_ok=True)
    try:
        with tempfile.TemporaryDirectory(dir=run.dir / "snapshots") as scratch:
            index = Path(scratch) / "index"
            # copy2 keeps the file's time, which is how Git notices an edit made in the same second.
            shutil.copy2(Path(tree) / need(tree, "rev-parse", "--git-path", "index"), index)
            env = snapshot_env(run, tree, index)
            # Intent-to-add entries hold nothing yet, so they are not staged content.
            staged = new_side(tree, env, "diff-index", "--cached", "--ita-invisible-in-index", "HEAD")
            need(tree, "add", "-A", "--", *PROJECT, env=env)
            content = need(tree, "write-tree", env=env)
            raw = need(tree, "diff-tree", "-r", "-z", "--no-renames", "--ignore-submodules=none", base["commit"], content,
                       env=env, exact=True).split("\0")
            landing = new_side(tree, env, "diff-tree", "HEAD", content)
            unseen = hidden(tree, env, content)
            # No `add -A` here takes a cache file, tracked or not. Flags are cleared by now, so none hides a change.
            need(tree, "update-index", "-q", "--refresh", env=env)
            cached = need(tree, "diff-files", "--name-only", "-z", "--ignore-submodules=dirty", "--", CACHES,
                          env=env, exact=True).split("\0")
            # `add -A` skips a submodule set to `ignore = all`, even when its checkout has moved.
            left = need(tree, "diff-files", "-z", "--ignore-submodules=dirty", env=env, exact=True).split("\0")
            moved = [f"  {shown(path)}" for meta, path in zip(left[::2], left[1::2]) if meta.split()[0] == ":160000"
                     and meta.split()[1] == "160000"]
    except OSError as exc:
        raise RuntimeError(f"T{num}'s worktree could not be read: {exc}") from exc
    changed = [f"  {shown(path)}" for path in cached if path]
    if changed:
        raise RuntimeError("\n".join([
            f"T{num} has changes to tracked files under __pycache__ in {tree}, which are not staged for you, so merging "
            "would lose them:", *changed,
            "For each path, `git add -f --renormalize -- <path>` (`git rm -- <path>` if it is gone) makes the change part of the "
            "work and `git checkout -- <path>` drops it "
            "(first `git update-index --no-assume-unchanged -- <path>` or `--no-skip-worktree` if it is marked so). "
            f"Then `orch accept T{num}` again."]))
    if unseen:
        raise RuntimeError("\n".join([
            f"T{num} has edits in {tree} that Git was told to ignore, so merging would delete them:", *unseen,
            "Run the command shown for each path, then `git add --renormalize -- <path>` (`git rm -- <path>` if it is gone) "
            "to make the edit part of the work, or `git checkout -- <path>` to drop it. A plain `git add` can miss it. "
            f"Then `orch accept T{num}` again."]))
    if moved:
        raise RuntimeError("\n".join([
            f"T{num} has submodules in {tree} at another commit than would be merged:", *moved,
            "For each path, `git add -f -- <path>` makes its commit part of the work and `git submodule update -- <path>` "
            "puts it back (first `git update-index --no-assume-unchanged -- <path>` or `--no-skip-worktree` if it is "
            f"marked so). Then `orch accept T{num}` again."]))
    # `add -A` replaces what is staged with what the files hold. A removal holds no content to lose.
    staged = {path: entry for path, entry in staged.items() if entry[0] != "000000" and entry != landing.get(path)}
    only = [f"  {shown(path)}" for path in staged if path not in landing]
    if only:
        raise RuntimeError("\n".join([
            f"T{num} has changes in {tree} that are only staged, so merging would discard them:", *only,
            "For each path, `git restore -- <path>` puts the staged version into the file and `git restore --staged "
            f"-- <path>` drops it. Then `orch accept T{num}` again."]))
    modules = git(tree, "config", "-z", "-f", ".gitmodules", "--get-regexp", r"\.path$", exact=True)[1].split("\0")
    known = {entry.split("\n", 1)[1] for entry in modules if "\n" in entry}
    nested = [path for meta, path in zip(raw[::2], raw[1::2]) if meta.split()[1] == "160000" and path not in known]
    if nested:
        raise RuntimeError(f"T{num} has a Git repository inside its worktree: {', '.join(map(shown, nested))}. Only a pointer to it "
                           "would be merged, not its files. Remove its .git folder or move it out.")
    return {"head": need(tree, "rev-parse", "HEAD"), "branch": need(tree, "rev-parse", "--abbrev-ref", "HEAD"),
            "tree": content, "staged": [[identity(path), *entry] for path, entry in staged.items()]}


def state(run: Run, folder: str) -> str | None:
    """The Git tree of everything in this folder's repository now, uncommitted and untracked too.

    Edits Git was told not to look for are read too. None without Git, or when it cannot be read in time.
    """
    global _until
    _until = time.monotonic() + READ_SECONDS
    try:
        return read_state(run, folder)
    finally:
        _until = None


def read_state(run: Run, folder: str) -> str | None:
    done, top = git(folder, "rev-parse", "--show-toplevel", exact=True)
    if not done:
        return None
    try:
        (run.dir / "snapshots").mkdir(exist_ok=True)
        with tempfile.TemporaryDirectory(dir=run.dir / "snapshots") as scratch:
            index = Path(scratch) / "index"
            own = Path(top) / need(top, "rev-parse", "--git-path", "index")
            if own.is_file():
                shutil.copy2(own, index)  # As in `snapshot`: its time is how Git notices a quick edit.
            env = snapshot_env(run, top, index)
            need(top, "add", "-A", "--", *PROJECT, env=env)
            content = need(top, "write-tree", env=env)
            # A flagged file is not read by `add`, until `hidden` has written its entry anew.
            return need(top, "write-tree", env=env) if hidden(top, env, content) else content
    except (OSError, RuntimeError):
        return None


def left_out(run: Run, task: dict, content: str) -> list[str]:
    """Files any report names or lists inside the worktree, alone or in a named folder, that are not part of what would be merged."""
    tree, root = task["cwd"], Path(task["cwd"]).resolve()
    env = snapshot_env(run, tree, run.dir / "snapshots" / "unused")
    names = need(tree, "ls-tree", "-r", "-z", "--name-only", content, env=env, exact=True).split("\0")
    landing = {root / name for name in names if name}
    named = set()
    for name in {*run.get(f"files.{task['num']}", []), *run.get(f"made.{task['num']}", [])}:
        path = Path(name).parent.resolve() / Path(name).name
        if root not in path.parents or not os.path.exists(path):
            continue
        if path.is_symlink() or not path.is_dir():
            named.add(path)
            continue
        for top, folders, inside in os.walk(path):
            links = [folder for folder in folders if os.path.islink(os.path.join(top, folder))]  # Not walked into.
            # Caches go with the worktree anyway.
            named.update(Path(top) / entry for entry in (*inside, *links) if not cache(Path(top) / entry))
    return [shown(path.relative_to(root)) for path in sorted(named)
            if path not in landing and landing.isdisjoint(path.parents)]


def approve(run: Run, task: dict, adopt: bool = True) -> tuple[str, dict] | None:
    """Check a worktree still holds what was reviewed, and say what that is. None if it never had one."""
    num, tree = task["num"], task["cwd"]
    base = run.get(f"base.{num}")
    folder = run.dir / "worktrees" / f"T{num}"
    if not base:
        if not folder.exists():
            return None
        raise RuntimeError(f"T{num} has a worktree folder at {folder}, but the commit it started from was never recorded, "
                           "so it cannot be merged. Its work, perhaps uncommitted, is in that folder: take what you want "
                           "out before you cancel it.")
    now, seen = snapshot(run, task), run.get(f"reviewed.{num}")
    lost = left_out(run, task, now["tree"])
    if lost:
        raise RuntimeError("\n".join([
            f"T{num} named or listed files that would not be merged (Git ignores or leaves them out), so merging would delete them:",
            *(f"  {path}" for path in lost),
            f"Move each to {run.task_dir(num) / 'out'}, commit it in {tree} (`git add -f`), or delete it if nobody needs it, then `orch accept T{num}` again."]))

    def changes(since: str) -> list[str]:
        env = snapshot_env(run, tree, run.dir / "snapshots" / "unused")
        names = need(tree, "diff-tree", "-r", "-z", "--no-renames", "--ignore-submodules=none", "--name-status",
                     since, now["tree"], env=env, exact=True).split("\0")
        return [f"  {status} {identity(path)}" for status, path in zip(names[::2], names[1::2])]

    # A draft is staged content a later edit replaced. One that appears or goes since the review is a change,
    # so an entry that was reviewed cannot go and come back unseen.
    if seen and now == {"staged": [], **seen}:
        older = [f"  {entry[0]} (an older staged version is left out)" for entry in now["staged"]]
        return "\n".join([f"Approved, from commit {now['head'][:12]}:", *changes(base["commit"]), *older]), seen
    if seen:
        differs = changes(seen["tree"])
        if seen["head"] != now["head"]:
            differs.append(f"  HEAD moved from {seen['head'][:12]} to {now['head'][:12]}")
        if seen["branch"] != now["branch"]:
            differs.append(f"  checked out {now['branch']} instead of {seen['branch']}")
        old = seen.get("staged", [])
        differs += [f"  {entry[0]} no longer has the staged version it had at review"
                    for entry in old if entry not in now["staged"]]
        differs += [f"  {entry[0]} has a staged version that the file does not hold (`git restore -- <path>` takes it, "
                    "`git restore --staged -- <path>` drops it)" for entry in now["staged"] if entry not in old]
        said = f"T{num} is not what was reviewed. Changed since then:"
    else:
        differs = changes(base["commit"])
        differs += [f"  {entry[0]} has a staged version that the file does not hold" for entry in now["staged"]]
        said = f"No report fixed what T{num} holds. Its changes now:"
    if adopt:
        with run.tx():
            if run.get(f"reviewed.{num}") != seen or run.task(num)["status"] != task["status"]:
                raise RuntimeError(f"T{num}'s review changed during approval. Run `orch accept T{num}` again.")
            run.set(f"reviewed.{num}", now)  # The next accept is about this, once somebody has looked.
    raise RuntimeError("\n".join([said, *differs, f"Check them in {tree}, then run `orch accept T{num}` again, "
                                  "or send it back with `orch revise`."]))


def still_reviewed(run: Run, task: dict, seen: dict) -> None:
    num = task["num"]
    if run.get(f"reviewed.{num}") != seen or run.task(num)["status"] != task["status"]:
        raise RuntimeError(f"T{num}'s review changed during the merge. Nothing was merged. Run `orch accept T{num}` again.")


def commit_reviewed(run: Run, task: dict, seen: dict) -> str:
    """One commit holding exactly the approved content, made here if a sandboxed worker could not."""
    num, tree = task["num"], task["cwd"]
    need(tree, "add", "-A", "--", *PROJECT)
    if need(tree, "write-tree") != seen["tree"]:
        raise RuntimeError(f"T{num} changed while it was being staged. Nothing was merged.")
    # Staging consumed any draft. Saved now, so a retry after a refused commit is not drift and a new draft is.
    with run.tx():
        still_reviewed(run, task, seen)
        seen = {**seen, "staged": []}
        run.set(f"reviewed.{num}", seen)
    if need(tree, "rev-parse", "HEAD^{tree}") != seen["tree"]:
        done, said = git(tree, "commit", "-m", f"{task['title']} (T{num})")
        if not done:
            raise RuntimeError(f"T{num} has uncommitted changes in {tree} that could not be committed:\n{said}")
    sha = need(tree, "rev-parse", "HEAD")
    if need(tree, "rev-parse", "HEAD^{tree}") != seen["tree"] or (
            sha != seen["head"] and need(tree, "rev-parse", "HEAD^") != seen["head"]):
        raise RuntimeError(f"The commit in {tree} does not hold what was approved (a commit hook can do that). "
                           "Nothing was merged.")
    with run.tx():
        still_reviewed(run, task, seen)  # A newer report's snapshot is not ours to overwrite.
        run.set(f"reviewed.{num}", {**seen, "head": sha})  # Our own commit is not drift if the merge is tried again.
    left = need(tree, "status", "--porcelain", "--", *PROJECT)
    if left:
        raise RuntimeError(f"Some of T{num}'s changes in {tree} would not be merged:\n{left}")
    # A hook can also write where `status` does not look, so check the folder as approval did.
    again = snapshot(run, task)
    if again["tree"] != seen["tree"] or again["staged"]:
        raise RuntimeError(f"T{num}'s worktree {tree} changed while it was being committed. Nothing was merged.")
    return sha


def merge(run: Run, task: dict) -> str:
    """Bring an accepted worktree into the normal checkout, and keep it. Raises RuntimeError with what to do."""
    num, tree = task["num"], task["cwd"]
    base = run.get(f"base.{num}")
    if not task["worktree"] or not base:
        raise RuntimeError(f"T{num} has no worktree to merge.")
    repo, branch = base["repo"], f"orch/{run.name}/T{num}"
    if git(repo, "rev-parse", "--verify", "--quiet", "MERGE_HEAD")[0]:
        raise RuntimeError(f"{repo} already has a merge under way that is not ours. Finish it first.")
    current = need(repo, "branch", "--show-current")
    target = base.get("branch")
    if target and current != target:
        raise RuntimeError(f"Nothing was merged. T{num} must land on {shown(target)}. Check out that branch in {repo}, "
                           f"then run `orch merge T{num}`.")
    if not current:
        raise RuntimeError(f"{repo} has no branch checked out, so nothing was merged: finish the rebase or switch to a branch first.")
    reviewed = run.get(f"reviewed.{num}")
    try:
        # Not adopted: this message can go unread, so the next accept has to list the changes again.
        seen = approve(run, task, adopt=False)[1]
    except RuntimeError as exc:
        if not Path(tree, ".git").is_file():
            raise
        with run.tx():  # Looking was slow: a task revised or restarted meanwhile may have a worker in it.
            now = run.task(num)
            if (now["status"], now["worktree"], run.get(f"reviewed.{num}")) != ("accepted", 1, reviewed):
                raise RuntimeError(f"Nothing was merged. T{num} changed while it was checked, so it was left as it "
                                   f"is now.\n{exc}") from exc
            run.set_task(num, status="review",
                         summary=f"Not merged: the worktree changed or cannot be read. `orch accept T{num}` says how.")
        raise RuntimeError(f"Nothing was merged, and T{num} is back in review.\n{exc}") from exc
    sha = commit_reviewed(run, task, seen)
    top = need(repo, "rev-parse", "--show-toplevel", exact=True)
    changed = need(tree, "diff", "--name-only", "-z", "--ignore-submodules=none", base["commit"], sha, exact=True).split("\0")
    before = need(repo, "rev-parse", "HEAD")
    if target and not git(repo, "merge-base", "--is-ancestor", base["commit"], before)[0]:
        raise RuntimeError(f"Nothing was merged. {shown(target)} no longer contains T{num}'s base {base['commit'][:12]}.")
    status = ("status", "--porcelain", "--no-renames", "--untracked-files=all", "-z")
    clean = set(need(repo, *status).split("\0"))
    # Git merges off to the side and only fast-forwards the checkout, so it refuses before writing over anything.
    commit, done = sha, True
    if git(repo, "merge-base", before, sha)[1] not in (before, sha):  # Both sides moved.
        done, said = git(repo, "merge-tree", "--write-tree", before, sha)
        if done:
            commit = need(repo, "commit-tree", said.splitlines()[0], "-p", before, "-p", sha,
                          "-m", f"Merge branch '{branch}'")
    if git(repo, "merge-base", "--is-ancestor", sha, before)[0]:
        commit = before  # Already there: nothing lands.
    if done:
        raw = need(repo, "diff-tree", "-r", "-z", "--no-renames", "--ignore-submodules=none", before, commit,
                   exact=True).split("\0")
        new = {path: meta.split()[1] for meta, path in zip(raw[::2], raw[1::2])}
        for meta, path in zip(raw[::2], raw[1::2]):  # Git deletes a submodule's files to put a file or link there.
            folder = Path(top, path)
            replaced = any(new.get(str(part), "000000") not in ("000000", "160000") for part in (Path(path), *Path(path).parents))
            if meta.startswith(":160000") and replaced and folder.is_dir() and any(folder.iterdir()):
                raise RuntimeError(f"Nothing was merged: the work replaces the submodule {shown(path)} in {repo} with a file or link, "
                                   f"which would delete what is in {shown(folder)}. Move out what you want to keep, empty it, and merge again.")
        with run.tx():
            still_reviewed(run, task, {**seen, "head": sha, "staged": []})
        options = (f"--config-env=branch.{current}.mergeOptions=CORTEX_ORCH_NONE",)
        if (need(repo, "branch", "--show-current"), need(repo, "rev-parse", "HEAD")) != (current, before):
            raise RuntimeError(f"Nothing was merged: {repo} changed while the merge was being prepared. Run the merge again.")
        done, said = git(repo, *options, "merge", "--ff-only", "--no-autostash", "--no-overwrite-ignore", commit,
                         env={**os.environ, "CORTEX_ORCH_NONE": ""})
    if not done:
        if need(repo, "rev-parse", "HEAD") != before:  # Only someone else moves it: a failed fast-forward does not.
            raise RuntimeError(f"The merge did not go through: {repo} changed while it ran. Check `git status` there, "
                               f"then run the merge again.\n{said}")
        if git(repo, "rev-parse", "--verify", "--quiet", "MERGE_HEAD")[0]:
            raise RuntimeError(f"The merge failed, and {repo} could not be put back. Look at it before anything else:\n{said}")
        checked, found = git(repo, *status)
        if not checked:
            raise RuntimeError(f"The merge did not go through, and {repo} could not be checked for leftovers:\n{said}")
        differ = sorted({entry[3:] for entry in clean ^ set(found.split("\0"))})
        if differ:
            listed = "\n".join(f"  {path}" for path in differ)
            raise RuntimeError(f"The merge did not go through, and {repo} is not as it was. These paths differ from before "
                               f"the merge and were left for you to sort out:\n{listed}\n{said}")
        raise RuntimeError(f"The merge did not go through, and {repo} was left as it was:\n{said}")
    if not git(repo, "merge-base", "--is-ancestor", sha, "HEAD")[0]:
        raise RuntimeError(f"Git reported a merge, but {repo} does not contain {sha[:12]}. Nothing was removed.")
    # The repository itself is remembered: the checkout the work landed in may be removed later.
    store = os.path.realpath(os.path.join(repo, need(repo, "rev-parse", "--git-common-dir", exact=True)))
    # Only what was committed came across.
    came = [str(Path(top) / name) for name in changed if name]
    os.sync()  # A durable record must not outlive Git's own objects and refs in a power loss.
    with run.tx(durable=True):  # All or nothing: an outage before this leaves the task accepted, and merging again records it.
        # Git ran unlocked. A task revised or restarted meanwhile has its worktree and may have a worker in it.
        now = run.task(num)
        current = (now["status"], now["worktree"], run.get(f"reviewed.{num}")) == (
            task["status"], 1, {**seen, "head": sha, "staged": []})
        if any(changed):  # A worktree made earlier that waits for this has to contain it.
            common = os.path.realpath(os.path.join(repo, need(repo, "rev-parse", "--git-common-dir")))  # As `lacks` reads it.
            run.set(f"landed.{num}", {"store": common, "commit": sha})
        if current:
            record_merged(run, task, {**seen, "head": sha, "staged": []}, repo, store, came)
    project_map.refresh(run)
    if not current:
        raise RuntimeError(f"Commit {sha[:12]} of T{num} was merged into {shown(top)}, but T{num} changed while Git ran, "
                           f"so it was left as it is now, with its worktree {shown(tree)}. Whatever it holds beyond that "
                           f"commit needs another merge once it is accepted: `orch merge T{num}`.")
    return (f"T{num} is merged into {shown(top)}. Its worktree is kept at {shown(tree)} until {keep_days(run):g} days "
            "after the run has finished.")


def record_merged(run: Run, task: dict, seen: dict, repo: str, store: str, came: list[str]) -> None:
    """Point the task at where its work landed, and note the worktree it leaves behind. Inside the caller's transaction."""
    num, tree, sha = task["num"], task["cwd"], seen["head"]
    run.set(f"files.{num}", sorted({*came, *(path for path in run.get(f"files.{num}", [])
                                              if not path.startswith(f"{tree}/"))}))
    # What `tidy` may remove later, and what has to be unchanged for that.
    run.set(f"kept.{num}", {"path": tree, "branch": f"orch/{run.name}/T{num}", "repo": store, "checkout": repo,
                            "commit": sha, "seen": seen, "at": time.time()})
    # The old session belonged to the worktree's path, so later changes start fresh.
    run.set_task(num, worktree=0, cwd=repo, session=None)


# -- kept worktrees --------------------------------------------------------
def keep_days(run: Run) -> float:
    days = run.config.get("keep_worktrees_days", KEEP_DAYS)  # Missing in the settings of a run already going.
    return days if isinstance(days, (int, float)) and days >= 0 else KEEP_DAYS


def due(run: Run, kept: dict | None) -> bool:
    finished, now = run.get("finished_at"), time.time()
    if not kept or not finished or run.get("status") != "finished":
        return False
    # Merging is allowed after the finish, and that worktree gets its full time too.
    return now - max(finished, kept["at"]) >= keep_days(run) * 86400 and now - kept.get("checked", 0) >= RECHECK


def real_path(run: Run, num: int) -> str:
    """Where the kept folder is when no link stands in for it, or for anything above it below the run folder."""
    return os.path.join(os.path.realpath(run.dir), "worktrees", f"T{num}")


def elsewhere(run: Run, num: int, kept: dict) -> str | None:
    """Why the recorded path is not the worktree that was kept. A link there leads removal to somebody else's folder."""
    real = real_path(run, num)
    if os.path.realpath(kept["path"]) != real:
        return "It is reached through a link, so it is not the folder that was kept."
    records = need(kept["repo"], "worktree", "list", "--porcelain", "-z", exact=True).split("\0\0")
    if not any({f"worktree {real}", f"branch refs/heads/{kept['branch']}"} <= set(record.split("\0")) for record in records):
        return f"Git does not list this folder as the worktree of {kept['branch']}."
    return None


def stranded(run: Run, num: int, kept: dict) -> list[str]:
    """Commits that only this worktree's HEAD or its log still reach. Removing the worktree loses the way to them.

    Git's own entry is read, not the folder, so this also works when somebody deleted the folder by hand.
    """
    repo, link = kept["repo"], os.path.join(real_path(run, num), ".git")
    seen = set()
    for admin in Path(repo, "worktrees").glob("*"):
        pointer = admin / "gitdir"
        if not pointer.is_file() or os.path.realpath(admin / os.fsdecode(pointer.read_bytes()).removesuffix("\n")) != link:
            continue
        here = f"--git-dir={admin}"
        seen |= set(need(repo, here, "rev-parse", "HEAD").split())
        seen |= set(need(repo, here, "log", "-g", "--format=%H", "HEAD", "--").split())
    if not seen:
        return []
    # Not `--all`: that counts the HEAD of every worktree, this one's too.
    return need(repo, "rev-list", "--stdin", "--not", "--glob=refs/*", feed="\n".join(seen).encode()).split()


def differs(run: Run, num: int, kept: dict) -> str | None:
    """What a kept worktree holds that was not merged. Removing it would lose that."""
    tree, found = kept["path"], []
    if os.path.realpath(tree) != real_path(run, num):  # Before anything is read through it.
        return elsewhere(run, num, kept)
    if not Path(tree, ".git").is_file():
        return "It is no longer a Git worktree."
    if os.path.realpath(os.path.join(tree, need(tree, "rev-parse", "--git-common-dir", exact=True))) != kept["repo"]:
        return "It now belongs to another repository."
    try:
        if snapshot(run, {"num": num, "cwd": tree}) != kept["seen"]:
            found.append("Its files, staged changes, commit or branch differ from what was merged.")
    except RuntimeError as exc:  # Its advice is for before a merge, so keep only the paths it lists.
        found.append("\n".join(line for line in str(exc).split("\n") if line.startswith("  ")) or str(exc))
    # Without --exclude-standard, so ignored files count: removing a worktree deletes them without a word.
    others = [name for name in need(tree, "ls-files", "--others", "-z", "--", *PROJECT, exact=True).split("\0") if name]
    if others:
        more = f"\n  and {len(others) - NAMED} more" if len(others) > NAMED else ""
        found.append("Files that were not merged (ignored or left out):\n"
                     + "\n".join(f"  {shown(name)}" for name in others[:NAMED]) + more)
    return "\n".join(found) or None


def remove(run: Run, num: int, kept: dict) -> None:
    """Take away a checked worktree and its branch. Git is never forced: whatever it refuses stays."""
    tree, branch, repo = kept["path"], kept["branch"], kept["repo"]
    if tree != str(run.dir / "worktrees" / f"T{num}") or branch != f"orch/{run.name}/T{num}":
        raise RuntimeError("The record of it does not match this run.")
    present = os.path.lexists(tree)
    if not os.path.isdir(repo):
        if present:
            raise RuntimeError(f"Its repository {shown(repo)} is gone or has moved.")
        return  # Nothing is left to remove.
    there, tip = git(repo, "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}")
    if there and tip != kept["commit"]:
        raise RuntimeError(f"Branch {branch} has moved since the merge.")
    # Looked at last, right before removing. A commit made in the milliseconds after this is accepted as lost from
    # view: Git has no way to lock a worktree's HEAD against its own commands.
    if lost := stranded(run, num, kept):
        more = f" and {len(lost) - NAMED} more" if len(lost) > NAMED else ""
        raise RuntimeError(f"It holds commits that were not merged and that only its HEAD or HEAD log reach: "
                           f"{', '.join(sha[:12] for sha in lost[:NAMED])}{more}. A branch on each keeps it.")
    if present:
        if why := elsewhere(run, num, kept):
            raise RuntimeError(why)
        need(tree, "clean", "-fdq", "--", CACHES)
        need(repo, "worktree", "remove", tree)
    else:
        git(repo, "worktree", "remove", tree)  # Clears Git's entry, if the folder was deleted by hand.
    if there:  # `-d` refuses a branch that is checked out, or whose work the checkout no longer holds.
        # Another repository may stand where the checkout was, with a branch of the same name.
        checkout = kept["checkout"]
        done, common = git(checkout, "rev-parse", "--git-common-dir", exact=True)
        ours = done and os.path.realpath(os.path.join(checkout, common)) == repo
        need(checkout if ours else repo, "branch", "-d", branch)


def tidy(run: Run, until: float) -> bool:
    """Remove the worktrees of a finished run that have been kept long enough. True if one newly has to stay."""
    new = looked = False
    for task in run.tasks():
        num, key = task["num"], f"kept.{task['num']}"
        kept = run.get(key)
        if time.time() > until or not due(run, kept):
            continue
        finished = run.get("finished_at")
        try:  # Slow, so before the database is locked.
            why = differs(run, num, kept) if os.path.lexists(kept["path"]) else None
        except Exception as exc:
            why = f"It could not be checked: {shown(str(exc) or type(exc).__name__)}"
        with run.tx():  # A resume waits for this, and another patrol cannot do the same at once.
            if run.get("finished_at") != finished or run.get(key) != kept or not due(run, kept):
                continue
            if why is None:
                try:
                    remove(run, num, kept)
                except (RuntimeError, OSError) as exc:
                    why = str(exc)
            looked = True
            if why is None:
                run.set(key, None)
                run.log("tidy", f"T{num}: removed its kept worktree {shown(kept['path'])}")
                continue
            run.set(key, {**kept, "why": why, "checked": time.time()})
            if not os.path.lexists(kept["path"]):  # Only the branch is left, and it holds the work: nothing to act on.
                if not kept.get("why"):
                    run.log("tidy", f"T{num}: branch {kept['branch']} is kept: {why}")
            elif not kept.get("why"):  # Said once. The README keeps saying it.
                new = True
                run.log("tidy", f"T{num}: its worktree was not removed: {why}")
                run.alert(f"T{num}'s worktree was not removed. See {run.dir / 'README.md'}")
    if looked:
        index(run)
    return new


def tidy_all() -> list[Run]:
    """Kept worktrees in every run, finished ones included. Returns the runs that have something new to say."""
    told, until = [], time.time() + TIDY_SECONDS
    for path in sorted(home().iterdir()) if home().is_dir() else []:
        try:
            if not path.is_symlink() and (path / "run.json").is_file():
                run = Run(path)
                if tidy(run, until):
                    told.append(run)
        except Exception as exc:  # One broken run must not keep the others from being cleaned.
            print(f"{path.name}: its worktrees were not looked at: {exc}", file=sys.stderr)
    return told


def try_merge(run: Run, task: dict) -> str:
    try:
        said = merge(run, task)
    except RuntimeError as exc:
        return str(exc)
    run.log("merge", f"T{task['num']}")
    return said


def uncommitted(repo: str) -> list[str]:
    """Changes a new worktree would not contain."""
    done, said = git(repo, "status", "--porcelain", "-z", "--no-renames", "--untracked-files=all",
                     "--ignore-submodules=none")
    if not done:
        return said.splitlines()
    return [name[3:] for name in said.split("\0") if name and not cache(name[3:])]


def listing(run: Run, only: int | None = None) -> str:
    parts = []
    for task in run.tasks():
        paths, kept = run.get(f"files.{task['num']}", []), run.get(f"kept.{task['num']}")
        if not (paths or kept) or only not in (None, task["num"]):
            continue
        state = f"{task['status']}, not merged yet" if task["worktree"] else task["status"]
        lines = [f"  {shown(path)}" for path in paths]
        if kept:
            there = os.path.lexists(kept["path"])
            lines.append(f"  kept worktree: {shown(kept['path'])}" if there
                         else f"  kept branch: {kept['branch']} (its worktree is gone)")
            if kept.get("why"):
                lines.append(("  not removed: " if there else "  because: ") + kept["why"].replace("\n", "\n    "))
        parts.append(f"T{task['num']} {task['title']} ({state})\n" + "\n".join(lines))
    return "\n\n".join(parts) or "No files recorded yet."


def index(run: Run) -> None:
    """README.md in the run folder: the one page to open when browsing by hand."""
    result = run.dir / "result.md"
    lines = [f"# {run.name}", "", f"Status: {run.get('status')}", "", run.config["goal"], ""]
    if result.is_file():
        lines += ["## Result", "", result.read_text(encoding="utf-8").strip(), ""]
    needs = run.get("needs", {})
    if needs:
        lines += ["## Needs you", "", *(f"- {key}: {text}" for key, text in needs.items()), ""]
    if (run.dir / "decisions.md").is_file():
        lines += ["What was decided, by whom and why: [decisions.md](decisions.md)", ""]
    lines += ["## Tasks", "", "| Task | State | Read |", "| --- | --- | --- |"]
    for task in run.tasks():
        folder = run.task_dir(task["num"])
        links = ", ".join(f"[{name}](tasks/T{task['num']}/{name}.md)" for name in ("brief", "progress", "findings", "report", "handoff")
                          if (folder / f"{name}.md").is_file())
        lines.append(f"| T{task['num']} {task['title'].replace('|', '/')} | {task['status']} | {links} |")
    lines += ["", "## Files made", "", "```text", listing(run), "```", "",
              "Reviews are in `debates/`, orch handovers in `handoffs/`, and the timeline in `log.md`.", ""]
    text = "\n".join(lines)
    path = run.dir / "README.md"
    if not path.is_file() or path.read_text(encoding="utf-8") != text:
        write_atomic(path, text, flush=False)  # Written from the state, and often.
