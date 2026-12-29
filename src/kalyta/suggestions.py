"""Suggestions of the local model made ahead of time, so that they are there at once.

Every operation waiting for a decision is asked about once; again only when
what the question was made of has changed: the operation, its neighbours, the
funds, people or categories to choose from.
"""

from __future__ import annotations

import asyncio
import logging
import sqlite3
from collections.abc import Awaitable, Callable

from kalyta.bot import logic
from kalyta.llm import Suggestion, question, suggest
from kalyta.local_model import LocalModel, ModelAnswerError, ModelError

log = logging.getLogger(__name__)

CHECK_EVERY = 60.0
UNREACHABLE_PAUSE = 600.0  # the computer is off or the model does not load
AHEAD = 30  # the latest operations; the owner starts with either end of a short list


def cached(conn: sqlite3.Connection, llm: LocalModel, txn_id: int) -> Suggestion | None:
    """The answer to exactly the question that would be asked now."""
    row = conn.execute(
        "SELECT s.digest, s.fund_id, s.category, CASE WHEN f.is_settlement = 1 THEN p.name"
        "   ELSE f.name END AS fund FROM suggestion s"
        " LEFT JOIN fund f ON f.id = s.fund_id LEFT JOIN person p ON p.id = f.owner_id"
        " WHERE s.txn_id = ?",
        (txn_id,),
    ).fetchone()
    if row is None or row["digest"] != question(conn, txn_id).digest(llm.model):
        return None
    return Suggestion(row["fund_id"], row["fund"], row["category"])


async def ask(conn: sqlite3.Connection, llm: LocalModel, txn_id: int) -> Suggestion:
    """Ask now and keep the answer."""
    digest = question(conn, txn_id).digest(llm.model)
    found = await suggest(conn, llm, txn_id)
    conn.execute(
        "INSERT INTO suggestion (txn_id, digest, fund_id, category)"
        " SELECT id, ?, ?, ? FROM txn WHERE id = ?"  # it may be gone meanwhile
        " ON CONFLICT (txn_id) DO UPDATE SET digest = excluded.digest,"
        " fund_id = excluded.fund_id, category = excluded.category, created_at = unixepoch()",
        (digest, found.fund_id, found.category, txn_id),
    )
    return found


async def ask_ahead(conn: sqlite3.Connection, llm: LocalModel, failed: set[str]) -> None:
    """One round; ``failed`` are questions with no usable answer, not repeated."""
    ids, _ = logic.todo(conn, limit=10_000)
    for txn_id in reversed(ids[-AHEAD:]):
        if cached(conn, llm, txn_id) is not None:
            continue
        digest = question(conn, txn_id).digest(llm.model)
        if digest in failed:
            continue
        try:
            await ask(conn, llm, txn_id)
        except ModelAnswerError as exc:
            log.info("no suggestion for operation %d: %s", txn_id, exc)
            failed.add(digest)


async def suggestion_loop(
    conn: sqlite3.Connection,
    llm: LocalModel,
    *,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
) -> None:
    failed: set[str] = set()
    reachable = True
    while True:
        pause = CHECK_EVERY
        try:
            await ask_ahead(conn, llm, failed)
            reachable = True
        except ModelError as exc:
            if reachable:  # once, not every ten minutes while the computer is off
                log.info("suggestions wait for the model: %s", exc)
            reachable, pause = False, UNREACHABLE_PAUSE
        except Exception:  # only a convenience: it must not take the service down
            log.exception("suggestion loop error")
            pause = UNREACHABLE_PAUSE
        await sleep(pause)
