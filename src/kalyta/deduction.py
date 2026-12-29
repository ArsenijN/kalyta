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
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from zoneinfo import ZoneInfo

from kalyta.db import transaction
from kalyta.ledger import CategoryKind, LedgerError, self_person

LOCAL_TZ = ZoneInfo("Europe/Kyiv")

# How often the owner pays it: name -> what the current and the previous one are called.
PERIODS = {
    "day": ("Сьогодні", "Вчора"),
    "week": ("Цей тиждень", "Минулий тиждень"),
    "month": ("Цей місяць", "Минулий місяць"),
    "quarter": ("Цей квартал", "Минулий квартал"),
    "year": ("Цей рік", "Минулий рік"),
    "payment": ("Після сплати", "Попередня сплата"),  # no fixed day: from payment to payment
}
DEFAULT_PERIOD = "month"

_KEYS = ("deduction.name", "deduction.percent", "deduction.since")


@dataclass(frozen=True, slots=True)
class DeductionConfig:
    name: str
    basis_points: int  # 10 % = 1000
    since: int  # unix time; income before it does not count
    period: str = DEFAULT_PERIOD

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
    forgiven: int = 0  # overpayment the owner chose to forget
    reset: int | None = None  # as of the last payment before this time

    @property
    def due(self) -> int:
        return self.accrued - self.paid + self.forgiven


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
    row = conn.execute("SELECT value FROM setting WHERE key = 'deduction.period'").fetchone()
    return DeductionConfig(
        values["deduction.name"],
        int(values["deduction.percent"]),
        int(values["deduction.since"]),
        row[0] if row is not None else DEFAULT_PERIOD,
    )


