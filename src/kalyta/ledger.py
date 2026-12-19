"""Люди, фонди, операції та розподіли — з перевіркою інваріантів.

Гроші — цілі числа в копійках; витрата < 0, надходження > 0.
Головний інваріант: якщо операцію розподілено, сума частин дорівнює сумі операції.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Sequence
from dataclasses import dataclass
from enum import StrEnum

from kalyta.db import transaction


class LedgerError(ValueError):
    """Операцію відхилено, бо вона порушила б облікові правила."""


class FundKind(StrEnum):
    PERSONAL = "personal"  # вільні гроші власника
    TARGET = "target"  # цільові: «на ремонт», «на подарунок»
    ALLOWANCE = "allowance"  # кишенькові / на тиждень
    SAVINGS = "savings"
    EXTERNAL = "external"  # чужі гроші, які тимчасово тримаю


class AccountKind(StrEnum):
    BANK = "bank"
    CASH = "cash"


class AllocationState(StrEnum):
    UNALLOCATED = "unallocated"
    BALANCED = "balanced"
    UNBALANCED = "unbalanced"


@dataclass(frozen=True, slots=True)
class AllocationPart:
    amount: int
    fund_id: int
    beneficiary_id: int | None = None
    category_id: int | None = None
    purchase_id: int | None = None
    note: str | None = None


@dataclass(frozen=True, slots=True)
class AllocationStatus:
    amount: int
    allocated: int
    state: AllocationState

    @property
    def remaining(self) -> int:
        return self.amount - self.allocated


def _require_money(value: object, what: str) -> int:
    # bool — підклас int, але сумою бути не може; float у грошах заборонено.
    if type(value) is not int:
        raise LedgerError(f"{what} must be an integer number of minor units, got {value!r}")
    return value


def _require_name(value: str, what: str) -> str:
    cleaned = value.strip()
    if not cleaned:
        raise LedgerError(f"{what} must not be empty")
    return cleaned


def create_person(conn: sqlite3.Connection, name: str, *, is_self: bool = False) -> int:
    cur = conn.execute(
        "INSERT INTO person (name, is_self) VALUES (?, ?)",
        (_require_name(name, "person name"), int(is_self)),
    )
    return _rowid(cur)


def create_account(
    conn: sqlite3.Connection,
    name: str,
    kind: AccountKind,
    *,
    external_id: str | None = None,
    currency_code: int = 980,
) -> int:
    cur = conn.execute(
        "INSERT INTO account (name, kind, external_id, currency_code) VALUES (?, ?, ?, ?)",
        (_require_name(name, "account name"), AccountKind(kind).value, external_id, currency_code),
    )
    return _rowid(cur)


def create_fund(conn: sqlite3.Connection, name: str, owner_id: int, kind: FundKind) -> int:
    cleaned = _require_name(name, "fund name")
    with transaction(conn):
        clash = conn.execute(
            "SELECT 1 FROM fund WHERE name = ? AND status = 'open'", (cleaned,)
        ).fetchone()
        if clash:
            raise LedgerError(f"an open fund named {cleaned!r} already exists")
        cur = conn.execute(
            "INSERT INTO fund (name, owner_id, kind) VALUES (?, ?, ?)",
            (cleaned, owner_id, FundKind(kind).value),
        )
        return _rowid(cur)


def close_fund(conn: sqlite3.Connection, fund_id: int, *, at: int) -> None:
    """Закрити фонд. Залишок має бути нульовим: спершу перенести його кудись явно."""
    with transaction(conn):
        _require_open_fund(conn, fund_id)
        balance = fund_balance(conn, fund_id)
        if balance != 0:
            raise LedgerError(
                f"fund {fund_id} has non-zero balance {balance}; transfer it before closing"
            )
        conn.execute("UPDATE fund SET status = 'closed', closed_at = ? WHERE id = ?", (at, fund_id))


def create_category(conn: sqlite3.Connection, name: str) -> int:
    cur = conn.execute(
        "INSERT INTO category (name) VALUES (?)", (_require_name(name, "category name"),)
    )
    return _rowid(cur)


def create_purchase(conn: sqlite3.Connection, title: str, note: str | None = None) -> int:
    cur = conn.execute(
        "INSERT INTO purchase (title, note) VALUES (?, ?)",
        (_require_name(title, "purchase title"), note),
    )
    return _rowid(cur)


def add_manual_transaction(
    conn: sqlite3.Connection,
    account_id: int,
    *,
    time: int,
    amount: int,
    description: str = "",
    comment: str | None = None,
) -> int:
    """Операція, якої немає у виписці банку (готівка тощо)."""
    cur = conn.execute(
        "INSERT INTO txn (account_id, source, time, amount, description, comment)"
        " VALUES (?, 'manual', ?, ?, ?, ?)",
        (account_id, time, _require_money(amount, "amount"), description, comment),
    )
    return _rowid(cur)


def set_allocations(conn: sqlite3.Connection, txn_id: int, parts: Sequence[AllocationPart]) -> None:
    """Замінити розподіл операції цілком. Порожній список — зняти розподіл.

    Або всі частини записуються разом і сходяться з сумою операції,
    або нічого не змінюється.
    """
    with transaction(conn):
        row = conn.execute("SELECT amount FROM txn WHERE id = ?", (txn_id,)).fetchone()
        if row is None:
            raise LedgerError(f"transaction {txn_id} does not exist")
        total = int(row["amount"])

        if parts:
            _check_parts(total, parts)
            for fund_id in {p.fund_id for p in parts}:
                _require_open_fund(conn, fund_id)

        conn.execute("DELETE FROM allocation WHERE txn_id = ?", (txn_id,))
        conn.executemany(
            "INSERT INTO allocation"
            " (txn_id, amount, fund_id, beneficiary_id, category_id, purchase_id, note)"
            " VALUES (?, ?, ?, ?, ?, ?, ?)",
            [
                (
                    txn_id,
                    p.amount,
                    p.fund_id,
                    p.beneficiary_id,
                    p.category_id,
                    p.purchase_id,
                    p.note,
                )
                for p in parts
            ],
        )


def _check_parts(total: int, parts: Sequence[AllocationPart]) -> None:
    if total == 0:
        raise LedgerError("a zero-amount transaction cannot be allocated")
    for part in parts:
        amount = _require_money(part.amount, "allocation amount")
        if amount == 0:
            raise LedgerError("allocation amount must not be zero")
        if (amount > 0) != (total > 0):
            raise LedgerError(f"allocation {amount} has a different sign than transaction {total}")
    allocated = sum(p.amount for p in parts)
    if allocated != total:
        raise LedgerError(
            f"allocations sum to {allocated}, transaction amount is {total}"
            f" (difference {total - allocated})"
        )


def allocation_status(conn: sqlite3.Connection, txn_id: int) -> AllocationStatus:
    row = conn.execute(
        "SELECT amount, allocated, status FROM txn_allocation_status WHERE txn_id = ?",
        (txn_id,),
    ).fetchone()
    if row is None:
        raise LedgerError(f"transaction {txn_id} does not exist")
    return AllocationStatus(
        int(row["amount"]), int(row["allocated"]), AllocationState(row["status"])
    )


def fund_balance(conn: sqlite3.Connection, fund_id: int) -> int:
    row = conn.execute("SELECT balance FROM fund_balance WHERE fund_id = ?", (fund_id,)).fetchone()
    if row is None:
        raise LedgerError(f"fund {fund_id} does not exist")
    return int(row["balance"])


def transfer_between_funds(
    conn: sqlite3.Connection,
    from_fund_id: int,
    to_fund_id: int,
    amount: int,
    *,
    time: int,
    note: str | None = None,
) -> int:
    """Перенести гроші між фондами без руху на рахунку (покрити мінус, залишок тощо)."""
    if _require_money(amount, "transfer amount") <= 0:
        raise LedgerError("transfer amount must be positive")
    if from_fund_id == to_fund_id:
        raise LedgerError("cannot transfer a fund to itself")
    with transaction(conn):
        _require_open_fund(conn, from_fund_id)
        _require_open_fund(conn, to_fund_id)
        cur = conn.execute(
            "INSERT INTO fund_transfer (from_fund_id, to_fund_id, amount, time, note)"
            " VALUES (?, ?, ?, ?, ?)",
            (from_fund_id, to_fund_id, amount, time, note),
        )
        return _rowid(cur)


def _require_open_fund(conn: sqlite3.Connection, fund_id: int) -> None:
    row = conn.execute("SELECT status FROM fund WHERE id = ?", (fund_id,)).fetchone()
    if row is None:
        raise LedgerError(f"fund {fund_id} does not exist")
    if row["status"] != "open":
        raise LedgerError(f"fund {fund_id} is closed")


def _rowid(cur: sqlite3.Cursor) -> int:
    if cur.lastrowid is None:  # pragma: no cover — INSERT у rowid-таблицю завжди його дає
        raise RuntimeError("INSERT did not produce a row id")
    return cur.lastrowid
