"""Importing old history in the background of the service.

monobank allows one request a minute, so a year of several accounts takes
hours: the work is a queue in the database (``import_task``), done one month
of one account at a time. It goes from the known history backwards, so what
is imported always has no holes and the balances stay right at every step,
whether it is stopped, fails or the service restarts.
"""

from __future__ import annotations

import asyncio
import logging
import sqlite3
from collections.abc import Awaitable, Callable, Collection
from dataclasses import dataclass

from kalyta.db import transaction
from kalyta.ledger import LedgerError
from kalyta.mono import MonoClient, MonoError
from kalyta.mono.client import MAX_STATEMENT_WINDOW, MonoAuthError, MonoResponseError
from kalyta.sync import SyncError, UpsertResult, import_history

log = logging.getLogger(__name__)

RETRY_PAUSE = 60.0
MAX_FAILURES = 5  # in a row, each already retried by the client
JAR_FAILURES = 2  # enough when the jar is known to be empty before that


@dataclass(frozen=True, slots=True)
class HistoryAccount:
    id: int
    name: str
    known_from: int | None  # history is imported from here on
    operations: int


@dataclass(frozen=True, slots=True)
class ImportTask:
    id: int
    account_id: int
    account: str
    since: int
    started_from: int
    done_to: int
    operations: int
    status: str
    error: str | None

    @property
    def requests_left(self) -> int:
        return requests_needed(self.since, self.done_to) if self.status == "queued" else 0


class NothingToImportError(LedgerError):
    """Everything asked for is already here."""


class ImportRunningError(LedgerError):
    """One import at a time."""


