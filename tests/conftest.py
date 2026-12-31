from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from pathlib import Path

import pytest

from kalyta import db, reading


@pytest.fixture
def db_path(tmp_path: Path) -> Path:
    return tmp_path / "kalyta-test.db"


@pytest.fixture
def conn(db_path: Path) -> Iterator[sqlite3.Connection]:
    connection = db.connect(db_path)
    db.migrate(connection)
    try:
        yield connection
    finally:
        connection.close()


@pytest.fixture(autouse=True)
def reading_here(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    """Receipts are read in the tests' own process, where the recognizers are replaced."""
    if "apart" not in request.keywords:
        monkeypatch.setattr(reading, "read_apart", lambda *a, **kw: reading.read_photo(*a, **kw))


# Bot fixtures live with their helpers; re-exported so any test module can use them.
from tests.bot_helpers import w  # noqa: E402

__all__ = ["w"]