def period_bounds(period: str, now: int, *, back: int = 0) -> tuple[int, int]:
    """[start, end) of the calendar period ``now`` is in, or of the ``back``-th before it.

    Kyiv time; weeks start on Monday.
    """
    today = datetime.fromtimestamp(now, LOCAL_TZ).date()
    if period in ("day", "week"):
        days = 1 if period == "day" else 7
        first = today - timedelta(days=today.weekday() if period == "week" else 0)
        start, end = first - timedelta(days=days * back), first - timedelta(days=days * (back - 1))
    else:
        months = {"month": 1, "quarter": 3, "year": 12}[period]
        index = (today.year * 12 + today.month - 1) // months - back
        start, end = (date(i // 12, i % 12 + 1, 1) for i in (index * months, (index + 1) * months))
    return _midnight(start), _midnight(end)


def span(
    conn: sqlite3.Connection, cfg: DeductionConfig, now: int, *, back: int = 0
) -> tuple[int, int | None] | None:
    """[start, end) of the current (``back`` 0) or the previous (1) period the owner pays by.

    From payment to payment, the current one is open-ended, and there is no
    previous one before the first payment. Payments of one day are one payment:
    it may go to several recipients.
    """
    if cfg.period != "payment":
        return period_bounds(cfg.period, now, back=back)
    paid = [p.time for p in payments(conn, cfg)]  # latest first
    if back == 0:
        return (paid[0] + 1 if paid else cfg.since), None
    if not paid:
        return None
    day = _midnight(datetime.fromtimestamp(paid[0], LOCAL_TZ).date())
    before = next((time for time in paid if time < day), None)
    return (cfg.since if before is None else before + 1), paid[0] + 1


def _midnight(day: date) -> int:
    return int(datetime(day.year, day.month, day.day, tzinfo=LOCAL_TZ).timestamp())


def enable(
    conn: sqlite3.Connection, name: str, basis_points: int, *, since: int, period: str | None = None
) -> int:
    """Turn the deduction on; its payments go under a category of the same name.

    ``period`` None keeps the one set before.
    """
    cleaned = " ".join(name.split())
    if not cleaned:
        raise LedgerError("deduction name must not be empty")
    if not 0 < basis_points <= 10_000:
        raise LedgerError("percentage must be in (0, 100]")
    if period is not None and period not in PERIODS:
        raise LedgerError(f"unknown period {period!r}")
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
            [
                *zip(_KEYS, (cleaned, str(basis_points), str(since)), strict=True),
                *([("deduction.period", period)] if period is not None else []),
            ],
        )
    assert category_id is not None
    return int(category_id)


def set_reset(conn: sqlite3.Connection, before: int | None) -> None:
    """Forget what was overpaid as of the last payment before this time; None takes it back.

    Only the moment is stored, so it can be changed or cancelled at any time.
    """
    if config(conn) is None:
        raise LedgerError("the deduction is off")
    with transaction(conn):
        conn.execute("DELETE FROM setting WHERE key = 'deduction.reset'")
        if before is not None:
            conn.execute(
                "INSERT INTO setting (key, value) VALUES ('deduction.reset', ?)", (str(before),)
            )


def reset_time(conn: sqlite3.Connection) -> int | None:
    row = conn.execute("SELECT value FROM setting WHERE key = 'deduction.reset'").fetchone()
    return None if row is None else int(row[0])


def day_end(day: date) -> int:
    """The midnight after ``day``, Kyiv time."""
    return _midnight(day + timedelta(days=1))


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
    "   AND NOT EXISTS (SELECT 1 FROM txn_link l WHERE l.out_txn_id = t.id OR l.in_txn_id = t.id)"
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


@dataclass(frozen=True, slots=True)
class Skipped:
    """Money that came in but does not count, and why."""

    txn_id: int
    time: int
    description: str
    amount: int
    reason: str  # "early", "undecided", "held", "no category" or "category"
    category: str | None


def skipped(
    conn: sqlite3.Connection, cfg: DeductionConfig, *, since: int, until: int | None = None
) -> list[Skipped]:
    """Every income in [since, until) that ``incomes`` leaves out; latest first."""
    rows = conn.execute(
        "SELECT t.id AS txn_id, t.time, t.shown AS description,"
        " coalesce(al.amount, t.amount) AS amount,"
        " CASE WHEN al.id IS NULL THEN 'undecided'"
        "      WHEN f.is_settlement = 1 OR f.owner_id <> :me THEN 'held'"
        "      WHEN c.id IS NULL THEN 'no category'"
        "      WHEN c.counted = 0 THEN 'category'"
        "      ELSE 'early' END AS reason, c.name AS category"
        " FROM txn t JOIN account a ON a.id = t.account_id"
        " LEFT JOIN allocation al ON al.txn_id = t.id"
        " LEFT JOIN fund f ON f.id = al.fund_id LEFT JOIN category c ON c.id = al.category_id"
        " WHERE t.amount > 0 AND t.cancelled_at IS NULL AND a.currency_code = 980"
        "   AND t.time >= :since AND t.time < :until"
        "   AND NOT EXISTS (SELECT 1 FROM txn_link l"
        "                   WHERE l.out_txn_id = t.id OR l.in_txn_id = t.id)"
        "   AND (al.id IS NULL OR f.is_settlement = 1 OR f.owner_id <> :me"
        "        OR coalesce(c.counted, 0) = 0 OR t.time < :start)"
        " ORDER BY t.time DESC, al.id DESC",
        {
            "me": self_person(conn) or 0,
            "since": since,
            "until": 1 << 62 if until is None else until,
            "start": cfg.since,
        },
    )
    return [Skipped(**dict(r)) for r in rows]


def share(cfg: DeductionConfig, income: int) -> int:
    """The deduction from an income, rounded half up to a kopiyka."""
    return (income * cfg.basis_points + 5_000) // 10_000


def _entries(conn: sqlite3.Connection, query: str, args: tuple[int, ...]) -> list[Entry]:
    rows = conn.execute(
        "SELECT t.id, t.time, t.shown AS description, al.note, abs(al.amount) AS amount"
        + query
        + " ORDER BY t.time DESC, al.id DESC",
        args,
    )
    return [Entry(r["id"], r["time"], r["description"], r["note"], r["amount"]) for r in rows]


def incomes(
    conn: sqlite3.Connection, cfg: DeductionConfig, *, since: int = 0, until: int | None = None
) -> list[Entry]:
    """Counted incomes in [since, until), never before the deduction started; latest first."""
    me = self_person(conn)
    return _entries(
        conn,
        _OWN_INCOME + " AND c.counted = 1 AND t.time < ?",
        (me or 0, max(since, cfg.since), 1 << 62 if until is None else until),
    )


def before_start(conn: sqlite3.Connection, cfg: DeductionConfig) -> tuple[int, int]:
    """Incomes that would count had the deduction started earlier: how many, and their sum."""
    row = conn.execute(
        "SELECT count(*), coalesce(sum(al.amount), 0)"
        + _OWN_INCOME
        + " AND c.counted = 1 AND t.time < ?",
        (self_person(conn) or 0, 0, cfg.since),
    ).fetchone()
    return int(row[0]), int(row[1])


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
    reset = reset_time(conn)
    forgiven = 0 if reset is None else overpaid(conn, cfg, before=reset)
    return DeductionStatus(cfg, int(income), accrued, int(paid), int(unknown), forgiven, reset)


def overpaid(conn: sqlite3.Connection, cfg: DeductionConfig, *, before: int) -> int:
    """How much more than accrued was paid right after the last payment before this time.

    As of the payment, not of ``before``: income that came after it is due in
    full once the overpayment is forgotten.
    """
    last = conn.execute(
        "SELECT max(t.time)" + _PAYMENTS + " AND t.time < ?", (cfg.since, before)
    ).fetchone()[0]
    if last is None:
        return 0
    paid = sum(p.amount for p in payments(conn, cfg) if p.time <= last)
    income = sum(e.amount for e in incomes(conn, cfg, until=last + 1))
    return max(0, paid - share(cfg, income))
