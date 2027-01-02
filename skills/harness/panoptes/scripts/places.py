"""Find places in tracked project files for maps and worker briefs."""

from __future__ import annotations

import ast
import collections
import io
import os
import posixpath
import re
import stat
import subprocess
import sys
import time
import tokenize
from pathlib import Path
from typing import NamedTuple

FILE_BYTES = 2 * 1024 * 1024
MAP_READ_BYTES = 32 * 1024 * 1024
MAP_BYTES = 512 * 1024
MAP_SECONDS = 3
BRIEF_CHARS = 6000
REPORT_PLACES = 20
RULE_FILES = ("AGENTS.md", "CLAUDE.md", "CONTRIBUTING.md")

JS = {".js", ".jsx", ".mjs", ".cjs", ".ts", ".tsx", ".mts", ".cts"}
SHELL = {".sh", ".bash", ".zsh", ".ksh"}
MARKDOWN = {".md", ".markdown"}
IDENT = r"[^\W\d]\w*"
JS_DECL = r"(?:(?:export|default|declare|async|abstract)\s+)*(?:function(?:\s+|\s*\*\s*)|(?:class|interface|type|enum|namespace|const|let|var)\s+)"
PATTERNS = {
    ".py": rf"(?:(?:async\s+)?def|class)\s+({IDENT})\b|([A-Z][A-Z0-9_]*)\s*(?::[^=]+)?=(?!=)",
    **dict.fromkeys(JS, rf"{JS_DECL}({IDENT})\b"),
    ".go": rf"func\s+(?:\([^)]*\)\s*)?({IDENT})\b|(?:type|const|var)\s+({IDENT})\b",
    ".rs": rf"(?:pub(?:\([^)]*\))?\s+)?(?:(?:async|unsafe)\s+)*(?:fn|struct|enum|trait|type|mod|const|static)\s+({IDENT})\b",
    ".java": rf"(?:(?:public|protected|private|static|final|sealed|abstract)\s+)*(?:class|interface|enum|record)\s+({IDENT})\b|(?:[\w<>\[\],.?]+\s+)+({IDENT})\s*\([^;]*\)\s*\{{",
    **dict.fromkeys({".c", ".h"}, rf"(?:[\w*]+[ \t]+)+\**({IDENT})\s*\([^;]*\)\s*\{{|(?:struct|union|enum)\s+({IDENT})\s*\{{|#\s*define\s+({IDENT})\b"),
    **dict.fromkeys(SHELL, rf"(?:function\s+({IDENT})\s*(?:\(\s*\))?\s*\{{?|({IDENT})\s*\(\s*\)\s*\{{?)\s*(?:$|[^\w])"),
}
DECLARATIONS = {ext: re.compile(pattern) for ext, pattern in PATTERNS.items()}
TEST_NAME = re.compile(r"test_(.+)\.py$|(.+)_test\.(?:py|go|rs|sh)$|(.+)[._-](?:test|spec)\.(?:[cm]?[jt]sx?)$|(.+?)(?:Test|Tests)\.java$")
JS_IMPORT = re.compile(
    rf"""^\s*(?:import\s*(?:[^'";]*?\bfrom\s*)?|(?:(?:const|let|var)\s+{IDENT}\s*=\s*)?(?:require|import)\s*\(\s*)(['"])(\.{{1,2}}/[^'"\r\n]+)\1"""
)
LINE_REF = re.compile(r":([0-9]{1,9})(?:-[0-9]{1,9})?")
CLOSING_QUOTE = re.compile(r"`+|['\"]")
FENCE = re.compile(r" {0,3}(`{3,}|~{3,})(.*)")
HEADING = re.compile(r" {0,3}(#{1,6})[ \t]+(.+?)\s*#*\s*$")
LEFT = frozenset("(`'\"[{<:=")
RIGHT = frozenset(")`'\"]}>,;!?")
STOP = frozenset(("if", "while", "for", "switch", "return"))


class Symbol(NamedTuple):
    name: str
    start: int
    end: int


class Place(NamedTuple):
    path: str
    line: int
    words: str


