"""Store monobank data locally: accounts, statement items, history import."""

from __future__ import annotations

import logging
import sqlite3
import time
from collections import Counter
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from enum import StrEnum

from kalyta.db import transaction
from kalyta.mono import MonoAccount, MonoClient, MonoJar, StatementItem
from kalyta.transfers import process_own_transfers

log = logging.getLogger(__name__)

_ITEM_COLUMNS = (
    "time",
    "description",
    "mcc",
    "original_mcc",
    "hold",
    "amount",
    "operation_amount",
    "currency_code",
    "commission_rate",
    "cashback_amount",
    "balance",
    "comment",
    "receipt_id",
    "invoice_id",
    "counter_edrpou",
    "counter_iban",
    "counter_name",
)


class SyncError(RuntimeError):
    """Local data contradicts what monobank reports."""


class UpsertResult(StrEnum):
    INSERTED = "inserted"
    UPDATED = "updated"
    UNCHANGED = "unchanged"


@dataclass(frozen=True, slots=True)
class LinkedAccount:
    local_id: int
    remote: MonoAccount | MonoJar
    created: bool


@dataclass(slots=True)
class ImportStats:
    requests: int = 0
    linked: int = 0
    allocated: int = 0
    balance_gaps: int = 0
    cancelled: int = 0  # holds that vanished from the statement
    counts: dict[UpsertResult, int] = field(default_factory=lambda: dict.fromkeys(UpsertResult, 0))

    def add(self, result: UpsertResult) -> None:
        self.counts[result] += 1


def _item_values(item: StatementItem) -> tuple[object, ...]:
    return (
        item.time,
        item.description,
        item.mcc,
        item.original_mcc,
        int(item.hold),
        item.amount,
        item.operation_amount,
        item.currency_code,
        item.commission_rate,
        item.cashback_amount,
        item.balance,
        item.comment,
        item.receipt_id,
        item.invoice_id,
        item.counter_edrpou,
        item.counter_iban,
        item.counter_name,
    )


def link_accounts(
    conn: sqlite3.Connection, remote: Iterable[MonoAccount | MonoJar]
) -> list[LinkedAccount]:
    """Make sure every monobank account and jar has a local row. Existing names are kept."""
    linked: list[LinkedAccount] = []
    with transaction(conn):
        for account in remote:
            is_jar = isinstance(account, MonoJar)
            row = conn.execute(
                "SELECT id, currency_code, is_jar FROM account WHERE external_id = ?",
                (account.id,),
            ).fetchone()
            if row is not None:
                if row["currency_code"] != account.currency_code:
                    raise SyncError(f"account {row['id']} changed currency in monobank")
                if bool(row["is_jar"]) != is_jar:
                    raise SyncError(f"account {row['id']} changed between card and jar")
                linked.append(LinkedAccount(row["id"], account, created=False))
                continue
            name = _free_account_name(conn, account.display_name)
            cur = conn.execute(
                "INSERT INTO account (kind, external_id, name, currency_code, is_jar)"
                " VALUES ('bank', ?, ?, ?, ?)",
                (account.id, name, account.currency_code, int(is_jar)),
            )
            assert cur.lastrowid is not None
            linked.append(LinkedAccount(cur.lastrowid, account, created=True))
    return linked


def _free_account_name(conn: sqlite3.Connection, base: str) -> str:
    name, n = base, 2
    while conn.execute("SELECT 1 FROM account WHERE name = ?", (name,)).fetchone():
        name, n = f"{base} ({n})", n + 1
    return name


def upsert_statement_item(
    conn: sqlite3.Connection, account_id: int, item: StatementItem
) -> UpsertResult:
    """Insert a monobank operation, or refresh it if the bank changed it (e.g. a hold).

    Idempotent by the operation id, so webhook retries and overlapping
    imports never create duplicates.
    """
    values = _item_values(item)
    with transaction(conn):
        row = conn.execute(
            f"SELECT id, account_id, cancelled_at, {', '.join(_ITEM_COLUMNS)} FROM txn"
            " WHERE source = 'mono' AND external_id = ?",
            (item.id,),
        ).fetchone()
        if row is None:
            conn.execute(
                f"INSERT INTO txn (account_id, source, external_id, {', '.join(_ITEM_COLUMNS)})"
                f" VALUES (?, 'mono', ?, {', '.join('?' * len(_ITEM_COLUMNS))})",
                (account_id, item.id, *values),
            )
            return UpsertResult.INSERTED
        if row["account_id"] != account_id:
            raise SyncError(f"operation {row['id']} already belongs to another account")
        cancelled = row["cancelled_at"] is not None
        if tuple(row[c] for c in _ITEM_COLUMNS) == values and not cancelled:
            return UpsertResult.UNCHANGED
        # An allocated operation whose amount changed (a hold settling) needs a
        # new decision: announce it again.
        conn.execute(
            f"UPDATE txn SET {', '.join(f'{c} = ?' for c in _ITEM_COLUMNS)},"
            " notified_at = CASE WHEN amount <> ? AND EXISTS"
            "   (SELECT 1 FROM allocation WHERE txn_id = txn.id) THEN NULL ELSE notified_at END,"
            " cancelled_at = NULL,"  # back in the statement after all
            " updated_at = unixepoch() WHERE id = ?",
            (*values, item.amount, row["id"]),
        )
        return UpsertResult.UPDATED


