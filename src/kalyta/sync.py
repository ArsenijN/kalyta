"""Store monobank data locally: accounts, statement items, history import."""

from __future__ import annotations

import logging
import sqlite3
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from enum import StrEnum

from kalyta.db import transaction
from kalyta.mono import MonoAccount, MonoClient, StatementItem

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
    remote: MonoAccount
    created: bool


@dataclass(slots=True)
class ImportStats:
    requests: int = 0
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


def link_accounts(conn: sqlite3.Connection, remote: Iterable[MonoAccount]) -> list[LinkedAccount]:
    """Make sure every monobank account has a local row. Existing names are kept."""
    linked: list[LinkedAccount] = []
    with transaction(conn):
        for account in remote:
            row = conn.execute(
                "SELECT id, currency_code FROM account WHERE external_id = ?", (account.id,)
            ).fetchone()
            if row is not None:
                if row["currency_code"] != account.currency_code:
                    raise SyncError(f"account {row['id']} changed currency in monobank")
                linked.append(LinkedAccount(row["id"], account, created=False))
                continue
            name = _free_account_name(conn, account.display_name)
            cur = conn.execute(
                "INSERT INTO account (kind, external_id, name, currency_code)"
                " VALUES ('bank', ?, ?, ?)",
                (account.id, name, account.currency_code),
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
            f"SELECT id, account_id, {', '.join(_ITEM_COLUMNS)} FROM txn"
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
        if tuple(row[c] for c in _ITEM_COLUMNS) == values:
            return UpsertResult.UNCHANGED
        conn.execute(
            f"UPDATE txn SET {', '.join(f'{c} = ?' for c in _ITEM_COLUMNS)},"
            " updated_at = unixepoch() WHERE id = ?",
            (*values, row["id"]),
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
    async for page in client.statement_range(row["external_id"], from_, to):
        stats.requests += 1
        with transaction(conn):
            for item in page:
                stats.add(upsert_statement_item(conn, account_id, item))
        if on_page is not None:
            on_page(page, stats)
    return stats