def requests_needed(since: int, until: int) -> int:
    """At least this many (a month with over 500 operations takes more)."""
    return max(0, -(-(until - since) // MAX_STATEMENT_WINDOW))


def accounts(conn: sqlite3.Connection) -> list[HistoryAccount]:
    return [
        HistoryAccount(r["id"], r["name"], r["known_from"], r["operations"])
        for r in conn.execute(
            "SELECT a.id, a.name, count(t.id) AS operations,"
            " nullif(min(coalesce(min(t.time), 1 << 62),"
            "   coalesce((SELECT min(done_to) FROM import_task WHERE account_id = a.id), 1 << 62)),"
            "   1 << 62) AS known_from"
            " FROM account a LEFT JOIN txn t ON t.account_id = a.id AND t.source = 'mono'"
            " WHERE a.kind = 'bank' AND a.external_id IS NOT NULL GROUP BY a.id ORDER BY a.id"
        )
    ]


def start(
    conn: sqlite3.Connection, since: int, *, now: int, only: Collection[int] | None = None
) -> int:
    """Queue history from ``since`` for all accounts (or ``only`` these); returns how many."""
    with transaction(conn):
        if conn.execute("SELECT 1 FROM import_task WHERE status = 'queued'").fetchone():
            raise ImportRunningError("an import is already running")
        batch = conn.execute("SELECT coalesce(max(batch), 0) + 1 FROM import_task").fetchone()[0]
        count = 0
        for account in accounts(conn):
            known = now if account.known_from is None else min(account.known_from, now)
            if (only is not None and account.id not in only) or known <= since:
                continue
            conn.execute(
                "INSERT INTO import_task (batch, account_id, since, started_from, done_to)"
                " VALUES (?, ?, ?, ?, ?)",
                (batch, account.id, since, known, known),
            )
            count += 1
        if not count:
            raise NothingToImportError("history from this date is already imported")
    return count


def stop(conn: sqlite3.Connection) -> int:
    """What is already imported stays."""
    return conn.execute(
        "UPDATE import_task SET status = 'stopped' WHERE status = 'queued'"
    ).rowcount


def latest(conn: sqlite3.Connection) -> list[ImportTask]:
    """The tasks of the last import, running or finished."""
    return [
        ImportTask(**dict(r))
        for r in conn.execute(
            "SELECT t.id, t.account_id, a.name AS account, t.since, t.started_from, t.done_to,"
            " t.operations, t.status, t.error"
            " FROM import_task t JOIN account a ON a.id = t.account_id"
            " WHERE t.batch = (SELECT max(batch) FROM import_task) ORDER BY t.id"
        )
    ]


def _next(conn: sqlite3.Connection) -> sqlite3.Row | None:
    # The account that is behind goes first, so that both sides of transfers
    # between own accounts arrive close to each other and get paired.
    row: sqlite3.Row | None = conn.execute(
        "SELECT id, account_id, since, done_to FROM import_task WHERE status = 'queued'"
        " ORDER BY done_to DESC, id LIMIT 1"
    ).fetchone()
    return row


async def import_step(conn: sqlite3.Connection, client: MonoClient) -> bool:
    """Import one month of one account; False when the queue is empty."""
    task = _next(conn)
    if task is None:
        return False
    from_ = max(task["since"], task["done_to"] - MAX_STATEMENT_WINDOW)
    stats = await import_history(conn, client, task["account_id"], from_, task["done_to"])
    conn.execute(
        "UPDATE import_task SET done_to = ?, operations = operations + ?, error = NULL,"
        " status = CASE WHEN status = 'queued' AND ? <= since THEN 'done' ELSE status END"
        " WHERE id = ?",
        (from_, stats.counts[UpsertResult.INSERTED], from_, task["id"]),
    )
    return True


def _before_history(exc: MonoResponseError) -> bool:
    """monobank's answer about a time before the account or jar was opened:
    400 "Value field 'to' out of bounds"."""
    return exc.status == 400 and "'to' out of bounds" in exc.reason


def _whole_jar_known(conn: sqlite3.Connection, account_id: int) -> bool:
    """Whether the account is a jar that was empty before its first known operation."""
    row = conn.execute(
        "SELECT 1 FROM account a JOIN opening_balance o ON o.account_id = a.id"
        " WHERE a.id = ? AND a.is_jar = 1 AND o.source = 'statement' AND o.amount = 0",
        (account_id,),
    ).fetchone()
    return row is not None


def _refused(conn: sqlite3.Connection, task: sqlite3.Row, exc: MonoResponseError) -> None:
    """The account's older history is not to be had: the end of a jar's, or a failure."""
    said = f"{exc.status}: {exc.reason}"
    note = None
    if _whole_jar_known(conn, task["account_id"]):
        note = "це вся історія: раніше на банці нічого не було"
    elif _before_history(exc):
        note = "раніших операцій monobank не має"
    if note is not None:
        log.info("history import of account %d ends here: %s", task["account_id"], said)
        conn.execute(
            "UPDATE import_task SET status = 'done', error = ? WHERE id = ? AND status = 'queued'",
            (note, task["id"]),
        )
    else:
        _fail(conn, f"monobank відповів помилкою {said}", task["id"])


def _fail(conn: sqlite3.Connection, error: str, task_id: int | None = None) -> None:
    conn.execute(
        "UPDATE import_task SET status = 'failed', error = ?"
        " WHERE status = 'queued' AND id = coalesce(?, id)",
        (error, task_id),
    )


async def import_loop(
    conn: sqlite3.Connection,
    make_client: Callable[[], MonoClient],
    wake: asyncio.Event,
    on_finished: Callable[[], Awaitable[None]],
    *,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
) -> None:
    """Work the queue off whenever there is one; ``wake`` says that there is."""
    while True:
        if _next(conn) is not None:
            async with make_client() as client:
                await _drain(conn, client, sleep)
            await on_finished()
        await wake.wait()
        wake.clear()


async def _drain(
    conn: sqlite3.Connection, client: MonoClient, sleep: Callable[[float], Awaitable[None]]
) -> None:
    failures = 0
    while (task := _next(conn)) is not None:
        try:
            await import_step(conn, client)
            failures = 0
        except MonoAuthError as exc:
            log.error("history import stopped: %s", exc)
            _fail(conn, "monobank не прийняв токен")
        except SyncError as exc:
            log.error("history import of account %d failed: %s", task["account_id"], exc)
            _fail(conn, "дані не збігаються з monobank", task["id"])
        except MonoResponseError as exc:
            failures += 1
            log.warning("history import of account %d: %s", task["account_id"], exc)
            enough = JAR_FAILURES if _whole_jar_known(conn, task["account_id"]) else MAX_FAILURES
            if exc.status < 500 or failures >= enough:  # 4xx: asking again changes nothing
                _refused(conn, task, exc)
                failures = 0
            else:
                await sleep(RETRY_PAUSE)
        except MonoError as exc:
            failures += 1
            log.warning("history import of account %d: %s", task["account_id"], exc)
            if failures >= MAX_FAILURES:
                _fail(conn, "monobank не відповідає як слід", task["id"])
                failures = 0
            else:
                await sleep(RETRY_PAUSE)
        except Exception:
            # The task is in the database: letting this through would crash the
            # service again after every restart.
            log.exception("history import of account %d failed", task["account_id"])
            _fail(conn, "внутрішня помилка, див. журнал сервісу", task["id"])