async def import_history(
    conn: sqlite3.Connection,
    client: MonoClient,
    account_id: int,
    from_: int,
    to: int,
    *,
    on_page: Callable[[list[StatementItem], ImportStats], None] | None = None,
) -> ImportStats:
    """Import statements for [from_, to]. Safe to re-run: every page is idempotent."""
    row = conn.execute(
        "SELECT external_id FROM account WHERE id = ? AND kind = 'bank'", (account_id,)
    ).fetchone()
    if row is None or row["external_id"] is None:
        raise SyncError(f"account {account_id} is not a linked monobank account")

    stats = ImportStats()
    seen: set[str] = set()
    async for page in client.statement_range(row["external_id"], from_, to):
        stats.requests += 1
        with transaction(conn):
            for item in page:
                stats.add(upsert_statement_item(conn, account_id, item))
                seen.add(item.id)
        if on_page is not None:
            on_page(page, stats)
    stats.cancelled = cancel_vanished_holds(conn, account_id, seen, from_, to)
    stats.linked, stats.allocated = process_own_transfers(conn)
    stats.balance_gaps = refresh_opening_balance(conn, account_id)
    if stats.balance_gaps:
        log.warning(
            "account %d: balance chain broken in %d place(s) - operations may be missing",
            account_id,
            stats.balance_gaps,
        )
    return stats


def cancel_vanished_holds(
    conn: sqlite3.Connection, account_id: int, seen: set[str], from_: int, to: int
) -> int:
    """Mark holds of [from_, to] that the statement no longer has as cancelled.

    A hold the bank drops (an order cancelled before it was booked, a declined
    attempt) disappears from the statement instead of turning into a refund.
    Its allocations are removed so it stops counting; if it had already been
    announced, it is announced again as cancelled. Returns how many there were.
    """
    with transaction(conn):
        rows = conn.execute(
            "SELECT id, external_id, notified_at FROM txn"
            " WHERE account_id = ? AND source = 'mono' AND hold = 1 AND cancelled_at IS NULL"
            "   AND time BETWEEN ? AND ?",
            (account_id, from_, to),
        ).fetchall()
        gone = [r for r in rows if r["external_id"] not in seen]
        for r in gone:
            conn.execute("DELETE FROM allocation WHERE txn_id = ?", (r["id"],))
            conn.execute(
                "UPDATE txn SET cancelled_at = unixepoch(), updated_at = unixepoch(),"
                " notified_at = CASE WHEN notified_at IS NULL THEN unixepoch() ELSE NULL END"
                " WHERE id = ?",
                (r["id"],),
            )
    if gone:
        log.info("account %d: %d hold(s) vanished from the statement", account_id, len(gone))
    return len(gone)


# How far back every reconciliation looks, so late changes (holds settling,
# webhook deliveries lost while the server was down) are picked up.
RECONCILE_OVERLAP = 3 * 24 * 3600


def reconcile_start(conn: sqlite3.Connection, account_id: int, now: int) -> int:
    """Where the next reconciliation of an account starts.

    The last ``RECONCILE_OVERLAP`` seconds always, and further back if the
    previous successful run was longer ago than that (server was off).
    """
    row = conn.execute(
        "SELECT reconciled_to FROM sync_state WHERE account_id = ?", (account_id,)
    ).fetchone()
    start = now - RECONCILE_OVERLAP
    if row is not None:
        start = min(start, int(row["reconciled_to"]) - RECONCILE_OVERLAP)
    return start


