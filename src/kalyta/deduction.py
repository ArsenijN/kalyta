"""Optional deduction: a share of the owner's income set aside (a tithe, charity, "pay yourself").

Off by default. When on, it accrues ``percent`` of every income allocated to
the owner's own funds under a category marked ``counted`` (work, donations,
gifts of money; not cash exchanges, refunds or own transfers). Paying it is
ordinary spending under the deduction's own category. Money held for others
(settlements, their funds) never counts: it is not the owner's income.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation

from kalyta.db import transaction
from kalyta.ledger import CategoryKind, LedgerError, self_person

_KEYS = ("deduction.name", "deduction.percent", "deduction.since")


@dataclass(frozen=True, slots=True)
class DeductionConfig:
    name: str
    basis_points: int  # 10 % = 1000
    since: int  # unix time; income before it does not count

    @property
    def percent(self) -> str:
        return f"{self.basis_points / 100:.2f}".rstrip("0").rstrip(".")  # "10", "2.5"


@dataclass(frozen=True, slots=True)
class DeductionStatus:
    config: DeductionConfig
    income: int  # counted income
    accrued: int
    paid: int
    uncategorized: int  # income parts with no category, so not counted yet

    @property
    def due(self) -> int:
        return self.accrued - self.paid


def parse_percent(text: str) -> int:
    """ "10" / "10,5" / "2.5" -> basis points."""
    try:
        value = Decimal(text.strip().replace(",", "."))
    except InvalidOperation:
        raise LedgerError(f"not a percentage: {text!r}") from None
    if not Decimal(0) < value <= Decimal(100) or value * 100 != int(value * 100):
        raise LedgerError(f"percentage must be in (0, 100] with at most 2 decimals: {text!r}")
    return int(value * 100)


def config(conn: sqlite3.Connection) -> DeductionConfig | None:
    values = dict(
        conn.execute("SELECT key, value FROM setting WHERE key IN (?, ?, ?)", _KEYS).fetchall()
    )
    if len(values) != len(_KEYS):
        return None
    return DeductionConfig(
        values["deduction.name"], int(values["deduction.percent"]), int(values["deduction.since"])
    )


def enable(conn: sqlite3.Connection, name: str, basis_points: int, *, since: int) -> int:
    """Turn the deduction on; its payments go under a category of the same name."""
    cleaned = " ".join(name.split())
    if not cleaned:
        raise LedgerError("deduction name must not be empty")
    if not 0 < basis_points <= 10_000:
        raise LedgerError("percentage must be in (0, 100]")
    with transaction(conn):
        conn.execute("UPDATE category SET deduction = 0 WHERE deduction = 1")
        row = conn.execute("SELECT id, kind FROM category WHERE name = ?", (cleaned,)).fetchone()
        if row is None:
            category_id = conn.execute(
                "INSERT INTO category (name, kind, deduction) VALUES (?, 'expense', 1)", (cleaned,)
            ).lastrowid
        elif row["kind"] != CategoryKind.EXPENSE:
            raise LedgerError(f"category {cleaned!r} is an income category")
        else:
            category_id = row["id"]
            conn.execute("UPDATE category SET deduction = 1 WHERE id = ?", (category_id,))
        conn.executemany(
            "INSERT INTO setting (key, value) VALUES (?, ?)"
            " ON CONFLICT (key) DO UPDATE SET value = excluded.value",
            zip(_KEYS, (cleaned, str(basis_points), str(since)), strict=True),
        )
    assert category_id is not None
    return int(category_id)


def disable(conn: sqlite3.Connection) -> None:
    """Turn it off. The category and its payments stay as they are."""
    with transaction(conn):
        conn.execute("DELETE FROM setting WHERE key LIKE 'deduction.%'")
        conn.execute("UPDATE category SET deduction = 0 WHERE deduction = 1")


# Income parts on the owner's own funds, excluding own transfers and cancelled holds.
_OWN_INCOME = (
    " FROM allocation al JOIN txn t ON t.id = al.txn_id JOIN fund f ON f.id = al.fund_id"
    " LEFT JOIN category c ON c.id = al.category_id"
    " WHERE al.amount > 0 AND f.owner_id = ? AND f.is_settlement = 0"
    "   AND t.time >= ? AND t.cancelled_at IS NULL"
    "   AND NOT EXISTS (SELECT 1 FROM txn_link l WHERE t.id IN (l.out_txn_id, l.in_txn_id))"
)


_PAYMENTS = (
    " FROM allocation al JOIN txn t ON t.id = al.txn_id JOIN category c ON c.id = al.category_id"
    " WHERE c.deduction = 1 AND al.amount < 0 AND t.time >= ? AND t.cancelled_at IS NULL"
)


@dataclass(frozen=True, slots=True)
class Entry:
    txn_id: int
    time: int
    description: str
    note: str | None
    amount: int  # positive


def share(cfg: DeductionConfig, income: int) -> int:
    """The deduction from an income, rounded half up to a kopiyka."""
    return (income * cfg.basis_points + 5_000) // 10_000


def _entries(conn: sqlite3.Connection, query: str, args: tuple[int, ...]) -> list[Entry]:
    rows = conn.execute(
        "SELECT t.id, t.time, t.description, al.note, abs(al.amount) AS amount"
        + query
        + " ORDER BY t.time DESC, al.id DESC",
        args,
    )
    return [Entry(r["id"], r["time"], r["description"], r["note"], r["amount"]) for r in rows]


def incomes(conn: sqlite3.Connection, cfg: DeductionConfig, *, since: int = 0) -> list[Entry]:
    """Counted incomes from ``since`` on (never before the deduction started), latest first."""
    me = self_person(conn)
    return _entries(conn, _OWN_INCOME + " AND c.counted = 1", (me or 0, max(since, cfg.since)))


def uncategorized(conn: sqlite3.Connection, cfg: DeductionConfig) -> list[Entry]:
    """Incomes with no category: it is not known yet whether they count."""
    return _entries(
        conn, _OWN_INCOME + " AND al.category_id IS NULL", (self_person(conn) or 0, cfg.since)
    )


def payments(conn: sqlite3.Connection, cfg: DeductionConfig) -> list[Entry]:
    return _entries(conn, _PAYMENTS, (cfg.since,))


def status(conn: sqlite3.Connection) -> DeductionStatus | None:
    cfg = config(conn)
    me = self_person(conn)
    if cfg is None or me is None:
        return None
    income = conn.execute(
        "SELECT coalesce(sum(al.amount), 0)" + _OWN_INCOME + " AND c.counted = 1",
        (me, cfg.since),
    ).fetchone()[0]
    unknown = conn.execute(
        "SELECT count(*)" + _OWN_INCOME + " AND al.category_id IS NULL", (me, cfg.since)
    ).fetchone()[0]
    paid = conn.execute("SELECT coalesce(-sum(al.amount), 0)" + _PAYMENTS, (cfg.since,)).fetchone()[
        0
    ]
    accrued = share(cfg, int(income))  # on the total, so parts do not accumulate errors
    return DeductionStatus(cfg, int(income), accrued, int(paid), int(unknown))
