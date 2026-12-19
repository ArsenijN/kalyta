from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from kalyta import db
from kalyta.db import Migration, MigrationError


def test_connect_applies_pragmas(db_path: Path) -> None:
    conn = db.connect(db_path)
    try:
        assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
        assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        assert conn.execute("PRAGMA busy_timeout").fetchone()[0] == 5000
    finally:
        conn.close()


def test_migrate_fresh_database_reaches_latest(db_path: Path) -> None:
    conn = db.connect(db_path)
    try:
        latest = db.bundled_migrations()[-1].version
        assert db.migrate(conn) == latest
        assert db.migrate(conn) == latest  # re-running is a no-op
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_schema WHERE type='table'")}
        assert {"person", "fund", "txn", "allocation", "purchase", "fund_transfer"} <= tables
    finally:
        conn.close()


def test_failed_migration_leaves_no_trace(db_path: Path) -> None:
    conn = db.connect(db_path)
    try:
        good = Migration(1, "0001_good.sql", "CREATE TABLE a (x INTEGER) STRICT;")
        bad = Migration(2, "0002_bad.sql", "CREATE TABLE b (x INTEGER) STRICT; SELECT * FROM nope;")
        with pytest.raises(MigrationError, match=r"0002_bad\.sql"):
            db.migrate(conn, [good, bad])
        assert db.schema_version(conn) == 1
        names = {r[0] for r in conn.execute("SELECT name FROM sqlite_schema")}
        assert "a" in names
        assert "b" not in names
        assert not conn.in_transaction
    finally:
        conn.close()


def test_database_newer_than_code_is_rejected(db_path: Path) -> None:
    conn = db.connect(db_path)
    try:
        conn.execute("PRAGMA user_version = 99")
        with pytest.raises(MigrationError, match="newer"):
            db.migrate(conn)
    finally:
        conn.close()


def test_migration_versions_must_be_contiguous() -> None:
    with pytest.raises(MigrationError, match="without gaps"):
        db.migrate(
            sqlite3.connect(":memory:", autocommit=True),
            [Migration(1, "0001_a.sql", ""), Migration(3, "0003_c.sql", "")],
        )


def test_transaction_rolls_back_on_error(conn: sqlite3.Connection) -> None:
    with pytest.raises(RuntimeError), db.transaction(conn):
        conn.execute("INSERT INTO category (name) VALUES ('Транспорт')")
        raise RuntimeError("boom")
    assert conn.execute("SELECT count(*) FROM category").fetchone()[0] == 0


def test_nested_transaction_rolls_back_only_inner(conn: sqlite3.Connection) -> None:
    with db.transaction(conn):
        conn.execute("INSERT INTO category (name) VALUES ('Транспорт')")
        with pytest.raises(RuntimeError), db.transaction(conn):
            conn.execute("INSERT INTO category (name) VALUES ('Книги')")
            raise RuntimeError("inner")
    names = [r[0] for r in conn.execute("SELECT name FROM category")]
    assert names == ["Транспорт"]


def test_upgrade_keeps_existing_rows(db_path: Path) -> None:
    conn = db.connect(db_path)
    try:
        bundled = db.bundled_migrations()
        db.migrate(conn, bundled[:2])
        conn.execute(
            "INSERT INTO account (kind, external_id, name) VALUES ('bank', 'acc-1', 'Картка')"
        )
        conn.execute(
            "INSERT INTO txn (account_id, source, external_id, time, amount)"
            " VALUES (1, 'mono', 'op-1', 1, -100)"
        )
        assert db.migrate(conn) == bundled[-1].version
        row = conn.execute("SELECT is_jar, fund_id FROM account").fetchone()
        assert tuple(row) == (0, None)
        assert conn.execute("SELECT count(*) FROM txn").fetchone()[0] == 1
    finally:
        conn.close()
