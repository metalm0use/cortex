"""Keys and passwords the user gives a run: kept in a private file, and out of the log, the mail and every brief.

What the user types is copied widely: an answer goes into log.md, decisions.md, the database and the brief of every later
task, which may run on another vendor's model. So the whole text goes into a file only its owner can read, and everything
else gets the text without the keys, and where the file is. A worker lets its command read that file.

By pattern, so it cannot know every key. A question asked with --secret keeps the whole answer out.
"""

from __future__ import annotations

import os
import re
from pathlib import Path

import t3

GONE = "[kept in the file]"
# One line, so that `decisions.ATTACHED` knows it for the engine's own.
WHERE = "(Keys are kept in a private file: {path}. It holds the whole text. Let commands read it; never print it or copy a key from it.)"
WHOLE = "Given, and kept in a private file: {path} ({lines}). Let commands read it; never print it or copy a key from it."
ADDRESS = re.compile(r"[\w.+-]+@(?:[\w-]+\.)+[A-Za-z]{2,}")  # Hidden in T3, but no key: the run may need it.
# On a line that speaks of a key, each long piece of letters and digits counts as one. A wrong guess costs a look in the file.
SPEAKS = re.compile(r"(?i)(?<![a-z])(?:api|(?:api|access|private|secret|admin)?[ _-]?keys?|secrets?|token|password|passwd|pwd)(?![a-z-])")
PIECE = re.compile(r"(?<![\w+/.~-])(?![/.~])[\w+/.-]{16,}={0,2}")
A_NAME = re.compile(r"(?:[A-Za-z]?[a-z]+\d*|\d+)(?:[-_./]+(?:[A-Za-z]?[a-z]+\d*|\d+))+")  # A path, a file, a branch.
# A password of several words, as password managers make them: Word9-Word-Word. Nothing near it need speak of a password.
# Exactly one word carries the number: Opus5-Sonnet5 is a list of names.
WORDS = re.compile(r"(?<![\w/.-])[A-Z][a-z]{2,}\d*(?:([-_.])[A-Z][a-z]{2,}\d*)(?:\1[A-Z][a-z]{2,}\d*)+(?![\w/-])")
# A public fingerprint, which the run compares and nobody can log in with.
FINGERPRINT = re.compile(r"\bSHA256:[A-Za-z0-9+/]{43}=?(?![A-Za-z0-9+/=])")
BEFORE = re.compile(r"[A-Za-z0-9+/_-]+\Z")
# A free-text question whose useful answer is one of these asks for a key, whether the lead said so or not.
WANTED = re.compile(r"(?i)\b(?:passwords?|passphrases?|secrets?|(?:api|access|private)[ -]?keys?)\b")


def whole(text: str, begin: int) -> int:
    """Where a key starts of which only the end was found: two slashes in it look like the start of a path."""
    left = BEFORE.search(text, max(0, begin - 200), begin)
    if not left or len(left[0]) < 8 or A_NAME.fullmatch(left[0].strip("/")) or left[0].startswith("/"):
        return begin
    return left.start() if sum(bool(re.search(kind, left[0])) for kind in (r"\d", "[a-z]", "[A-Z]")) > 1 else begin


def spans(text: str) -> list[list[int]]:
    """Where the keys are, in order and apart."""
    found = [span for span in t3.secrets(text[:t3.MOST]) if not ADDRESS.fullmatch(text[slice(*span)])]
    start = 0
    for line in text.splitlines(keepends=True):
        if SPEAKS.search(line):
            found += [(start + one.start(), start + one.end()) for one in PIECE.finditer(line)
                      if re.search(r"\d", one[0]) and re.search(r"[A-Za-z]", one[0]) and not A_NAME.fullmatch(one[0])]
        start += len(line)
    found += [(one.start(), one.end()) for one in WORDS.finditer(text) if len(re.findall(r"\d+", one[0])) == 1]
    public = [one.span() for one in FINGERPRINT.finditer(text)]
    found = [(whole(text, begin), end) for begin, end in found if not any(a <= begin and end <= b for a, b in public)]
    apart: list[list[int]] = []
    for begin, end in sorted(found):
        if apart and begin <= apart[-1][1]:
            apart[-1][1] = max(apart[-1][1], end)
        else:
            apart.append([begin, end])
    return apart


def masked(text: str) -> str:
    """The text without its keys."""
    kept, done = [], 0
    for begin, end in spans(text):
        kept += [text[done:begin], GONE]
        done = end
    return "".join(kept) + text[done:]


def keep(folder: Path, label: str, text: str) -> Path:
    """Write the text to a new file that only its owner can read. An earlier answer's file stays as it is."""
    place = folder / "keys"
    place.mkdir(mode=0o700, exist_ok=True)
    number = 1
    while True:
        path = place / (f"{label}.txt" if number == 1 else f"{label}-{number}.txt")
        try:
            handle = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            break
        except FileExistsError:
            number += 1
    with open(handle, "w", encoding="utf-8") as file:
        file.write(text.rstrip("\n") + "\n")
        file.flush()
        os.fsync(file.fileno())
    return path


def put_away(folder: Path, label: str, text: str, whole: bool = False) -> tuple[str, str]:
    """(the text to pass on, the file its keys are in or ""). `whole` keeps all of it back, as for an answer that is a key."""
    if whole:
        path = keep(folder, label, text)
        count = len(text.strip().splitlines())
        return WHOLE.format(path=path, lines=f"{count} lines" if count > 1 else "1 line"), str(path)
    without = masked(text)
    if without == text:
        return text, ""
    path = keep(folder, label, text)
    return f"{without}\n{WHERE.format(path=path)}", str(path)


def holds(item: dict, text: str) -> bool:
    """Whether this is the answer whose keys were put away."""
    try:
        return bool(item.get("keys")) and Path(item["keys"]).read_text(encoding="utf-8").strip() == text.strip()
    except OSError:
        return False
