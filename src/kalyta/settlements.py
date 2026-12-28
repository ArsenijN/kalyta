"""Settlements: running accounts with people, i.e. who owes whom.

A settlement is an external fund owned by the other person. Its balance is
their money sitting on my accounts:

* > 0 - I owe them (they sent money for an errand, I have not spent it all;
  or they lent me something);
* < 0 - they owe me (I bought something for them with my own money);
* 0   - settled.

Cash movements are ordinary allocations to the settlement fund. Debts that
arose without a cash movement on a tracked account (goods taken on credit, a
debt older than the imported history) are recorded with :func:`record_debt`,
a transfer between the owner's personal fund and the settlement: the owner's
money becomes smaller or larger by the debt, the total stays the cash on hand.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass

from kalyta.db import transaction
from kalyta.ledger import (
    FundKind,
    LedgerError,
    create_fund,
    personal_fund,
    self_person,
    transfer_between_funds,
)

TRANSFER_MCC = 4829
SETTLEMENT_SUFFIX = " · розрахунок"
_INCOMING_PREFIXES = ("від:", "від ")


@dataclass(frozen=True, slots=True)
class Settlement:
    fund_id: int
    person_id: int
    person: str
    balance: int  # > 0: I owe them; < 0: they owe me


def settlement_fund(conn: sqlite3.Connection, person_id: int) -> int:
    """The person's open settlement, created on first use."""
    with transaction(conn):
        row = conn.execute(
            "SELECT id FROM fund WHERE owner_id = ? AND is_settlement = 1 AND status = 'open'",
            (person_id,),
        ).fetchone()
        if row is not None:
            return int(row["id"])
        person = conn.execute(
            "SELECT name, is_self FROM person WHERE id = ?", (person_id,)
        ).fetchone()
        if person is None:
            raise LedgerError(f"person {person_id} does not exist")
        if person["is_self"]:
            raise LedgerError("the owner cannot have a settlement with themselves")
        name = person["name"] + SETTLEMENT_SUFFIX
        fund_id = create_fund(conn, name, person_id, FundKind.EXTERNAL)
        conn.execute("UPDATE fund SET is_settlement = 1 WHERE id = ?", (fund_id,))
        return fund_id


def settlement_of_fund(conn: sqlite3.Connection, fund_id: int) -> int | None:
    """The person a settlement fund belongs to, or None for any other fund."""
    row = conn.execute(
        "SELECT owner_id FROM fund WHERE id = ? AND is_settlement = 1", (fund_id,)
    ).fetchone()
    return None if row is None else int(row["owner_id"])


def settlements(
    conn: sqlite3.Connection, *, fund_ids: set[int] | None = None, nonzero: bool = False
) -> list[Settlement]:
    """Open settlements, largest debt either way first."""
    rows = conn.execute(
        "SELECT f.id, f.owner_id, p.name, b.balance FROM fund f"
        " JOIN person p ON p.id = f.owner_id JOIN fund_balance b ON b.fund_id = f.id"
        " WHERE f.is_settlement = 1 AND f.status = 'open'"
    ).fetchall()
    result = [
        Settlement(int(r["id"]), int(r["owner_id"]), r["name"], int(r["balance"]))
        for r in rows
        if (fund_ids is None or r["id"] in fund_ids) and not (nonzero and r["balance"] == 0)
    ]
    return sorted(result, key=lambda s: (-abs(s.balance), s.person.casefold()))


def record_debt(
    conn: sqlite3.Connection,
    person_id: int,
    amount: int,
    *,
    i_owe: bool,
    time: int,
    note: str | None = None,
) -> int:
    """A debt with no cash movement on a tracked account.

    ``i_owe``: I took something worth ``amount`` (goods on credit, an old loan),
    so my personal money is smaller by it. Otherwise they owe me: something of
    mine worth ``amount`` is with them.
    """
    if type(amount) is not int or amount <= 0:
        raise LedgerError("debt amount must be a positive number of minor units")
    with transaction(conn):
        settlement = settlement_fund(conn, person_id)
        personal = personal_fund(conn)
        source, target = (personal, settlement) if i_owe else (settlement, personal)
        return transfer_between_funds(conn, source, target, amount, time=time, note=note)


