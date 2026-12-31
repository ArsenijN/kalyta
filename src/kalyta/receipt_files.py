"""The files receipts came as: photos, PDFs, XML, signed or not. Kept only if the
owner turned that on.

They lie in ``receipts/`` next to the database, each named by its contents, so the same
file is never there twice. One that no receipt needs goes to the trash and is removed
for good after ``TRASH`` seconds. A file the database does not know is left alone: the
database may have been restored from an older backup.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import sqlite3
import tempfile
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from kalyta import pdf, signed
from kalyta.db import transaction

log = logging.getLogger(__name__)

TRASH = 30 * 86400
SWEEP_EVERY = 6 * 3600
KEEP = "receipts.keep"
TIDY = "receipts.tidy"
EXACT = ("xml", "p7s")  # kinds with nothing to recognize or to look at


@dataclass(frozen=True, slots=True)
class Written:
    """A file on the disk the database does not know yet."""

    sha256: str
    kind: str
    size: int


@dataclass(frozen=True, slots=True)
class File:
    id: int
    sha256: str
    kind: str
    size: int
    deleted_at: int | None
    was: dict[str, Any]


# --- what the owner chose ------------------------------------------------------


def _on(conn: sqlite3.Connection, key: str) -> bool:
    return conn.execute("SELECT 1 FROM setting WHERE key = ?", (key,)).fetchone() is not None


def keeping(conn: sqlite3.Connection) -> bool:
    return _on(conn, KEEP)


def tidying(conn: sqlite3.Connection) -> bool:
    """Whether messages with files that are kept are removed from the chat."""
    return _on(conn, KEEP) and _on(conn, TIDY)


def choose(conn: sqlite3.Connection, key: str, on: bool) -> None:
    if on:
        conn.execute("INSERT OR IGNORE INTO setting (key, value) VALUES (?, '1')", (key,))
    else:
        conn.execute("DELETE FROM setting WHERE key = ?", (key,))


# --- the disk ------------------------------------------------------------------


def folder(conn: sqlite3.Connection) -> Path:
    database = next(r[2] for r in conn.execute("PRAGMA database_list") if r[1] == "main")
    if not database:
        raise OSError("a database in memory has no place for files")
    return Path(database).with_name("receipts")


def path(conn: sqlite3.Connection, file: File | Written) -> Path:
    return folder(conn) / f"{file.sha256}.{file.kind}"


def write(where: Path, data: bytes) -> Written:
    """Put it on the disk, whole or not at all; blocking."""
    written = Written(hashlib.sha256(data).hexdigest(), kind_of(data), len(data))
    target = where / f"{written.sha256}.{written.kind}"
    if target.exists() and target.stat().st_size == len(data):
        return written
    where.mkdir(mode=0o750, exist_ok=True)
    handle, name = tempfile.mkstemp(dir=where, prefix=".new-")
    try:
        with os.fdopen(handle, "wb") as out:
            out.write(data)
            out.flush()
            os.fsync(out.fileno())
        os.chmod(name, 0o640)
        os.replace(name, target)
    except BaseException:
        Path(name).unlink(missing_ok=True)
        raise
    return written


def kind_of(data: bytes) -> str:
    if data[:2] == b"\xff\xd8":
        return "jpg"
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "png"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "webp"
    if data[:4] == b"qoif":
        return "qoi"
    if data[4:8] == b"ftyp":
        return "avif" if data[8:12] in (b"avif", b"avis") else "heic"
    if pdf.is_pdf(data):
        return "pdf"
    if signed.is_signed(data):
        return "p7s"
    return "xml" if data.lstrip(b"\xef\xbb\xbf \t\r\n")[:1] == b"<" else "bin"


async def store(conn: sqlite3.Connection, data: bytes) -> Written | None:
    """Write it if files are kept; None when they are not, or when it did not work."""
    if not keeping(conn):
        return None
    try:
        return await asyncio.to_thread(write, folder(conn), data)
    except OSError as exc:
        log.warning("a receipt's file could not be kept: %s", exc)
        return None


# --- the records ---------------------------------------------------------------


def link(conn: sqlite3.Connection, written: Written, receipt_ids: Iterable[int]) -> bool:
    """The file belongs to these receipts, even if it was in the trash."""
    if not path(conn, written).exists():
        return False
    with transaction(conn):
        file_id = conn.execute(
            "INSERT INTO receipt_file (sha256, kind, size) VALUES (?, ?, ?)"
            " ON CONFLICT (sha256) DO UPDATE SET deleted_at = NULL, was = NULL RETURNING id",
            (written.sha256, written.kind, written.size),
        ).fetchone()[0]
        for receipt_id in receipt_ids:
            _link(conn, receipt_id, file_id)
    return True


def _link(conn: sqlite3.Connection, receipt_id: int, file_id: int) -> None:
    conn.execute(
        "INSERT OR IGNORE INTO receipt_file_of (receipt_id, file_id) VALUES (?, ?)",
        (receipt_id, file_id),
    )


def _file(row: sqlite3.Row) -> File:
    was = json.loads(row["was"]) if row["was"] else {}
    return File(row["id"], row["sha256"], row["kind"], row["size"], row["deleted_at"], was)


def load(conn: sqlite3.Connection, file_id: int) -> File | None:
    row = conn.execute("SELECT * FROM receipt_file WHERE id = ?", (file_id,)).fetchone()
    return None if row is None else _file(row)


def of_receipt(conn: sqlite3.Connection, receipt_id: int) -> list[File]:
    rows = conn.execute(
        "SELECT f.* FROM receipt_file f JOIN receipt_file_of o ON o.file_id = f.id"
        " WHERE o.receipt_id = ? ORDER BY f.id DESC",
        (receipt_id,),
    )
    return [_file(r) for r in rows]


def receipts_of(conn: sqlite3.Connection, file_id: int) -> list[int]:
    rows = conn.execute(
        "SELECT receipt_id FROM receipt_file_of WHERE file_id = ? ORDER BY receipt_id", (file_id,)
    )
    return [r[0] for r in rows]


def trash(conn: sqlite3.Connection) -> list[File]:
    """Thrown away, the latest first."""
    rows = conn.execute(
        "SELECT * FROM receipt_file WHERE deleted_at IS NOT NULL ORDER BY deleted_at DESC, id DESC"
    )
    return [_file(r) for r in rows]


def usage(conn: sqlite3.Connection) -> tuple[int, int]:
    """How many files there are and their size, with those in the trash."""
    row = conn.execute("SELECT count(*), coalesce(sum(size), 0) FROM receipt_file").fetchone()
    return int(row[0]), int(row[1])


def throw(conn: sqlite3.Connection, file_id: int, was: dict[str, Any]) -> None:
    """To the trash; ``was`` tells what to put back."""
    with transaction(conn):
        conn.execute("DELETE FROM receipt_file_of WHERE file_id = ?", (file_id,))
        conn.execute(
            "UPDATE receipt_file SET deleted_at = unixepoch(), was = ? WHERE id = ?",
            (json.dumps(was, ensure_ascii=False), file_id),
        )


def take_back(conn: sqlite3.Connection, file_id: int, receipt_ids: Iterable[int]) -> None:
    with transaction(conn):
        conn.execute(
            "UPDATE receipt_file SET deleted_at = NULL, was = NULL WHERE id = ?", (file_id,)
        )
        for receipt_id in receipt_ids:
            _link(conn, receipt_id, file_id)


def move(conn: sqlite3.Connection, receipt_id: int, into: int) -> None:
    """Another record of the same receipt takes its files over."""
    conn.execute(
        "INSERT OR IGNORE INTO receipt_file_of (receipt_id, file_id)"
        " SELECT ?, file_id FROM receipt_file_of WHERE receipt_id = ?",
        (into, receipt_id),
    )


def purge(conn: sqlite3.Connection, files: Iterable[File]) -> None:
    """For good. The record goes first: a file left over does no harm, a lost one does."""
    for file in files:
        gone = conn.execute(
            "DELETE FROM receipt_file WHERE id = ? AND deleted_at IS NOT NULL", (file.id,)
        )
        if gone.rowcount:
            try:
                path(conn, file).unlink(missing_ok=True)
            except OSError as exc:
                log.warning("a receipt's file could not be removed: %s", exc)


def sweep(conn: sqlite3.Connection, *, now: int) -> None:
    """Remove what has been in the trash long enough."""
    # A payment deleted together with its receipt leaves the file to nobody.
    conn.execute(
        "UPDATE receipt_file SET deleted_at = ? WHERE deleted_at IS NULL"
        " AND NOT EXISTS (SELECT 1 FROM receipt_file_of o WHERE o.file_id = receipt_file.id)",
        (now,),
    )
    purge(conn, [f for f in trash(conn) if (f.deleted_at or now) <= now - TRASH])


async def sweep_loop(conn: sqlite3.Connection) -> None:
    while True:
        now = int(conn.execute("SELECT unixepoch()").fetchone()[0])
        try:
            sweep(conn, now=now)
        except (OSError, sqlite3.Error):
            log.exception("the trash of receipts could not be emptied")
        await asyncio.sleep(SWEEP_EVERY)
