"""Підключення до SQLite, явні транзакції та міграції схеми."""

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
    """Схема БД не може бути приведена до версії, яку очікує код."""


@dataclass(frozen=True, slots=True)
class Migration:
    version: int
    name: str
    sql: str


def connect(path: str | Path) -> sqlite3.Connection:
    """Відкрити БД з налаштуваннями, на які розраховує решта коду.

    З'єднання працює в режимі autocommit: транзакції відкриваються лише явно
    через :func:`transaction`, щоб межі атомарності були видні в коді.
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
    """Атомарний блок. Вкладені виклики стають SAVEPOINT усередині зовнішньої транзакції."""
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
        # Деякі помилки SQLite самі відкочують транзакцію.
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    conn.execute("COMMIT")


def bundled_migrations() -> list[Migration]:
    """Міграції, що постачаються з пакетом, упорядковані за версією."""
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
    """Застосувати відсутні міграції; повертає підсумкову версію схеми.

    Кожна міграція — окрема транзакція разом зі зміною ``user_version``:
    або застосована повністю, або не застосована зовсім. Тому файли міграцій
    не містять власних BEGIN/COMMIT (тіла тригерів BEGIN…END — можна).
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
            # Інший процес міг застосувати міграцію, поки ми чекали на блокування.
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
