"""The cash wallet: one account for the cash the owner keeps track of. Off until opened.

It works like a bank account whose statement the owner writes: an entry is an
ordinary manual transaction, allocated like any other. A cash withdrawal or
deposit on the card gets its other half here, and the two are linked as one
transfer between own accounts: neither spending nor income. Counting the cash
writes down the difference as one more entry, for the owner to say what it was.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from enum import StrEnum

from kalyta.db import transaction
from kalyta.ledger import (
    FUND_CURRENCY,
    AccountKind,
    AllocationPart,
    LedgerError,
    add_manual_transaction,
    create_account,
    personal_fund,
    set_allocations,
)

NAME = "Гаманець"
CASH_MCC = {6010, 6011}  # cash at a bank's desk, at an ATM

WITHDRAWN = "Зняття готівки"
DEPOSITED = "Поповнення картки готівкою"
COUNTED = "Звірка готівки"


@dataclass(frozen=True, slots=True)
class Wallet:
    account_id: int
    since: int  # the opening balance was counted then; nothing before it belongs here
    balance: int


class CashRole(StrEnum):
    """What a transaction has to do with the wallet."""

    CAN_LINK = "can_link"  # on a card; may be a withdrawal or a deposit
    LINKED = "linked"  # either side of one
    ENTRY = "entry"  # written down by the owner


class BeforeWalletError(LedgerError):
    """The moment is before the wallet was opened: its opening balance includes it."""


def wallet(conn: sqlite3.Connection) -> Wallet | None:
    row = conn.execute(
        "SELECT a.id, o.at, o.amount + coalesce((SELECT sum(t.amount) FROM txn t"
        "   WHERE t.account_id = a.id AND t.cancelled_at IS NULL), 0) AS balance"
        " FROM account a JOIN opening_balance o ON o.account_id = a.id WHERE a.kind = 'cash'"
    ).fetchone()
    return None if row is None else Wallet(row["id"], row["at"], int(row["balance"]))


def _wallet(conn: sqlite3.Connection) -> Wallet:
    found = wallet(conn)
    if found is None:
        raise LedgerError("the cash wallet is off")
    return found


def open_wallet(conn: sqlite3.Connection, amount: int, *, now: int) -> int:
    """Start tracking cash; ``amount`` is what there is now. It is the owner's own money."""
    if amount < 0:
        raise LedgerError("cash cannot be negative")
    with transaction(conn):
        if wallet(conn) is not None:
            raise LedgerError("the cash wallet is already open")
        fund_id = personal_fund(conn)
        account_id = create_account(conn, NAME, AccountKind.CASH)
        conn.execute("UPDATE account SET fund_id = ? WHERE id = ?", (fund_id, account_id))
        conn.execute(
            "INSERT INTO opening_balance (account_id, at, amount, source)"
            " VALUES (?, ?, ?, 'counted')",
            (account_id, now, amount),
        )
    return account_id


def close_wallet(conn: sqlite3.Connection) -> None:
    """Undo opening it; only while nothing is written in it."""
    with transaction(conn):
        account_id = _wallet(conn).account_id
        if conn.execute("SELECT 1 FROM txn WHERE account_id = ?", (account_id,)).fetchone():
            raise LedgerError("the cash wallet has entries")
        conn.execute("DELETE FROM account WHERE id = ?", (account_id,))


def add_entry(conn: sqlite3.Connection, amount: int, description: str, *, time: int) -> int:
    """Cash spent (< 0) or received (> 0); the owner allocates it like a bank operation."""
    if amount == 0:
        raise LedgerError("the amount must not be zero")
    found = _wallet(conn)
    if time < found.since:
        raise BeforeWalletError("before the wallet was opened")
    text = " ".join(description.split()) or "Готівка"
    return add_manual_transaction(
        conn, found.account_id, time=time, amount=amount, description=text
    )


def count(conn: sqlite3.Connection, amount: int, *, now: int) -> int | None:
    """The owner counted the cash: an entry for the difference, None if there is none."""
    if amount < 0:
        raise LedgerError("cash cannot be negative")
    with transaction(conn):
        difference = amount - _wallet(conn).balance
        return None if difference == 0 else add_entry(conn, difference, COUNTED, time=now)


_TXN = (
    "SELECT t.id, t.amount, t.time, t.mcc, t.cancelled_at, a.kind, a.is_jar, a.currency_code,"
    " (SELECT l.out_txn_id + l.in_txn_id - t.id FROM txn_link l"
    "  WHERE l.out_txn_id = t.id OR l.in_txn_id = t.id) AS partner"
    " FROM txn t JOIN account a ON a.id = t.account_id WHERE t.id = ?"
)