async def reconcile(
    conn: sqlite3.Connection, client: MonoClient, *, now: int
) -> dict[int, ImportStats]:
    """Re-read recent statements of every linked bank account. Idempotent."""
    accounts = [
        r["id"]
        for r in conn.execute(
            "SELECT id FROM account WHERE kind = 'bank' AND external_id IS NOT NULL ORDER BY id"
        )
    ]
    results: dict[int, ImportStats] = {}
    for account_id in accounts:
        start = reconcile_start(conn, account_id, now)
        results[account_id] = await import_history(conn, client, account_id, start, now)
        with transaction(conn):
            conn.execute(
                "INSERT INTO sync_state (account_id, reconciled_to) VALUES (?, ?)"
                " ON CONFLICT (account_id) DO UPDATE"
                " SET reconciled_to = excluded.reconciled_to, reconciled_at = unixepoch()",
                (account_id, now),
            )
        stats = results[account_id]
        log.info(
            "reconciled account %d: %d new, %d updated, %d cancelled",
            account_id,
            stats.counts[UpsertResult.INSERTED],
            stats.counts[UpsertResult.UPDATED],
            stats.cancelled,
        )
    return results


async def ensure_webhook(client: MonoClient, url: str) -> bool:
    """Register the webhook again if monobank no longer has it; True if it had to.

    After three failed deliveries in a row monobank drops the webhook without
    telling anyone, and new operations then arrive only with reconciliation.
    """
    if (await client.client_info()).webhook_url == url:
        return False
    await client.set_webhook(url)
    return True


def refresh_opening_balance(conn: sqlite3.Connection, account_id: int) -> int:
    """Derive the account's opening balance from the imported operations.

    Every monobank operation carries the balance after it. Operations booked in
    the same second come in no reliable order, so each such group is treated as
    a whole: after the group the balance is ``opening + running sum``, and one
    of the group's operations (the last one) reports exactly that.

    The opening balance is the value most groups agree on. Returns how many
    groups disagree with it, i.e. places where operations seem to be missing.
    """
    rows = conn.execute(
        "SELECT time, amount, balance FROM txn"
        " WHERE account_id = ? AND source = 'mono' AND balance IS NOT NULL"
        "   AND cancelled_at IS NULL ORDER BY time",
        (account_id,),
    ).fetchall()
    if not rows:
        return 0

    groups: list[list[sqlite3.Row]] = []
    for row in rows:
        if groups and groups[-1][0]["time"] == row["time"]:
            groups[-1].append(row)
        else:
            groups.append([row])

    votes: Counter[int] = Counter()
    candidates: list[set[int]] = []
    running = 0
    for group in groups:
        running += sum(int(r["amount"]) for r in group)
        options = {int(r["balance"]) - running for r in group}
        candidates.append(options)
        votes.update(options)
    opening, _ = votes.most_common(1)[0]
    gaps = sum(1 for options in candidates if opening not in options)

    with transaction(conn):
        conn.execute(
            "INSERT INTO opening_balance (account_id, at, amount, source)"
            " VALUES (?, ?, ?, 'statement')"
            " ON CONFLICT (account_id) DO UPDATE SET at = excluded.at, amount = excluded.amount,"
            " source = 'statement', updated_at = unixepoch()",
            (account_id, int(rows[0]["time"]) - 1, opening),
        )
    return gaps


def snapshot_opening_balances(
    conn: sqlite3.Connection, linked: Iterable[LinkedAccount], *, now: int | None = None
) -> None:
    """Record the current balance of accounts that have no imported operations yet.

    Once operations arrive, :func:`refresh_opening_balance` replaces the snapshot.
    """
    at = int(time.time()) if now is None else now
    with transaction(conn):
        for link in linked:
            has_ops = conn.execute(
                "SELECT 1 FROM txn WHERE account_id = ? AND source = 'mono' LIMIT 1",
                (link.local_id,),
            ).fetchone()
            if has_ops:
                continue
            conn.execute(
                "INSERT INTO opening_balance (account_id, at, amount, source)"
                " VALUES (?, ?, ?, 'client_info')"
                " ON CONFLICT (account_id) DO UPDATE SET at = excluded.at,"
                " amount = excluded.amount, source = 'client_info', updated_at = unixepoch()"
                " WHERE opening_balance.source = 'client_info'",
                (link.local_id, at, link.remote.own_balance),
            )


def refresh_all_opening_balances(conn: sqlite3.Connection) -> dict[int, int]:
    """Recompute opening balances of every account with operations (local, no API calls)."""
    ids = [r[0] for r in conn.execute("SELECT DISTINCT account_id FROM txn WHERE source = 'mono'")]
    return {account_id: refresh_opening_balance(conn, account_id) for account_id in ids}