# --- counterparties ----------------------------------------------------------


def counterparty_key(row: sqlite3.Row) -> str | None:
    """Who a transfer is with, from a txn row (mcc, counter_iban, counter_name, description).

    Only person-to-person transfers have one: for a purchase the description
    is a shop, which says nothing about whom it was for.
    """
    if row["mcc"] != TRANSFER_MCC:
        return None
    if row["counter_iban"]:
        return "iban:" + row["counter_iban"].replace(" ", "").upper()
    name = (row["counter_name"] or row["description"] or "").strip()
    folded = name.casefold()
    for prefix in _INCOMING_PREFIXES:
        if folded.startswith(prefix):
            folded = folded[len(prefix) :].strip()
            break
    return "name:" + " ".join(folded.split()) if folded else None


def _txn_counterparty(conn: sqlite3.Connection, txn_id: int) -> str | None:
    row = conn.execute(
        "SELECT mcc, counter_iban, counter_name, description FROM txn t WHERE id = ?"
        " AND NOT EXISTS (SELECT 1 FROM txn_link l"
        "                 WHERE l.out_txn_id = t.id OR l.in_txn_id = t.id)",
        (txn_id,),
    ).fetchone()
    return None if row is None else counterparty_key(row)


def learn_counterparty(conn: sqlite3.Connection, txn_id: int) -> None:
    """Remember who a transfer was with, if it went to exactly one settlement."""
    key = _txn_counterparty(conn, txn_id)
    if key is None:
        return
    people = {
        int(r[0])
        for r in conn.execute(
            "SELECT f.owner_id FROM allocation a JOIN fund f ON f.id = a.fund_id"
            " WHERE a.txn_id = ? AND f.is_settlement = 1",
            (txn_id,),
        )
    }
    if len(people) == 1:
        conn.execute(
            "INSERT INTO counterparty (key, person_id) VALUES (?, ?)"
            " ON CONFLICT (key) DO UPDATE SET person_id = excluded.person_id,"
            " updated_at = unixepoch()",
            (key, people.pop()),
        )


def suggested_settlement(conn: sqlite3.Connection, txn_id: int) -> Settlement | None:
    """The settlement of the person a transfer is with, if they are known."""
    key = _txn_counterparty(conn, txn_id)
    if key is None:
        return None
    row = conn.execute("SELECT person_id FROM counterparty WHERE key = ?", (key,)).fetchone()
    if row is None or row["person_id"] == self_person(conn):
        return None
    fund_id = settlement_fund(conn, int(row["person_id"]))
    found = settlements(conn, fund_ids={fund_id})
    return found[0] if found else None


def convert_to_fund(conn: sqlite3.Connection, person_id: int, kind: FundKind) -> int:
    """Turn a "person" that was meant to be a fund of mine into that fund.

    The settlement fund keeps its id, so every allocation and debt record stays
    with it and the balance is unchanged; it becomes the owner's fund named
    like the person, and the person record goes away. Refused if the person is
    referenced anywhere else, so nothing is lost silently.
    """
    me = self_person(conn)
    if me is None or person_id == me:
        raise LedgerError("only a person other than the owner can be converted")
    with transaction(conn):
        person = conn.execute("SELECT name FROM person WHERE id = ?", (person_id,)).fetchone()
        if person is None:
            raise LedgerError(f"person {person_id} does not exist")
        fund = conn.execute(
            "SELECT id FROM fund WHERE owner_id = ? AND is_settlement = 1 AND status = 'open'",
            (person_id,),
        ).fetchone()
        if fund is None:
            raise LedgerError(f"«{person['name']}» has no open settlement")
        fund_id = int(fund["id"])
        other_funds = conn.execute(
            "SELECT count(*) FROM fund WHERE owner_id = ? AND id <> ?", (person_id, fund_id)
        ).fetchone()[0]
        other_parts = conn.execute(
            "SELECT count(*) FROM allocation WHERE beneficiary_id = ? AND fund_id <> ?",
            (person_id, fund_id),
        ).fetchone()[0]
        if other_funds or other_parts:
            raise LedgerError(
                f"«{person['name']}» is used elsewhere ({other_funds} other funds,"
                f" {other_parts} other allocations); not converting"
            )
        clash = conn.execute(
            "SELECT 1 FROM fund WHERE name = ? AND status = 'open' AND id <> ?",
            (person["name"], fund_id),
        ).fetchone()
        if clash:
            raise LedgerError(f"an open fund named «{person['name']}» already exists")
        conn.execute(
            "UPDATE fund SET is_settlement = 0, kind = ?, owner_id = ?, name = ? WHERE id = ?",
            (FundKind(kind).value, me, person["name"], fund_id),
        )
        # Spending from my own fund is for me (as a one-tap allocation would say).
        conn.execute(
            "UPDATE allocation SET beneficiary_id = ? WHERE fund_id = ? AND beneficiary_id = ?",
            (me, fund_id, person_id),
        )
        conn.execute("DELETE FROM person WHERE id = ?", (person_id,))  # counterparties cascade
    return fund_id


