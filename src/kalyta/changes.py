"""Which version this is and what is new in it, out of CHANGELOG.md.

``python -m kalyta.changes 0.2.0`` prints the notes of one version, for its release on GitHub.
"""

from __future__ import annotations

import re
import sys
from dataclasses import dataclass
from pathlib import Path

from kalyta import __version__

# Written by install.sh: how far from the release the installed code is.
BUILD = Path(sys.prefix) / "share" / "kalyta-build"
_PLACES = (
    Path(__file__).with_name("CHANGELOG.md"),  # in the wheel
    Path(__file__).parents[2] / "CHANGELOG.md",  # in the repository
)
_HEADING = re.compile(r"^## (?:(\d+\.\d+\.\d+) — (\d{4}-\d\d-\d\d)|(\D.*))$", re.M)


@dataclass(frozen=True, slots=True)
class Release:
    version: str | None  # None: not released yet
    date: str | None
    notes: str  # Markdown

    def sections(self) -> list[tuple[str, list[str]]]:
        """(heading, items) in plain text; what stands before the first heading has none."""
        found: list[tuple[str, list[str]]] = [("", [])]
        for line in self.notes.splitlines():
            if line.startswith("### "):
                found.append((line[4:].strip(), []))
            elif text := _plain(line.removeprefix("- ")):
                found[-1][1].append(text)
        return [(heading, items) for heading, items in found if items]


def full_version() -> str:
    """``0.2.0``, or ``0.2.0+5.g1a2b3c4`` for a build between releases."""
    try:
        build = BUILD.read_text(encoding="ascii").strip()
    except (OSError, ValueError):
        build = ""
    known = re.fullmatch(r"[0-9a-z]+(\.[0-9a-z]+)*", build)
    return f"{__version__}+{build}" if known else __version__


def text() -> str:
    place = next((p for p in _PLACES if p.is_file()), None)
    return "" if place is None else place.read_text(encoding="utf-8")


def releases(changelog: str) -> list[Release]:
    """The latest first; what is not released yet only if there is something in it."""
    marks = list(_HEADING.finditer(changelog))
    ends = [m.start() for m in marks[1:]] + [len(changelog)]
    found = [
        Release(m[1], m[2], changelog[m.end() : end].strip())
        for m, end in zip(marks, ends, strict=True)
    ]
    return [r for r in found if r.version is not None or r.notes]


def _plain(line: str) -> str:
    line = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", line)
    return re.sub(r"\*\*|`", "", line).strip()


def main() -> None:
    wanted = sys.argv[1].removeprefix("v")
    notes = next((r.notes for r in releases(text()) if r.version == wanted), None)
    if notes is None:
        raise SystemExit(f"no version {wanted} in CHANGELOG.md")
    print(notes)


if __name__ == "__main__":
    main()