def _tracked(root, *, strict: bool = False) -> tuple[Path | None, dict[str, str]]:
    """Read modes and literal names from this checkout's index."""
    try:
        root = Path(root).resolve()
        if not root.is_dir() or not any((folder / ".git").exists() for folder in (root, *root.parents)):
            return None, {}
        result = subprocess.run(["git", "-C", str(root), "ls-files", "-z", "--stage", "--", "."],
                                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                stderr=subprocess.DEVNULL, timeout=2, check=True)
        entries = {}
        for entry in result.stdout.split(b"\0"):
            info, tab, name = entry.partition(b"\t")
            if tab:
                entries[os.fsdecode(name)] = info.split(b" ", 1)[0].decode("ascii")
        return root, entries
    except (OSError, ValueError, TypeError, RuntimeError, subprocess.SubprocessError):
        if strict:
            raise
        return None, {}


def _open(root: Path, name: str) -> int:
    """Open a path inside the checkout without following symlinks or waiting on a FIFO."""
    parts = Path(name).parts
    if not parts or Path(name).is_absolute() or ".." in parts:
        raise ValueError("Expected a project-relative file")
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    folder = os.open(root, flags | os.O_DIRECTORY)
    try:
        for part in parts[:-1]:
            child = os.open(part, flags | os.O_DIRECTORY, dir_fd=folder)
            os.close(folder)
            folder = child
        return os.open(parts[-1], flags, dir_fd=folder)
    finally:
        os.close(folder)


def _read(root: Path, name: str, limit: int = FILE_BYTES) -> tuple[str | None, int]:
    """Read bounded text and return how many bytes the read used."""
    used = 0
    try:
        with os.fdopen(_open(root, name), "rb") as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_size > limit:
                return None, 0
            data = stream.read(limit + 1)
        used = len(data)
        if used > limit or b"\0" in data:
            return None, used
        encoding = tokenize.detect_encoding(io.BytesIO(data).readline)[0] if Path(name).suffix == ".py" else "utf-8-sig"
        return data.decode(encoding), used
    except (OSError, SyntaxError, LookupError, ValueError):
        return None, used


def _tree(text: str) -> ast.Module | None:
    """Let incomplete and deeply nested Python fall back to declarations."""
    try:
        return ast.parse(text)
    except (SyntaxError, ValueError, RecursionError):
        return None


