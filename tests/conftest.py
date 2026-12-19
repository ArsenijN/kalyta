from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from pathlib import Path

import pytest

from kalyta import db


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
