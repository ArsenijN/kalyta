"""People, funds, transactions and allocations, with their invariants enforced.

Money is an integer number of minor units (kopiyky); spending < 0, income > 0.
Core invariant: if a transaction is allocated, its parts sum to its amount.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Sequence
from dataclasses import dataclass, replace
from enum import StrEnum

from kalyta.db import transaction

# Funds hold a single currency for now (ISO 4217 numeric code for UAH).
FUND_CURRENCY = 980


class LedgerError(ValueError):
    """The operation was rejected because it would break accounting rules."""


class FundKind(StrEnum):
    PERSONAL = "personal"  # owner's free money
    TARGET = "target"  # earmarked: "for repairs", "for a gift"
    ALLOWANCE = "allowance"  # pocket money / weekly
    SAVINGS = "savings"
    EXTERNAL = "external"  # someone else's money held temporarily


class AccountKind(StrEnum):
    BANK = "bank"
    CASH = "cash"


class AllocationState(StrEnum):
    UNALLOCATED = "unallocated"
    BALANCED = "balanced"
    UNBALANCED = "unbalanced"
    CANCELLED = "cancelled"  # a hold the bank dropped; never allocated


class CategoryKind(StrEnum):
    EXPENSE = "expense"
    INCOME = "income"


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
    # bool is an int subclass but never an amount; floats are banned for money.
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


def create_fund(
    conn: sqlite3.Connection,
    name: str,
    owner_id: int,
    kind: FundKind,
    *,
    emergency: bool = False,
) -> int:
    cleaned = _require_name(name, "fund name")
    with transaction(conn):
        clash = conn.execute(
            "SELECT 1 FROM fund WHERE name = ? AND status = 'open'", (cleaned,)
        ).fetchone()
        if clash:
            raise LedgerError(f"an open fund named {cleaned!r} already exists")
        cur = conn.execute(
            "INSERT INTO fund (name, owner_id, kind, is_emergency) VALUES (?, ?, ?, ?)",
            (cleaned, owner_id, FundKind(kind).value, int(emergency)),
        )
        return _rowid(cur)


def close_fund(conn: sqlite3.Connection, fund_id: int, *, at: int) -> None:
    """Close a fund. Its balance must be zero: transfer any remainder explicitly first."""
    with transaction(conn):
        _require_open_fund(conn, fund_id)
        balance = fund_balance(conn, fund_id)
        if balance != 0:
            raise LedgerError(
                f"fund {fund_id} has non-zero balance {balance}; transfer it before closing"
            )
        conn.execute("UPDATE fund SET status = 'closed', closed_at = ? WHERE id = ?", (at, fund_id))


def create_category(
    conn: sqlite3.Connection,
    name: str,
    kind: CategoryKind = CategoryKind.EXPENSE,
    *,
    counted: bool = False,
) -> int:
    cur = conn.execute(
        "INSERT INTO category (name, kind, counted) VALUES (?, ?, ?)",
        (_require_name(name, "category name"), CategoryKind(kind).value, int(counted)),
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
    """A transaction absent from the bank statement (cash etc.)."""
    cur = conn.execute(
        "INSERT INTO txn (account_id, source, time, amount, description, comment)"
        " VALUES (?, 'manual', ?, ?, ?, ?)",
        (account_id, time, _require_money(amount, "amount"), description, comment),
    )
    return _rowid(cur)


def set_allocations(conn: sqlite3.Connection, txn_id: int, parts: Sequence[AllocationPart]) -> None:
    """Replace a transaction's allocation as a whole; an empty list clears it.

    Either all parts are written together and sum to the transaction amount,
    or nothing changes. A note written beforehand (``save_draft_note``) goes to
    a part that has none, the owner's rather than a settlement's.
    """
    with transaction(conn):
        row = conn.execute(
            "SELECT t.amount, t.cancelled_at, t.draft_note, a.currency_code FROM txn AS t"
            " JOIN account AS a ON a.id = t.account_id WHERE t.id = ?",
            (txn_id,),
        ).fetchone()
        if row is None:
            raise LedgerError(f"transaction {txn_id} does not exist")
        total = int(row["amount"])

        if parts:
            if row["cancelled_at"] is not None:
                raise LedgerError(f"transaction {txn_id} was cancelled by the bank")
            if row["currency_code"] != FUND_CURRENCY:
                # Mixing currencies in a fund would silently corrupt balances.
                raise LedgerError(
                    f"transactions on a {row['currency_code']} account cannot be allocated yet;"
                    f" funds are in {FUND_CURRENCY}"
                )
            _check_parts(total, parts)
            for fund_id in {p.fund_id for p in parts}:
                _require_open_fund(conn, fund_id)
            if row["draft_note"] is not None:
                parts = _with_note(conn, parts, row["draft_note"])
                conn.execute("UPDATE txn SET draft_note = NULL WHERE id = ?", (txn_id,))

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


def _with_note(
    conn: sqlite3.Connection, parts: Sequence[AllocationPart], note: str
) -> list[AllocationPart]:
    result = list(parts)
    free = [i for i, p in enumerate(result) if not p.note]
    if free:
        settlement = {r[0] for r in conn.execute("SELECT id FROM fund WHERE is_settlement = 1")}
        target = min(free, key=lambda i: result[i].fund_id in settlement)
        result[target] = replace(result[target], note=note)
    return result


def save_draft_note(conn: sqlite3.Connection, txn_id: int, note: str | None) -> None:
    """Keep a note for a transaction that is not allocated yet."""
    conn.execute("UPDATE txn SET draft_note = ? WHERE id = ?", (note or None, txn_id))


def set_note(
    conn: sqlite3.Connection, txn_id: int, note: str | None, *, part: int | None = None
) -> None:
    """Change the note of ``part``, or of a transaction allocated as one part."""
    with transaction(conn):
        ids = [
            r[0]
            for r in conn.execute(
                "SELECT id FROM allocation WHERE txn_id = ? AND id = coalesce(?, id)",
                (txn_id, part),
            )
        ]
        if len(ids) != 1:
            raise LedgerError(f"transaction {txn_id} has {len(ids)} parts, not one")
        conn.execute("UPDATE allocation SET note = ? WHERE id = ?", (note, ids[0]))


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
    """Move money between funds without an account movement (cover a deficit etc.)."""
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
    if cur.lastrowid is None:  # pragma: no cover - rowid tables always set it
        raise RuntimeError("INSERT did not produce a row id")
    return cur.lastrowid


PERSONAL_FUND_NAME = "Особисті"


def self_person(conn: sqlite3.Connection) -> int | None:
    row = conn.execute("SELECT id FROM person WHERE is_self = 1").fetchone()
    return None if row is None else int(row["id"])


def ensure_self_person(conn: sqlite3.Connection, name: str) -> int:
    existing = self_person(conn)
    return existing if existing is not None else create_person(conn, name, is_self=True)


def get_or_create_person(conn: sqlite3.Connection, name: str) -> int:
    cleaned = _require_name(name, "person name")
    row = conn.execute("SELECT id FROM person WHERE name = ?", (cleaned,)).fetchone()
    return int(row["id"]) if row is not None else create_person(conn, cleaned)


def personal_fund(conn: sqlite3.Connection) -> int:
    """The owner's open personal fund, created on first use."""
    me = self_person(conn)
    if me is None:
        raise LedgerError("the owner is not set up yet (run `setup`)")
    with transaction(conn):
        row = conn.execute(
            "SELECT id FROM fund WHERE owner_id = ? AND kind = 'personal' AND status = 'open'"
            " ORDER BY id LIMIT 1",
            (me,),
        ).fetchone()
        if row is not None:
            return int(row["id"])
        return create_fund(conn, PERSONAL_FUND_NAME, me, FundKind.PERSONAL)


def set_account_fund(conn: sqlite3.Connection, account_id: int, fund_id: int) -> None:
    """Make ``fund_id`` the home fund of an account (opening balance, jar deposits)."""
    with transaction(conn):
        row = conn.execute(
            "SELECT currency_code FROM account WHERE id = ?", (account_id,)
        ).fetchone()
        if row is None:
            raise LedgerError(f"account {account_id} does not exist")
        if row["currency_code"] != FUND_CURRENCY:
            raise LedgerError(
                f"account {account_id} is in {row['currency_code']}; funds are in {FUND_CURRENCY}"
            )
        _require_open_fund(conn, fund_id)
        conn.execute("UPDATE account SET fund_id = ? WHERE id = ?", (fund_id, account_id))


def rename_transaction(conn: sqlite3.Connection, txn_id: int, name: str) -> None:
    """Show an operation under the owner's name; an empty one brings the bank's back."""
    changed = conn.execute(
        "UPDATE txn SET title = nullif(nullif(?, ''), description) WHERE id = ?",
        (" ".join(name.split()), txn_id),
    )
    if not changed.rowcount:
        raise LedgerError(f"transaction {txn_id} does not exist")