def _txn(conn: sqlite3.Connection, txn_id: int) -> sqlite3.Row:
    row: sqlite3.Row | None = conn.execute(_TXN, (txn_id,)).fetchone()
    if row is None:
        raise LedgerError(f"transaction {txn_id} does not exist")
    return row


def role(conn: sqlite3.Connection, txn_id: int) -> tuple[CashRole | None, bool]:
    """What the transaction is to the wallet, and whether the bank itself calls it cash."""
    found = wallet(conn)
    if found is None:
        return None, False
    row = _txn(conn, txn_id)
    at_bank = row["mcc"] in CASH_MCC
    if row["partner"] is not None:
        kinds = {row["kind"], _txn(conn, row["partner"])["kind"]}
        return (CashRole.LINKED if AccountKind.CASH in kinds else None), at_bank
    if row["kind"] == AccountKind.CASH:
        return CashRole.ENTRY, at_bank
    fits = (
        not row["is_jar"]
        and row["currency_code"] == FUND_CURRENCY
        and row["cancelled_at"] is None
        and row["amount"] != 0
        and row["time"] >= found.since
    )
    return (CashRole.CAN_LINK if fits else None), at_bank


def link(conn: sqlite3.Connection, txn_id: int) -> int:
    """The card's transaction is a cash withdrawal or deposit: write its other half.

    Both halves stay in the personal fund, whatever the card's one was allocated
    to before. Returns the wallet's transaction.
    """
    with transaction(conn):
        if role(conn, txn_id)[0] is not CashRole.CAN_LINK:
            raise LedgerError(f"transaction {txn_id} cannot be a cash withdrawal or deposit")
        row = _txn(conn, txn_id)
        amount = int(row["amount"])
        cash_txn = add_manual_transaction(
            conn,
            _wallet(conn).account_id,
            time=row["time"],
            amount=-amount,
            description=WITHDRAWN if amount < 0 else DEPOSITED,
        )
        pair = (txn_id, cash_txn) if amount < 0 else (cash_txn, txn_id)
        conn.execute("INSERT INTO txn_link (out_txn_id, in_txn_id) VALUES (?, ?)", pair)
        fund_id = personal_fund(conn)
        set_allocations(conn, txn_id, [AllocationPart(amount, fund_id)])
        set_allocations(conn, cash_txn, [AllocationPart(-amount, fund_id)])
    return cash_txn


def remove(conn: sqlite3.Connection, txn_id: int) -> int | None:
    """Delete an entry, or take back a withdrawal or deposit, from either of its sides.

    Returns the card's transaction, which needs a decision again; None for an entry.
    """
    with transaction(conn):
        what, _ = role(conn, txn_id)
        if what is CashRole.ENTRY:
            conn.execute("DELETE FROM txn WHERE id = ?", (txn_id,))
            return None
        if what is not CashRole.LINKED:
            raise LedgerError(f"transaction {txn_id} is not in the cash wallet")
        row = _txn(conn, txn_id)
        own = row["kind"] == AccountKind.CASH
        cash_txn, card_txn = (txn_id, row["partner"]) if own else (row["partner"], txn_id)
        conn.execute("DELETE FROM txn WHERE id = ?", (cash_txn,))  # the link goes with it
        set_allocations(conn, card_txn, [])
        return int(card_txn)


_OUT_OF_STEP = """
SELECT w.id AS cash_txn, b.id AS card_txn, b.amount, b.cancelled_at
FROM account a
JOIN txn w ON w.account_id = a.id
JOIN txn_link l ON l.out_txn_id = w.id OR l.in_txn_id = w.id
JOIN txn b ON b.id = l.out_txn_id + l.in_txn_id - w.id
WHERE a.kind = 'cash' AND (b.cancelled_at IS NOT NULL OR b.amount <> -w.amount)
"""


def follow_bank(conn: sqlite3.Connection) -> int:
    """The bank cancelled a withdrawal or changed its amount (a hold): the wallet follows."""
    with transaction(conn):
        rows = conn.execute(_OUT_OF_STEP).fetchall()
        for r in rows:
            amount = int(r["amount"])
            if r["cancelled_at"] is not None or amount == 0:
                conn.execute("DELETE FROM txn WHERE id = ?", (r["cash_txn"],))
                continue
            conn.execute("UPDATE txn SET amount = ? WHERE id = ?", (-amount, r["cash_txn"]))
            for txn_id, value in ((r["cash_txn"], -amount), (r["card_txn"], amount)):
                # A side the owner has split since is left for them to correct.
                conn.execute(
                    "UPDATE allocation SET amount = ? WHERE txn_id = ?"
                    " AND (SELECT count(*) FROM allocation WHERE txn_id = ?) = 1",
                    (value, txn_id, txn_id),
                )
    return len(rows)
