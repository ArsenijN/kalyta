"""The version and the notes about it."""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any

import pytest

from kalyta import __version__, changes
from tests.test_webapp import get, run

TEXT = """# Що нового

Вступ.

## Ще не випущено

## 1.1.0 — 2026-02-03

Коротко.

### Нове

- **Лампа** з `кодом` і [посиланням](https://example.com).

## 1.0.0 — 2026-01-02

- Перша.
"""


def test_the_notes_are_read() -> None:
    new, first = changes.releases(TEXT)
    assert (new.version, new.date) == ("1.1.0", "2026-02-03")
    assert new.sections() == [("", ["Коротко."]), ("Нове", ["Лампа з кодом і посиланням."])]
    assert first.sections() == [("", ["Перша."])]
    ahead = changes.releases(TEXT.replace("випущено\n", "випущено\n\n- Стілець.\n"))[0]
    assert (ahead.version, ahead.sections()) == (None, [("", ["Стілець."])])


def test_the_changelog_is_of_this_version() -> None:
    found = [r for r in changes.releases(changes.text()) if r.version is not None]
    assert found[0].version == __version__
    versions = [tuple(map(int, str(r.version).split("."))) for r in found]
    assert versions == sorted(set(versions), reverse=True)
    dates = [r.date or "" for r in found]
    assert dates == sorted(dates, reverse=True)
    # A heading written some other way would hide its version.
    assert changes.text().count("\n## ") == len(found) + 1
    assert all(r.sections() for r in found)


def test_a_build_between_releases(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    build = tmp_path / "kalyta-build"
    monkeypatch.setattr(changes, "BUILD", build)
    assert changes.full_version() == __version__
    for said, shown in (("\n", ""), ("5.g1a2b3c4\n", "+5.g1a2b3c4"), ("<b>", "")):
        build.write_text(said)
        assert changes.full_version() == __version__ + shown


def test_the_app_shows_them(conn: sqlite3.Connection, w: dict[str, int]) -> None:
    async def check(client: Any) -> None:
        version = (await get(client, "/api/overview"))["version"]
        page = await get(client, "/api/changes")
        assert page["version"] == version and version.startswith(__version__)
        assert any(r["version"] == __version__ and r["sections"] for r in page["releases"])

    run(conn, check)