ERRAND_WINDOW = 24 * 3600


@dataclass(frozen=True, slots=True)
class Errand:
    """Money a person sent shortly before a purchase that it would cover."""

    fund_id: int
    person: str
    amount: int  # what they sent
    time: int


def errand(conn: sqlite3.Connection, txn_id: int) -> Errand | None:
    """Whose money a purchase may be: somebody sent some within a day before it, and
    what is left of it is enough. Only a guess, for the owner to confirm."""
    txn = conn.execute(
        "SELECT t.time, t.amount FROM txn t JOIN account a ON a.id = t.account_id"
        " WHERE t.id = ? AND t.amount < 0 AND t.mcc IS NOT ? AND a.is_jar = 0"
        "   AND t.cancelled_at IS NULL AND NOT EXISTS (SELECT 1 FROM txn_link l"
        "     WHERE l.out_txn_id = t.id OR l.in_txn_id = t.id)",
        (txn_id, TRANSFER_MCC),
    ).fetchone()
    if txn is None:
        return None
    received = conn.execute(
        "SELECT t.id, t.time, t.amount, EXISTS (SELECT 1 FROM allocation WHERE txn_id = t.id)"
        "   AS decided"
        " FROM txn t JOIN account a ON a.id = t.account_id"
        " WHERE t.time > ? AND t.time <= ? AND t.amount > 0 AND t.mcc = ? AND a.is_jar = 0"
        "   AND t.cancelled_at IS NULL AND NOT EXISTS (SELECT 1 FROM txn_link l"
        "     WHERE l.out_txn_id = t.id OR l.in_txn_id = t.id)"
        " ORDER BY t.time DESC",
        (txn["time"] - ERRAND_WINDOW, txn["time"], TRANSFER_MCC),
    ).fetchall()
    for r in received:
        if r["decided"]:  # a gift or pay went to the owner's own fund: not an errand
            part = conn.execute(
                "SELECT al.fund_id, al.amount, p.name FROM allocation al"
                " JOIN fund f ON f.id = al.fund_id JOIN person p ON p.id = f.owner_id"
                " WHERE al.txn_id = ? AND f.is_settlement = 1 AND f.status = 'open'",
                (r["id"],),
            ).fetchone()
            if part is None:
                continue
            fund_id, amount, person = int(part[0]), int(part[1]), str(part[2])
        else:
            known = suggested_settlement(conn, r["id"])
            if known is None:
                continue
            fund_id, amount, person = known.fund_id, int(r["amount"]), known.person
        spent = conn.execute(
            "SELECT coalesce(-sum(al.amount), 0) FROM txn t JOIN allocation al ON al.txn_id = t.id"
            " WHERE t.time >= ? AND t.id <> ? AND al.fund_id = ? AND al.amount < 0",
            (r["time"], txn_id, fund_id),
        ).fetchone()[0]
        if amount - spent >= -txn["amount"]:
            return Errand(fund_id, person, amount, int(r["time"]))
    return None
