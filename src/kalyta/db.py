"""SQLite connection, explicit transactions and schema migrations."""

from __future__ import annotations

import itertools
import re
import sqlite3
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from importlib import resources
from pathlib import Path

_MIGRATION_FILE = re.compile(r"^(\d{4})_[a-z0-9_]+\.sql$")
_savepoint_ids = itertools.count(1)


class MigrationError(RuntimeError):
    """The database schema cannot be brought to the version this code expects."""


@dataclass(frozen=True, slots=True)
class Migration:
    version: int
    name: str
    sql: str


def connect(path: str | Path) -> sqlite3.Connection:
    """Open the database with the settings the rest of the code relies on.

    The connection runs in autocommit mode: transactions are opened only
    explicitly via :func:`transaction`, so atomicity boundaries stay visible.
    """
    conn = sqlite3.connect(path, autocommit=True)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 5000")
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA synchronous = NORMAL")
    if conn.execute("PRAGMA foreign_keys").fetchone()[0] != 1:
        conn.close()
        raise RuntimeError("SQLite build does not support foreign keys")
    return conn


@contextmanager
def transaction(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """Atomic block. Nested calls become SAVEPOINTs inside the outer transaction."""
    if conn.in_transaction:
        name = f"kalyta_sp_{next(_savepoint_ids)}"
        conn.execute(f"SAVEPOINT {name}")
        try:
            yield conn
        except BaseException:
            conn.execute(f"ROLLBACK TO {name}")
            conn.execute(f"RELEASE {name}")
            raise
        conn.execute(f"RELEASE {name}")
        return

    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
    except BaseException:
        # Some SQLite errors roll the transaction back by themselves.
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    conn.execute("COMMIT")


def bundled_migrations() -> list[Migration]:
    """Migrations shipped with the package, ordered by version."""
    found: list[Migration] = []
    for entry in (resources.files("kalyta") / "migrations").iterdir():
        match = _MIGRATION_FILE.match(entry.name)
        if match:
            found.append(
                Migration(int(match.group(1)), entry.name, entry.read_text(encoding="utf-8"))
            )
    return _validated(found)


def _validated(migrations: Iterable[Migration]) -> list[Migration]:
    ordered = sorted(migrations, key=lambda m: m.version)
    expected = list(range(1, len(ordered) + 1))
    actual = [m.version for m in ordered]
    if actual != expected:
        raise MigrationError(f"migration versions must be 1..N without gaps, got {actual}")
    return ordered


def schema_version(conn: sqlite3.Connection) -> int:
    return int(conn.execute("PRAGMA user_version").fetchone()[0])


def migrate(conn: sqlite3.Connection, migrations: Iterable[Migration] | None = None) -> int:
    """Apply pending migrations and return the resulting schema version.

    Each migration runs in one transaction together with the ``user_version``
    bump: it is applied completely or not at all. Migration files therefore
    must not contain their own BEGIN/COMMIT (trigger bodies BEGIN...END are fine).
    """
    ordered = bundled_migrations() if migrations is None else _validated(migrations)
    latest = ordered[-1].version if ordered else 0

    current = schema_version(conn)
    if current > latest:
        raise MigrationError(
            f"database schema version {current} is newer than this code supports ({latest})"
        )

    for migration in ordered:
        if migration.version <= current:
            continue
        conn.execute("BEGIN IMMEDIATE")
        try:
            # Another process may have applied it while we waited for the lock.
            if schema_version(conn) >= migration.version:
                conn.execute("COMMIT")
                continue
            conn.executescript(migration.sql)
            conn.execute(f"PRAGMA user_version = {migration.version:d}")
        except BaseException as exc:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            if isinstance(exc, sqlite3.Error):
                raise MigrationError(f"migration {migration.name} failed: {exc}") from exc
            raise
        conn.execute("COMMIT")
        current = migration.version

    return schema_version(conn)