def _python(nodes: list, prefix: str = ""):
    """Yield declarations in source order, descending only into classes."""
    for node in nodes:
        if isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            name = prefix + node.name
            start = min([node.lineno, *(deco.lineno for deco in node.decorator_list)])
            yield Symbol(name, start, node.end_lineno)
            if isinstance(node, ast.ClassDef):
                yield from _python(node.body, name + ".")
        elif not prefix and isinstance(node, (ast.Assign, ast.AnnAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            for target in targets:
                if isinstance(target, ast.Name) and target.id.isupper() and target.id != "_":
                    yield Symbol(target.id, node.lineno, node.end_lineno)


def _markdown(lines: list[str]):
    """Give each heading the range up to its next peer or parent."""
    pending, found = [], []
    fence = None
    for num, line in enumerate(lines, 1):
        mark = FENCE.match(line)
        if fence:
            if mark and mark[1][0] == fence[0] and len(mark[1]) >= len(fence) and not mark[2].strip():
                fence = None
            continue
        if mark:
            fence = mark[1]
            continue
        title = HEADING.match(line)
        if title:
            level, name = len(title[1]), title[2]
        elif (num > 1 and line.strip() and re.fullmatch(r" {0,3}(?:=+|-+)\s*", line)
              and lines[num - 2].strip() and not lines[num - 2].lstrip().startswith(("#", "-", "`", "~", ">"))):
            level, name = (1 if line.lstrip().startswith("=") else 2), lines[num - 2].strip()
            num -= 1
        else:
            continue
        while pending and pending[-1][0] >= level:
            _, start, prior = pending.pop()
            found.append(Symbol(prior, start, num - 1))
        pending.append((level, num, name))
    found.extend(Symbol(name, start, len(lines)) for _, start, name in pending)
    return sorted(found, key=lambda item: item.start)


def _lines(text: str) -> list[str]:
    """Count source lines without treating Unicode separators as newlines."""
    return text.replace("\r\n", "\n").replace("\r", "\n").removesuffix("\n").split("\n") if text else []


def _source_lines(text: str):
    """Keep line numbers while skipping standalone C-style comments."""
    block = False
    for line in _lines(text):
        line = line.lstrip()
        if block or line.startswith("/*"):
            end = line.find("*/")
            block = end == -1
            line = "" if block else line[end + 2:].lstrip()
        yield "" if line.startswith("//") else line


def _outline(ext: str, text: str) -> list[Symbol] | None:
    """Use real ranges where known, and declaration lines for pattern matches."""
    if ext == ".py":
        tree = _tree(text)
        if tree is not None:
            return list(_python(tree.body))
    if ext in MARKDOWN:
        return _markdown(_lines(text))
    pattern = DECLARATIONS.get(ext)
    if pattern is None:
        return None
    lines = list(_source_lines(text)) if ext in JS or ext in (".go", ".rs", ".java", ".c", ".h") else _lines(text)
    found = []
    for num, line in enumerate(lines, 1):
        candidate = line.lstrip()[:4096]
        if ext in (".c", ".h", ".java") and candidate.rstrip().endswith(")") and num < len(lines):
            if lines[num].lstrip().startswith("{"):
                candidate += " {"
        match = pattern.match(candidate)
        if match:
            name = next(group for group in match.groups() if group is not None)
            if name not in STOP:
                found.append(Symbol(name, num, num))
    return found


def outline(path) -> list[Symbol] | None:
    """Find names and inclusive line ranges in a supported source file."""
    try:
        path = Path(path)
        text, _ = _read(path.parent, path.name)
        return _outline(path.suffix.lower(), text) if text is not None else None
    except (OSError, TypeError, ValueError, RecursionError):
        return None


def _python_imports(path: str, text: str, modules: dict[str, list[str]], short: dict[str, list[str]]) -> set[str]:
    """Resolve Python imports only when the project gives a unique module."""
    tree = _tree(text)
    if tree is None:
        return set()
    package = Path(path).parent.parts
    found = set()
    for node in ast.walk(tree):
        relative = False
        if isinstance(node, ast.Import):
            names = [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom):
            relative = bool(node.level)
            up = node.level - 1
            if node.level and up > len(package):
                continue
            parent = package[:len(package) - up] if node.level else ()
            base = ".".join([*parent, *([node.module] if node.module else [])])
            names = [base, *[".".join(filter(None, (base, alias.name))) for alias in node.names]]
        else:
            continue
        for name in names:
            matches = modules.get(name, ())
            if not matches and not relative and name not in sys.stdlib_module_names:
                matches = short.get(name, ())
            if len(matches) == 1:
                found.add(matches[0])
    return found


def _js_imports(path: str, text: str, files: dict[str, str]) -> set[str]:
    """Resolve literal sibling imports without guessing package aliases."""
    found = set()
    for line in _source_lines(text):
        for _, name in JS_IMPORT.findall(line[:4096]):
            base = posixpath.normpath(posixpath.join(posixpath.dirname(path), name))
            if base in files:
                found.add(base)
                continue
            matches = [name for ext in JS for name in (base + ext, base + "/index" + ext) if name in files]
            if len(matches) == 1:
                found.add(matches[0])
    return found


def _regular(mode: str) -> bool:
    """Git's regular modes exclude symlinks and submodules."""
    return mode.startswith("100")


class _Budget:
    """Share the map's reading budget between outlines and import lookup."""

    def __init__(self, fraction: float = 1):
        self.until = time.monotonic() + MAP_SECONDS * fraction
        self.left = int(MAP_READ_BYTES * fraction)

    def spent(self) -> bool:
        return self.left <= 0 or time.monotonic() >= self.until

    def read(self, root: Path, name: str) -> str | None:
        if self.spent():
            return None
        text, used = _read(root, name, min(FILE_BYTES, self.left))
        self.left -= used
        return text


def _test_index(root: Path, entries: dict[str, str], budget: _Budget) -> dict[str, list[str]]:
    """Index test filenames and explicit imports once for the whole checkout."""
    stems = collections.defaultdict(list)
    modules = collections.defaultdict(list)
    short = collections.defaultdict(list)
    tests = {}
    for name, mode in entries.items():
        if not _regular(mode):
            continue
        path = Path(name)
        match = TEST_NAME.fullmatch(path.name)
        if match:
            tests[name] = next(group for group in match.groups() if group is not None)
        else:
            stems[path.stem].append(name)
        if path.suffix == ".py":
            parts = path.with_suffix("").parts
            if parts[-1] == "__init__":
                parts = parts[:-1]
            if parts and parts[-1].isidentifier():
                short[parts[-1]].append(name)
            if all(part.isidentifier() for part in parts):
                for module in {parts, parts[1:] if parts and parts[0] == "src" else parts} - {()}:
                    modules[".".join(module)].append(name)
    found = collections.defaultdict(list)
    regular = {name: mode for name, mode in entries.items() if _regular(mode)}
    for test, stem in tests.items():
        if budget.spent():
            break
        ext = Path(test).suffix
        text = budget.read(root, test)
        if text is None:
            continue
        family = next((group for group in (JS, SHELL) if ext in group), {ext})
        peers = [name for name in stems.get(stem, ()) if Path(name).suffix in family]
        siblings = [name for name in peers if Path(name).parent == Path(test).parent]
        matches = set(siblings if len(siblings) == 1 else peers if len(peers) == 1 else ())
        if ext == ".py":
            matches.update(_python_imports(test, text, modules, short))
        elif ext in JS:
            matches.update(_js_imports(test, text, regular))
        for name in matches - {test}:
            found[name].append(test)
    return found


def _name(root: Path, path) -> str | None:
    """Normalise an input path without resolving it through a tracked symlink."""
    try:
        path = Path(path)
        path = path.relative_to(root) if path.is_absolute() else path
        return path.as_posix() if ".." not in path.parts else None
    except (TypeError, ValueError):
        return None


def tests_for(root, path, files) -> list[str]:
    """Return readable tracked tests with a plain name or import match."""
    root, entries = _tracked(root)
    if root is None:
        return []
    name = _name(root, path)
    if not _regular(entries.get(name, "")):
        return []
    try:
        keep = {_name(root, file) for file in files} if files is not None else entries
    except TypeError:
        return []
    return [test for test in _test_index(root, entries, _Budget()).get(name, ()) if test in keep]


def _one_line(text: str) -> str:
    """Escape control characters and literal backslashes for display."""
    return "".join(char if char.isprintable() and char != "\\" else ascii(char)[1:-1] for char in text)


def _code(text: str, *, escaped: bool = False) -> str:
    """Keep a filename or other untrusted text inside one Markdown code span."""
    text = text if escaped else _one_line(text)
    ticks = "`" * (1 + max((len(run) for run in re.findall(r"`+", text)), default=0))
    return f"{ticks} {text} {ticks}" if text.startswith(("`", " ")) or text.endswith(("`", " ")) else f"{ticks}{text}{ticks}"


def _symbols(items: list[Symbol], python: bool, limit: int):
    """Put top-level Python declarations before methods when the list must shrink."""
    if python and len(items) > limit:
        items = sorted(items, key=lambda item: "." in item.name)
    return items[:limit]


def _symbol(item: Symbol) -> str:
    place = f"L{item.start}" if item.start == item.end else f"L{item.start}-{item.end}"
    return f"{place} {_code(item.name[:100])}"


def project_map(root, *, strict: bool = False) -> str:
    """Build a bounded map in index order, saying where detail was left out."""
    budget = _Budget()
    root, entries = _tracked(root, strict=strict)
    if root is None:
        return ""
    if not entries:
        return "# Project map\n\nNo tracked files.\n"
    imports = _Budget(0.5)
    imports.until = min(imports.until, budget.until)
    tests = _test_index(root, entries, imports)
    budget.left -= MAP_READ_BYTES // 2 - imports.left
    parts = ["# Project map\n", "\n"]
    size = sum(map(len, parts))
    for count, (name, mode) in enumerate(entries.items()):
        line = f"- {_code(name)}"
        ext = Path(name).suffix.lower()
        if not _regular(mode):
            line += " (submodule)" if mode == "160000" else " (symlink)"
        elif not budget.spent() and (ext in DECLARATIONS or ext in MARKDOWN):
            text = budget.read(root, name)
            if text is None:
                line += " (outline unavailable)"
            else:
                items = _outline(ext, text) or []
                if items:
                    line += " — " + ", ".join(map(_symbol, _symbols(items, ext == ".py", 12)))
                if len(items) > 12:
                    line += f" ({len(items) - 12} more declarations)"
        related = tests.get(name, ())
        if related:
            line += " · Tests " + ", ".join(map(_code, related[:5]))
            if len(related) > 5:
                line += f" ({len(related) - 5} more tests)"
        size += len(line.encode("utf-8")) + 1
        if size > MAP_BYTES - 256:
            parts.append(f"Map size limit reached. {len(entries) - count} tracked paths omitted.\n")
            break
        parts.append(line + "\n")
    if budget.spent() or imports.spent():
        parts.append("Reading stopped at the map limit. Some outlines or test matches may be missing.\n")
    return "".join(parts)


def _end(text: str, pos: int) -> bool:
    """Accept punctuation at the end of a mention without accepting path prefixes."""
    if pos == len(text) or text[pos].isspace() or text[pos] in RIGHT:
        return True
    return text[pos] in ".:" and (pos + 1 == len(text) or text[pos + 1].isspace() or text[pos + 1] in RIGHT)


def _mentions(text: str, root: Path, entries, other_roots=(), cut: list | None = None):
    """Find literal tracked paths with optional line numbers, longest mention first at each position.

    It runs in the supervisor's own pass, so it has a time limit too; `cut` is told when that ran out.
    """
    if not isinstance(text, str):
        return
    budget = _Budget()
    counts = collections.Counter(name.rsplit("/", 1)[-1] for name in entries)
    matches = []
    for name in entries:
        if budget.spent():
            if cut is not None:
                cut.append(True)
            break
        basename = name.rsplit("/", 1)[-1]
        if basename not in text and _one_line(basename) not in text:
            continue  # Every way of writing its path holds this, so most files cost one look.
        aliases = {str(folder / name) for folder in (root, *other_roots)} | {"./" + name}
        if "/" in name or counts[basename] == 1:
            aliases.add(name)
        if counts[basename] == 1:
            aliases.add(basename)
        for alias in aliases | {_one_line(alias) for alias in aliases}:
            start = text.find(alias)
            while start != -1:
                end = start + len(alias)
                ref = LINE_REF.match(text, end)
                quote = CLOSING_QUOTE.match(text, end) if ref is None else None
                if quote and text[max(0, start - len(quote[0])):start] == quote[0]:
                    ref = LINE_REF.match(text, quote.end())
                after = ref.end() if ref else end
                if ((start == 0 or text[start - 1].isspace() or text[start - 1] in LEFT)
                        and _end(text, after)):
                    matches.append((start, -after, -len(alias), alias not in aliases, name, int(ref[1]) if ref else None))
                start = text.find(alias, start + 1)
    past = 0
    for start, end, _, _, name, line in sorted(matches):
        if start >= past:
            yield name, line
            past = -end


def rules(root, names, folders=()) -> str:
    """One line naming the rule files that apply to the work: a CLI may not have loaded them.

    Those in the start folder and above it, and above each named file and folder, as far up as the repository's top.
    """
    root = Path(root).resolve()
    top = next((folder for folder in (root, *root.parents) if (folder / ".git").exists()), None)
    top, entries = _tracked(top) if top else (None, {})
    if top is None:
        return ""
    wanted = [root, *root.parents, *(parent for name in names for parent in (root / name).parents)]
    wanted += [above for folder in folders for above in (folder, *folder.parents)]
    wanted = sorted({folder.relative_to(top) for folder in wanted if folder.is_relative_to(top)},
                    key=lambda folder: (len(folder.parts), folder))
    found = [path for folder in wanted for rule in RULE_FILES
             if _regular(entries.get(path := (folder / rule).as_posix(), ""))]
    if not found:
        return ""
    if len(found) > 6:
        found = [found[0], *found[-5:]]  # The top one and the nearest.
    shown = ", ".join(_code(os.path.relpath(top / path, root)) for path in found)  # As opened from the start folder.
    return f"Project rules · {shown}. Read those that are not already in your context.\n\n"


def named_in(text, root, *, other_roots=(), cut: list | None = None) -> list[str]:
    """Return unique tracked names in the order the brief mentions them."""
    root, entries = _tracked(root)
    if root is None:
        return []
    return list(dict.fromkeys(name for name, _ in _mentions(text, root, entries, other_roots, cut)))


def from_report(text, root, *, other_roots=(), cut: list | None = None) -> list[Place]:
    """Return up to twenty distinct, existing places with a short source snippet."""
    root, entries = _tracked(root)
    if root is None:
        return []
    found, seen, cached = [], set(), {}
    mentions = list(_mentions(text, root, entries, other_roots, cut))
    budget = _Budget()  # Reading has its own time.
    for name, line in mentions:
        if not line or (name, line) in seen or not _regular(entries[name]):
            continue
        seen.add((name, line))
        if name not in cached:
            cached[name] = _lines(budget.read(root, name) or "")
        lines = cached[name]
        if line <= len(lines):
            found.append(Place(name, line, _one_line(lines[line - 1].strip()[:100])))
        if len(found) == REPORT_PLACES or budget.spent():
            break
    return found


def for_brief(root, names, earlier, *, brief: str = "", cut: bool = False) -> str:
    """Fit named files, mentioned declarations and prior places into one character budget."""
    root, entries = _tracked(root)
    if root is None:
        return ""
    try:
        names = [names] if isinstance(names, (str, Path)) else names
        names = list(dict.fromkeys(name for path in names if (name := _name(root, path)) in entries))
    except TypeError:
        names = []
    previous = []
    if isinstance(earlier, (tuple, list)):
        for place in earlier[:REPORT_PLACES]:
            if (isinstance(place, (tuple, list)) and len(place) == 3
                    and isinstance(place[0], str) and place[0] in entries
                    and isinstance(place[1], int) and place[1] > 0 and isinstance(place[2], str)
                    and all(char.isprintable() for char in place[2])):
                name, line, words = place
                previous.append(f"- {_code(f'{name}:{line}')} — {_code(words[:100] or '(blank line)', escaped=True)}")
    if not names and not previous and not cut:
        return ""
    budget = _Budget()
    words = set(re.findall(IDENT, brief))
    headings, named, other = {}, [], []
    for name in names:
        source = budget.read(root, name) if _regular(entries[name]) else None
        length = f"{len(_lines(source))} lines" if source is not None else "length unavailable"
        headings[name] = f"- {_code(name)} ({length})"
        if source is not None:
            for item in _outline(Path(name).suffix.lower(), source) or ():
                short = item.name.rsplit(".", 1)[-1]
                priority = named if short in words or not short.isidentifier() and item.name in brief else other
                priority.append((name, _range(item)))
    tests = _test_index(root, entries, budget) if names and not budget.spent() else {}
    section = _brief_section(headings, named, other, tests, previous, budget.spent())
    return section + ("\nFinding places stopped at the time limit: some may be missing.\n" if cut else "")


def _range(item: Symbol) -> str:
    location = str(item.start) if item.start == item.end else f"{item.start}-{item.end}"
    return _code(f"{item.name[:100]} {location}")


def _brief_section(headings, named, other, tests, previous, spent: bool) -> str:
    """Pack declarations into short rows while counting every omission."""
    title, prior_title = "### Places in the project\n\n", "\n#### Places from earlier reports"
    left = BRIEF_CHARS - len(title) - 180  # Leave space to name omissions.
    shown, earlier = {}, []
    cut = collections.Counter()
    for group in (named, previous, [(name, "") for name in headings], other):
        if group is previous:
            for line in previous:
                cost = len(line) + 1 + (0 if earlier else len(prior_title) + 1)
                if cost <= left:
                    earlier.append(line)
                    left -= cost
                else:
                    cut["earlier places"] += 1
            continue
        for name, symbol in group:
            lines = shown.get(name, [])
            heading = "" if lines else headings[name]
            join = len(lines) > 1 and len(lines[-1]) + len(symbol) < 320
            cost = (len(heading) + 1 if heading else 0) + (len(symbol) + (2 if join else 3) if symbol else 0)
            if cost > left:
                cut["declarations" if symbol else "files"] += 1
                continue
            left -= cost
            if heading:
                shown[name] = lines = [heading]
            if symbol:
                if join:
                    lines[-1] += ", " + symbol
                else:
                    lines.append("  " + symbol)
    for name, lines in shown.items():
        related = tests.get(name, ())
        cut["test matches"] += len(related)
        for test in related:
            suffix = (" · Tests " if test == related[0] else ", ") + _code(test)
            if len(suffix) > left:
                break
            lines[0] += suffix
            left -= len(suffix)
            cut["test matches"] -= 1
    result = [line for name in headings for line in shown.get(name, ())]
    if earlier:
        result += [prior_title, *earlier]
    omitted = ", ".join(f"{count} {kind}" for kind, count in cut.items() if count)
    if omitted:
        result.append(f"\nOmitted to fit the brief: {omitted}.")
    if spent:
        result.append("\nReading stopped at the time or byte limit.")
    return title + "\n".join(result) + "\n"
