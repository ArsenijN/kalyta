"""Bot behaviour without Telegram: what to announce, how it reads, how text allocates.

Kept free of aiogram so it can be tested directly against the database.
"""

from __future__ import annotations

import html
import re
import sqlite3
import time
from collections.abc import Collection, Sequence
from dataclasses import dataclass, replace
from datetime import date, datetime
from enum import StrEnum
from zoneinfo import ZoneInfo

from kalyta import deduction, history
from kalyta.bot.parse import MissingPartError, ParseError, TextPart, parse_comment, quote
from kalyta.categories import (
    AmbiguousCategoryError,
    CategoryNotFoundError,
    add_category,
    find_category,
    get_category,
    learn_category,
    named_exactly,
    recategorize,
    suggest_category,
)
from kalyta.categories import categories as categories_list
from kalyta.db import transaction
from kalyta.ledger import (
    FUND_CURRENCY,
    AllocationPart,
    AllocationState,
    CategoryKind,
    FundKind,
    LedgerError,
    allocation_status,
    create_fund,
    personal_fund,
    self_person,
    set_allocations,
    set_note,
)
from kalyta.money import format_money, parse_amount
from kalyta.receipts import StoredReceipt, matches, similar
from kalyta.receipts import name as receipt_name
from kalyta.settlements import (
    TRANSFER_MCC,
    Settlement,
    learn_counterparty,
    settlement_fund,
    settlements,
)
from kalyta.transfers import automatic_top_ups
from kalyta.wallet import BeforeWalletError, add_entry, wallet

LOCAL_TZ = ZoneInfo("Europe/Kyiv")

# Operations that turn up later than this (an import of old history) are not
# announced one by one; the recent ones among them are in /todo.
ANNOUNCE_MAX_AGE = 3 * 86_400

# Transfers (MCC 4829) wait this long before being announced, so the jar half of
# a card <-> jar transfer can arrive and the pair is recognised as internal.
TRANSFER_SETTLE_DELAY = 150

_SELF_ALIASES = {"я", "мені", "собі", "мене", "мій", "моє"}


@dataclass(frozen=True, slots=True)
class FundChoice:
    id: int
    name: str
    kind: FundKind
    emergency: bool


@dataclass(frozen=True, slots=True)
class AllocationLine:
    """One part of a split as shown to the owner."""

    label: str  # the fund, or the person for a settlement
    amount: int  # signed, like the transaction
    settlement: bool
    beneficiary: str | None  # who it was for, when not obvious from the label
    note: str | None
    category: str | None
    id: int


@dataclass(frozen=True, slots=True)
class TxnView:
    id: int
    account_name: str
    is_jar: bool
    time: int
    description: str
    amount: int
    hold: bool
    comment: str | None
    status: AllocationState
    allocated: int
    partner_account: str | None  # other side of an own transfer
    allocations: tuple[AllocationLine, ...]
    settlements: tuple[Settlement, ...] = ()
    suggested_category: str | None = None
    hint: str | None = None  # how to allocate this kind of transaction
    partner_description: str | None = None  # e.g. why money went to a jar ("1%")
    draft_note: str | None = None  # the owner's note, written before allocating
    counterparty: str | None = None  # when the description does not name them
    balance: int | None = None  # on the account right after it, as the bank reported
    original: str | None = None  # the bank's description when the owner gave another
    bought: tuple[str, ...] = ()  # items of its receipt, once the owner saved it


class UnknownNameError(ParseError):
    """No such fund, person or category; the owner may want to add it."""

    def __init__(self, name: str, message: str, *, kind: str = "person") -> None:
        super().__init__(message)
        self.name = name
        self.kind = kind  # "person" or "category"


# --- what to announce --------------------------------------------------------


def due_notifications(conn: sqlite3.Connection, *, now: int) -> list[int]:
    """Transactions to tell the owner about; the rest of the due ones are marked silently."""
    rows = conn.execute(
        "SELECT t.id, t.time, a.is_jar, a.currency_code, s.status,"
        " EXISTS (SELECT 1 FROM txn_link l"
        "         WHERE l.out_txn_id = t.id OR l.in_txn_id = t.id) AS linked"
        " FROM txn t JOIN account a ON a.id = t.account_id"
        " JOIN txn_allocation_status s ON s.txn_id = t.id"
        " WHERE t.notified_at IS NULL AND t.source = 'mono'"
        "   AND (t.mcc IS NOT ? OR t.created_at <= ?)"
        " ORDER BY t.time, t.id",
        (TRANSFER_MCC, now - TRANSFER_SETTLE_DELAY),
    ).fetchall()
    announce: list[int] = []
    for r in rows:
        silent = (
            r["status"] == AllocationState.BALANCED  # handled automatically
            or r["currency_code"] != FUND_CURRENCY  # cannot be allocated yet
            or (r["linked"] and r["is_jar"])  # asked about via the card side
            # old history; a changed or cancelled operation is news at any age
            or (r["status"] == AllocationState.UNALLOCATED and r["time"] < now - ANNOUNCE_MAX_AGE)
        )
        if silent:
            mark_notified(conn, r["id"], at=now)
        else:
            announce.append(r["id"])
    return announce


def mark_notified(conn: sqlite3.Connection, txn_id: int, *, at: int) -> None:
    conn.execute("UPDATE txn SET notified_at = ? WHERE id = ?", (at, txn_id))


# Unallocated transactions older than this many days stop being asked about:
# nobody remembers what a payment from last year was for. 0 means no limit.
TODO_DAYS_DEFAULT = 31

_NEEDS_DECISION = (
    " FROM txn t JOIN account a ON a.id = t.account_id"
    " JOIN txn_allocation_status s ON s.txn_id = t.id"
    " WHERE s.status NOT IN ('balanced', 'cancelled') AND a.currency_code = ?"
    "   AND NOT ((a.is_jar OR a.kind = 'cash') AND EXISTS (SELECT 1 FROM txn_link l"
    "            WHERE (l.out_txn_id = t.id OR l.in_txn_id = t.id)))"
)


def todo_days(conn: sqlite3.Connection) -> int:
    row = conn.execute("SELECT value FROM setting WHERE key = 'todo.days'").fetchone()
    return TODO_DAYS_DEFAULT if row is None else int(row[0])


def set_todo_days(conn: sqlite3.Connection, days: int) -> None:
    if days < 0:
        raise ValueError("days must not be negative")
    conn.execute(
        "INSERT INTO setting (key, value) VALUES ('todo.days', ?)"
        " ON CONFLICT (key) DO UPDATE SET value = excluded.value",
        (str(days),),
    )


def _todo_since(conn: sqlite3.Connection, now: int | None) -> int:
    days = todo_days(conn)
    if days == 0:
        return 0
    return (int(time.time()) if now is None else now) - days * 86_400


def todo(
    conn: sqlite3.Connection,
    *,
    limit: int = 10,
    skip: Collection[int] = (),
    now: int | None = None,
) -> tuple[list[int], int]:
    """Oldest transactions still needing a decision (minus ``skip``), and how many there are.

    Only those within the last ``todo_days``; older ones are left alone (they
    can still be found and allocated, e.g. through search).
    """
    where = _NEEDS_DECISION + " AND t.time >= ?"
    args = (FUND_CURRENCY, _todo_since(conn, now))
    total = conn.execute("SELECT count(*)" + where, args).fetchone()[0]
    skipped = set(skip)
    ids: list[int] = []
    for (txn_id,) in conn.execute("SELECT t.id" + where + " ORDER BY t.time, t.id", args):
        if len(ids) >= limit:
            break
        if txn_id not in skipped:
            ids.append(txn_id)
    return ids, int(total)


def stale_count(conn: sqlite3.Connection, *, now: int | None = None) -> int:
    """Unallocated transactions too old to be asked about, except those the owner hid."""
    since = _todo_since(conn, now)
    if since == 0:
        return 0
    return int(
        conn.execute(
            "SELECT count(*)" + _NEEDS_DECISION + " AND t.time < ? AND t.time >= ?",
            (FUND_CURRENCY, since, stale_hidden(conn) or 0),
        ).fetchone()[0]
    )


def stale_hidden(conn: sqlite3.Connection) -> int | None:
    """Old undecided transactions before this time are not mentioned; None: all are."""
    row = conn.execute("SELECT value FROM setting WHERE key = 'stale.hidden'").fetchone()
    return None if row is None else int(row[0])


def hide_stale(conn: sqlite3.Connection, before: int | None) -> None:
    """Stop mentioning them, or (None) mention them again. Nothing else about them changes."""
    with transaction(conn):
        conn.execute("DELETE FROM setting WHERE key = 'stale.hidden'")
        if before is not None:
            conn.execute(
                "INSERT INTO setting (key, value) VALUES ('stale.hidden', ?)", (str(before),)
            )


# --- how it reads ------------------------------------------------------------


def load_txn(conn: sqlite3.Connection, txn_id: int) -> TxnView | None:
    row = conn.execute(
        "SELECT t.id, a.name AS account_name, a.is_jar, t.time, t.description, t.title, t.shown,"
        " t.amount, t.mcc,"
        " t.hold, t.comment, t.draft_note, t.counter_name, t.balance,"
        " (SELECT pa.name FROM txn_link l JOIN txn p"
        "    ON p.id = CASE WHEN l.out_txn_id = t.id THEN l.in_txn_id ELSE l.out_txn_id END"
        "  JOIN account pa ON pa.id = p.account_id"
        "  WHERE (l.out_txn_id = t.id OR l.in_txn_id = t.id)) AS partner_account,"
        " (SELECT p.description FROM txn_link l JOIN txn p"
        "    ON p.id = CASE WHEN l.out_txn_id = t.id THEN l.in_txn_id ELSE l.out_txn_id END"
        "  WHERE (l.out_txn_id = t.id OR l.in_txn_id = t.id)) AS partner_description"
        " FROM txn t JOIN account a ON a.id = t.account_id WHERE t.id = ?",
        (txn_id,),
    ).fetchone()
    if row is None:
        return None
    status = allocation_status(conn, txn_id)
    allocations = tuple(
        _allocation_line(r)
        for r in conn.execute(
            "SELECT al.id, al.amount, f.name AS fund, f.is_settlement, o.name AS owner,"
            " p.name AS person, al.note, c.name AS category"
            " FROM allocation al JOIN fund f ON f.id = al.fund_id"
            " JOIN person o ON o.id = f.owner_id"
            " LEFT JOIN person p ON p.id = al.beneficiary_id"
            " LEFT JOIN category c ON c.id = al.category_id"
            " WHERE al.txn_id = ? ORDER BY al.id",
            (txn_id,),
        )
    )
    settlement_funds = {
        int(r[0])
        for r in conn.execute(
            "SELECT DISTINCT al.fund_id FROM allocation al JOIN fund f ON f.id = al.fund_id"
            " WHERE al.txn_id = ? AND f.is_settlement = 1",
            (txn_id,),
        )
    }
    return TxnView(
        id=row["id"],
        account_name=row["account_name"],
        is_jar=bool(row["is_jar"]),
        time=row["time"],
        description=row["shown"],
        original=None if row["title"] is None else row["description"],
        amount=row["amount"],
        hold=bool(row["hold"]),
        comment=row["comment"],
        status=status.state,
        allocated=status.allocated,
        partner_account=row["partner_account"],
        partner_description=row["partner_description"],
        draft_note=row["draft_note"],
        balance=row["balance"],
        counterparty=_counterparty(row["counter_name"], row["shown"]),
        allocations=allocations,
        settlements=tuple(settlements(conn, fund_ids=settlement_funds)) if settlement_funds else (),
        suggested_category=_suggested_name(conn, txn_id)
        if status.state is AllocationState.UNALLOCATED
        else None,
        hint=_hint(row) if status.state is AllocationState.UNALLOCATED and hints_on(conn) else None,
        bought=bought(conn, txn_id),
    )


def bought(conn: sqlite3.Connection, txn_id: int) -> tuple[str, ...]:
    rows = conn.execute(
        "SELECT i.name FROM receipt_item i JOIN receipt r ON r.id = i.receipt_id"
        " WHERE r.txn_id = ? AND r.status = 'saved' ORDER BY i.id",
        (txn_id,),
    )
    return tuple(r[0] for r in rows)


def _counterparty(name: str | None, description: str) -> str | None:
    name = " ".join((name or "").split())
    return name if name and name.casefold() not in description.casefold() else None


# --- the evening reminder (off by default) -----------------------------------

REMIND_WITHIN = 2 * 3600  # later than this it is not worth it: the service was off


def reminder(conn: sqlite3.Connection) -> str | None:
    """ "HH:MM", Kyiv time, or None when off."""
    row = conn.execute("SELECT value FROM setting WHERE key = 'remind.at'").fetchone()
    return None if row is None else str(row[0])


def set_reminder(conn: sqlite3.Connection, text: str | None, *, now: int) -> None:
    """ "20:30", "20" or None to turn it off; the first one is the next such moment."""
    if text is None:
        conn.execute("DELETE FROM setting WHERE key IN ('remind.at', 'remind.last')")
        return
    match = re.fullmatch(r"(\d{1,2})(?:[:.](\d{2}))?", text.strip())
    if match is None or int(match[1]) > 23 or int(match[2] or 0) > 59:
        raise ParseError("Час — у вигляді 20:30")
    with transaction(conn):
        _set(conn, "remind.at", f"{int(match[1]):02d}:{int(match[2] or 0):02d}")
        _set(conn, "remind.last", str(now))


def _set(conn: sqlite3.Connection, key: str, value: str) -> None:
    conn.execute(
        "INSERT INTO setting (key, value) VALUES (?, ?)"
        " ON CONFLICT (key) DO UPDATE SET value = excluded.value",
        (key, value),
    )


def reminder_due(conn: sqlite3.Connection, *, now: int) -> int:
    """How many operations to remind about right now; 0: nothing to send."""
    at = reminder(conn)
    if at is None:
        return 0
    hour, minute = map(int, at.split(":"))
    today = datetime.fromtimestamp(now, LOCAL_TZ)
    moment = int(today.replace(hour=hour, minute=minute, second=0, microsecond=0).timestamp())
    last = int(conn.execute("SELECT value FROM setting WHERE key = 'remind.last'").fetchone()[0])
    if not moment <= now < moment + REMIND_WITHIN or last >= moment:
        return 0
    return todo(conn, limit=0, now=now)[1]


def mark_reminded(conn: sqlite3.Connection, *, now: int) -> None:
    _set(conn, "remind.last", str(now))


def hints_on(conn: sqlite3.Connection) -> bool:
    row = conn.execute("SELECT value FROM setting WHERE key = 'bot.hints'").fetchone()
    return row is None or row[0] != "0"


def set_hints(conn: sqlite3.Connection, on: bool) -> None:
    conn.execute(
        "INSERT INTO setting (key, value) VALUES ('bot.hints', ?)"
        " ON CONFLICT (key) DO UPDATE SET value = excluded.value",
        ("1" if on else "0",),
    )


def _hint(row: sqlite3.Row) -> str:
    """One line on how this kind of transaction is usually allocated."""
    if row["partner_account"]:
        return "Між своїми рахунками: кнопка — фонд, куди пішли гроші (напр. ціль, на яку зняли)."
    transfer = row["mcc"] == TRANSFER_MCC
    if row["amount"] > 0 and transfer:
        return (
            "Від людини на щось чи в борг — напишіть її ім'я."
            " Ваш дохід — <code>особисті #робота</code>."
        )
    if row["amount"] > 0:
        return "Повернення за покупку — так само, як саму покупку; кешбек — <code>#кешбек</code>."
    if transfer:
        return (
            "Повертаєте чи позичаєте людині — її ім'я. Оплата послуги, подарунок,"
            " пожертва — «Особисті» або <code>я #благодійність</code>."
        )
    return (
        "Собі — «Особисті», з коментарем — <code>к: коментар</code>."
        " Частково для когось, хто поверне: ім'я, сума, а далі через кому — <code>я</code>."
    )


def _suggested_name(conn: sqlite3.Connection, txn_id: int) -> str | None:
    category_id = suggest_category(conn, txn_id)
    if category_id is None:
        return None
    return conn.execute("SELECT name FROM category WHERE id = ?", (category_id,)).fetchone()[0]


def _allocation_line(r: sqlite3.Row) -> AllocationLine:
    settlement = bool(r["is_settlement"])
    return AllocationLine(
        label=r["owner"] if settlement else r["fund"],
        amount=int(r["amount"]),
        settlement=settlement,
        beneficiary=None if settlement else r["person"],
        note=r["note"],
        category=r["category"],
        id=int(r["id"]),
    )


def describe_allocation(a: AllocationLine) -> str:
    label = ("👤 " if a.settlement else "") + html.escape(a.label)
    extra = ", ".join(x for x in (a.beneficiary, a.note) if x)
    tail = f" ({html.escape(extra)})" if extra else ""
    category = f" · {html.escape(a.category)}" if a.category else ""
    return f"{label} {format_money(abs(a.amount))}{category}{tail}"


def describe_allocations(view: TxnView) -> str:
    return "; ".join(describe_allocation(a) for a in view.allocations)


def settlement_line(s: Settlement) -> str:
    """ "Мама: ви винні 30,00 ₴" (gender-neutral on purpose)."""
    name = html.escape(s.person)
    if s.balance > 0:
        return f"👤 {name}: ви винні <b>{format_money(s.balance)}</b>"
    if s.balance < 0:
        return f"👤 {name}: винні вам <b>{format_money(-s.balance)}</b>"
    return f"👤 {name}: розрахувалися ✓"


def day(at: int) -> str:
    """With the year, unless it is this very month."""
    then, today = (datetime.fromtimestamp(t, LOCAL_TZ) for t in (at, time.time()))
    this_month = (then.year, then.month) == (today.year, today.month)
    return then.strftime("%d.%m" if this_month else "%d.%m.%Y")


def moment(at: int) -> str:
    return f"{day(at)}, {datetime.fromtimestamp(at, LOCAL_TZ):%H:%M}"


def render_receipt(conn: sqlite3.Connection, receipt: StoredReceipt) -> str:
    """HTML text about a receipt read from a photo sent to the bot."""
    if receipt.status == "failed":
        return f"⚠️ {receipt.error} Якщо надсилали стисненим — надішліть файлом."
    head = ["🧾"]
    if shop := receipt_name(conn, receipt):
        head.append(f"<b>{html.escape(shop)}</b>")
    if receipt.printed_at:
        head.append(moment(receipt.printed_at))
    lines = [" ".join(head)]
    lines += [f"• {html.escape(i.name or '?')} — {format_money(i.amount)}" for i in receipt.items]
    if receipt.total is not None:
        lines.append(f"Разом: <b>{format_money(receipt.total)}</b>")
    if receipt.status == "saved":
        return "\n".join([*lines, "✓ Додано до платежу"])
    if not receipt.items:
        lines.append("Покупок на ньому не видно, впишіть їх у застосунку.")
    elif receipt.missing:
        lines.append(
            f"⚠️ Позиції не сходяться з підсумком на {format_money(abs(receipt.missing))}:"
            " щось прочитано неправильно, виправте в застосунку."
        )
    elif not receipt.ready:
        lines.append("⚠️ Не все прочиталося, доповніть у застосунку.")
    elif receipt.txn_id is None:
        found = len(matches(conn, receipt))
        lines.append(
            "Платежу на цю суму не знайшов."
            if not found
            else "Цей платіж?"
            if found == 1
            else "Який із платежів?"
        )
    if like := similar(conn, receipt):
        of = like[0]
        seen = " ".join(
            filter(None, [receipt_name(conn, of), of.printed_at and moment(of.printed_at)])
        )
        lines.append(
            f"❓ Схожий чек уже є: {html.escape(seen or 'на ту саму суму')}."
            " Якщо це він, об'єднайте їх у застосунку."
        )
    return "\n".join(lines)


MAX_BOUGHT = 5  # items of a receipt named in a message


def render(view: TxnView) -> str:
    """HTML text of a transaction message."""
    icon = "💰" if view.amount > 0 else "💸"
    if view.partner_account:
        icon = "🏦"
    lines = [
        f"{icon} <b>{format_money(view.amount, sign=True)}</b> · {html.escape(view.description)}",
        f"<i>{moment(view.time)} · {html.escape(view.account_name)}</i>",
    ]
    if view.partner_account:
        lines.append(f"Переказ між своїми рахунками: {html.escape(view.partner_account)}")
    if view.hold:
        lines.append("⏳ ще не проведено банком — сума може змінитися")
    if view.comment:
        lines.append(f"💬 {html.escape(view.comment)}")
    if view.draft_note:
        lines.append(f"📝 {html.escape(view.draft_note)}")
    if view.bought:
        more = len(view.bought) - MAX_BOUGHT
        listed = ", ".join(view.bought[:MAX_BOUGHT]) + (f" і ще {more}" if more > 0 else "")
        lines.append(f"🧾 {html.escape(listed)}")
    if view.status is AllocationState.CANCELLED:
        lines.append("❌ Банк скасував цю операцію — вона не враховується")
    elif view.suggested_category:
        lines.append(f"🏷 {html.escape(view.suggested_category)}")
    if view.hint:
        lines.append(f"<i>💡 {view.hint} /guide — шпаргалка</i>")
    if view.status is AllocationState.BALANCED:
        lines.append("✓ " + describe_allocations(view))
        lines.extend(settlement_line(s) for s in view.settlements)
    elif view.status is AllocationState.UNBALANCED:
        lines.append(
            f"⚠️ Сума змінилась: розподілено {format_money(abs(view.allocated))}"
            f" з {format_money(abs(view.amount))}. Розподіліть заново."
        )
    return "\n".join(lines)


def fund_choices(conn: sqlite3.Connection) -> list[FundChoice]:
    """Open funds in the order the keyboard shows them; settlements are reached by name."""
    order = {
        FundKind.PERSONAL: 0,
        FundKind.ALLOWANCE: 1,
        FundKind.TARGET: 2,
        FundKind.SAVINGS: 3,
        FundKind.EXTERNAL: 4,
    }
    rows = conn.execute(
        "SELECT id, name, kind, is_emergency FROM fund WHERE status = 'open' AND is_settlement = 0"
    ).fetchall()
    funds = [
        FundChoice(r["id"], r["name"], FundKind(r["kind"]), bool(r["is_emergency"])) for r in rows
    ]
    return sorted(funds, key=lambda f: (f.emergency, order[f.kind], f.name.casefold()))


def open_fund(conn: sqlite3.Connection, fund_id: int) -> FundChoice | None:
    """Any open fund, settlements included (for buttons that name one)."""
    r = conn.execute(
        "SELECT f.id, f.name, f.kind, f.is_emergency, f.is_settlement, p.name AS owner"
        " FROM fund f JOIN person p ON p.id = f.owner_id WHERE f.id = ? AND f.status = 'open'",
        (fund_id,),
    ).fetchone()
    if r is None:
        return None
    name = r["owner"] if r["is_settlement"] else r["name"]
    return FundChoice(r["id"], name, FundKind(r["kind"]), bool(r["is_emergency"]))


# --- allocating --------------------------------------------------------------


def allocate_whole(
    conn: sqlite3.Connection,
    txn_id: int,
    fund_id: int,
    *,
    note: str | None = None,
    tag: str | None = None,
) -> None:
    """One tap: the whole amount to one fund, optionally with a note and a category.

    Spending from my own funds is for me; spending from a settlement is for
    that person; from anyone else's fund it is for nobody in particular.
    """
    amount = int(conn.execute("SELECT amount FROM txn WHERE id = ?", (txn_id,)).fetchone()[0])
    beneficiary = None
    if amount < 0:
        owner = conn.execute(
            "SELECT owner_id, is_settlement FROM fund WHERE id = ?", (fund_id,)
        ).fetchone()
        if owner is not None and (owner[1] or owner[0] == self_person(conn)):
            beneficiary = owner[0]
    category = None if tag is None else _resolve_category(conn, tag, amount)
    parts = [AllocationPart(amount, fund_id, beneficiary, category, note=note)]
    apply(conn, txn_id, _keep_note(conn, txn_id, parts))


def _keep_note(
    conn: sqlite3.Connection, txn_id: int, parts: Sequence[AllocationPart]
) -> list[AllocationPart]:
    """Moving a transaction to other funds or people keeps its note, unless a new one is given.

    With the same funds a missing note was removed on purpose.
    """
    old = conn.execute(
        "SELECT fund_id, note FROM allocation WHERE txn_id = ?", (txn_id,)
    ).fetchall()
    notes = {r["note"] for r in old}
    if (
        len(notes) != 1
        or None in notes
        or any(p.note for p in parts)
        or {r["fund_id"] for r in old} == {p.fund_id for p in parts}
    ):
        return list(parts)
    (note,) = notes
    return [replace(p, note=note) for p in parts]


def allocation_text(conn: sqlite3.Connection, txn_id: int) -> str:
    """The current allocation as text to edit: a line per part, read back the same."""
    personal = personal_fund(conn)
    lines = []
    for r in conn.execute(
        "SELECT al.amount, al.fund_id, al.note, f.name AS fund, f.is_settlement, f.is_emergency,"
        " o.name AS owner, c.name AS category"
        " FROM allocation al JOIN fund f ON f.id = al.fund_id JOIN person o ON o.id = f.owner_id"
        " LEFT JOIN category c ON c.id = al.category_id WHERE al.txn_id = ? ORDER BY al.id",
        (txn_id,),
    ):
        if r["fund_id"] == personal:
            name = "я"
        else:
            name = quote(r["owner"] if r["is_settlement"] else r["fund"], name=True)
        whole, frac = divmod(abs(int(r["amount"])), 100)
        words = [
            name + ("!" if r["is_emergency"] else ""),  # it was confirmed before
            f"{whole},{frac:02d}" if frac else str(whole),
            quote(r["note"]) if r["note"] else "",
            "#" + _tag(r["category"]) if r["category"] else "",
        ]
        lines.append(" ".join(w for w in words if w))
    return "\n".join(lines)


def remainder_choices(conn: sqlite3.Connection) -> list[tuple[str, str]]:
    """Who or what may take the rest of an amount: label, and the line that says so."""
    personal, me = personal_fund(conn), self_person(conn)
    funds = [
        (f.name, "я" if f.id == personal else quote(f.name, name=True))
        for f in fund_choices(conn)
        if not f.emergency
    ]
    people = [
        (f"👤 {name}", quote(name, name=True))
        for person, name in sorted(_people(conn), key=lambda p: p[1].casefold())
        if person != me
    ]
    return funds + people


def annotate(
    conn: sqlite3.Connection,
    txn_id: int,
    *,
    note: str | None = None,
    tag: str | None = None,
    part: int | None = None,
) -> None:
    """Change the note (``""`` clears it) and/or the category; the split stays.

    ``part`` is the id of one part; None means the whole transaction.
    """
    amount = int(conn.execute("SELECT amount FROM txn WHERE id = ?", (txn_id,)).fetchone()[0])
    with transaction(conn):
        count = conn.execute(
            "SELECT count(*) FROM allocation WHERE txn_id = ? AND id = coalesce(?, id)",
            (txn_id, part),
        ).fetchone()[0]
        if part is not None and count != 1:
            raise ParseError("Цієї частини вже немає — розподіл змінився")
        if tag is not None:
            category_id = _resolve_category(conn, tag, amount)
            category = get_category(conn, category_id)
            if count > 1 and category is not None and category.deduction:
                # All parts at once would count the whole payment as the deduction.
                raise ParseError(
                    f"Операцію розбито на частини. Яка з них «{category.name}»?"
                    " Виберіть частину в застосунку або напишіть розподіл заново"
                )
            recategorize(conn, txn_id, category_id, part=part)
        if note is not None:
            if count != 1:
                raise ParseError(
                    "Операцію розбито на частини — коментар пишеться до кожної:"
                    " напишіть розподіл заново"
                )
            set_note(conn, txn_id, note or None, part=part)


def allocate_text(conn: sqlite3.Connection, txn_id: int, parts: Sequence[TextPart]) -> None:
    amount = int(conn.execute("SELECT amount FROM txn WHERE id = ?", (txn_id,)).fetchone()[0])
    unnamed = len(parts) == 1 and not parts[0].name and parts[0].remainder
    if unnamed and allocation_status(conn, txn_id).state is AllocationState.BALANCED:
        # "#кафе" or "к: подарунок" on an allocated transaction: the split stays.
        annotate(conn, txn_id, note=parts[0].note, tag=parts[0].tag)
        return
    # One transaction: a settlement opened while resolving names is rolled back
    # with the rest if the text turns out to be wrong.
    with transaction(conn):
        apply(conn, txn_id, _keep_note(conn, txn_id, resolve_parts(conn, amount, parts)))


def apply(conn: sqlite3.Connection, txn_id: int, parts: Sequence[AllocationPart]) -> None:
    """Allocate a transaction; for an own transfer also its unallocated other half.

    The other half stays in its account's home fund: e.g. money taken out of a
    savings jar leaves the savings fund and lands where the owner said.
    """
    parts = [_with_category(conn, p, suggest_category(conn, txn_id), len(parts)) for p in parts]
    with transaction(conn):
        set_allocations(conn, txn_id, parts)
        learn_counterparty(conn, txn_id)
        learn_category(conn, txn_id)
        partner = conn.execute(
            "SELECT p.id, p.amount, a.fund_id FROM txn_link l"
            " JOIN txn p"
            "   ON p.id = CASE WHEN l.out_txn_id = ? THEN l.in_txn_id ELSE l.out_txn_id END"
            " JOIN account a ON a.id = p.account_id"
            " WHERE ? IN (l.out_txn_id, l.in_txn_id)"
            "   AND NOT EXISTS (SELECT 1 FROM allocation WHERE txn_id = p.id)",
            (txn_id, txn_id),
        ).fetchone()
        if partner is not None and partner["fund_id"] is not None:
            set_allocations(
                conn, partner["id"], [AllocationPart(int(partner["amount"]), partner["fund_id"])]
            )


def resolve_parts(
    conn: sqlite3.Connection, total: int, parts: Sequence[TextPart]
) -> list[AllocationPart]:
    """Turn parsed text into allocation parts; raises ParseError with a user-facing message."""
    sign = -1 if total < 0 else 1
    parts = _shares_to_amounts(conn, total, parts)
    known = sum(p.amount for p in parts if p.amount is not None)
    remainder = abs(total) - known
    if any(p.amount is None for p in parts):
        if remainder <= 0:
            raise ParseError(
                f"На залишок нічого не лишається: вказано {format_money(known)}"
                f" з {format_money(abs(total))}"
            )
    elif remainder != 0:
        sums = f"Сума частин {format_money(known)}, а операція {format_money(abs(total))}"
        if remainder > 0:
            raise MissingPartError(f"{sums}: бракує {format_money(remainder)}", remainder)
        raise ParseError(f"{sums}: забагато {format_money(-remainder)}")

    result: list[AllocationPart] = []
    for part in parts:
        fund_id, beneficiary = _resolve_name(conn, part, spending=total < 0)
        amount = remainder if part.amount is None else part.amount
        category = None if part.tag is None else _resolve_category(conn, part.tag, total)
        result.append(AllocationPart(sign * amount, fund_id, beneficiary, category, note=part.note))
    return result


def _shares_to_amounts(
    conn: sqlite3.Connection, total: int, parts: Sequence[TextPart]
) -> list[TextPart]:
    """Percentages -> kopiyky.

    Half a kopiyka goes to the other person, as when monobank splits a bill:
    of 226.75 they pay 113.38 and the owner 113.37, so that their transfer
    settles the debt exactly.
    """
    if all(p.percent is None for p in parts):
        return list(parts)
    result = []
    mine: list[int] = []  # indexes of shares that are not another person's
    for i, part in enumerate(parts):
        if part.percent is None:
            result.append(part)
            continue
        fund_id, _ = _resolve_name(conn, part, spending=total < 0)
        theirs = conn.execute("SELECT is_settlement FROM fund WHERE id = ?", (fund_id,)).fetchone()
        exact = abs(total) * part.percent  # in 1/10000 of a kopiyka
        amount = (exact + (5_000 if theirs[0] else 4_999)) // 10_000
        if not theirs[0]:
            mine.append(i)
        result.append(replace(part, amount=amount, percent=None))
    if sum(p.percent or 0 for p in parts) == 10_000 and all(p.percent for p in parts):
        # 100 % is the whole: what rounding left over goes to the owner's share.
        i = mine[0] if mine else len(result) - 1
        left = abs(total) - sum(p.amount or 0 for p in result)
        result[i] = replace(result[i], amount=(result[i].amount or 0) + left)
    if any(p.amount is not None and p.amount <= 0 for p in result):
        raise ParseError("Частка менша за копійку")
    return result


def _resolve_category(conn: sqlite3.Connection, tag: str, total: int) -> int:
    kind = CategoryKind.INCOME if total > 0 else CategoryKind.EXPENSE
    try:
        found = find_category(conn, tag, kind=kind)
    except AmbiguousCategoryError as exc:
        options = ", ".join(f"«{o}»" for o in exc.options)
        raise ParseError(f"#{tag} підходить до кількох категорій: {options}") from None
    except CategoryNotFoundError:
        raise UnknownNameError(tag, f"Немає категорії «{tag}».", kind="category") from None
    if found.kind is not kind:
        what = "доходів" if found.kind is CategoryKind.INCOME else "витрат"
        raise ParseError(f"«{found.name}» — категорія {what}, а це не та операція")
    return found.id


def _resolve_name(
    conn: sqlite3.Connection, part: TextPart, *, spending: bool
) -> tuple[int, int | None]:
    """A name in the text -> (fund, beneficiary).

    A fund name means that fund. A person's name means their settlement: money
    from them or spent for them is on their account. The owner's own name and
    "я" mean the personal fund.
    """
    me = self_person(conn)
    name = part.name.casefold()
    if not name or name in _SELF_ALIASES:
        return personal_fund(conn), (me if spending else None)

    funds = [(f.id, f.name, f.emergency) for f in fund_choices(conn)]
    people = _people(conn)
    for match in (_exact, _prefix, _contains):
        fund_hits = [f for f in funds if match(name, f[1])]
        person_hits = [p for p in people if match(name, p[1])]
        if len(fund_hits) + len(person_hits) > 1:
            options = ", ".join(f"«{x[1]}»" for x in (*fund_hits, *person_hits))
            raise ParseError(f"«{part.name}» підходить до кількох: {options}. Уточніть назву.")
        if fund_hits:
            fund_id, fund_name, emergency = fund_hits[0]
            if emergency and not part.confirmed:
                raise ParseError(
                    f"«{fund_name}» — на крайній випадок. Щоб підтвердити,"
                    f" напишіть «{part.name}! …»"
                )
            owner = conn.execute("SELECT owner_id FROM fund WHERE id = ?", (fund_id,)).fetchone()[0]
            return fund_id, (me if spending and owner == me else None)
        if person_hits:
            person = person_hits[0][0]
            if person == me:
                return personal_fund(conn), (me if spending else None)
            return settlement_fund(conn, person), (person if spending else None)
    raise UnknownNameError(
        part.name,
        f"Не знайшов фонд чи людину «{part.name}». Фонди: " + ", ".join(f"«{f[1]}»" for f in funds),
    )


def _with_category(
    conn: sqlite3.Connection, part: AllocationPart, suggested: int | None, count: int
) -> AllocationPart:
    """A part without a category gets the one its note names, or the suggested one."""
    if part.category_id is not None:
        return part
    if part.note:
        kind = CategoryKind.INCOME if part.amount > 0 else CategoryKind.EXPENSE
        named = named_exactly(conn, part.note, kind)
        if named is not None:
            return replace(part, category_id=named.id)
    if suggested is None:
        return part
    category = get_category(conn, suggested)
    if count > 1 and category is not None and category.deduction:
        return part  # one part of a split may be the deduction; which one is not a guess
    return replace(part, category_id=suggested)


def comment_split(conn: sqlite3.Connection, txn_id: int) -> list[AllocationPart]:
    """A split the payment's own comment spells out ("Десятина 100₴ + Цдака 20₴").

    Only a proposal, and only when the amounts add up and at least one name is
    a category. A name that is not becomes the note of its part.
    """
    row = conn.execute(
        "SELECT amount, comment, description FROM txn WHERE id = ?", (txn_id,)
    ).fetchone()
    total = int(row["amount"])
    if total >= 0:
        return []
    for text in (row["comment"], row["description"]):
        named = parse_comment(text or "")
        if not named or sum(amount for _, amount in named) != -total:
            continue
        found = [named_exactly(conn, name, CategoryKind.EXPENSE) for name, _ in named]
        if not any(found):
            continue
        fund, me = personal_fund(conn), self_person(conn)
        return [
            AllocationPart(-amount, fund, me, c.id if c else None, note=None if c else name)
            for (name, amount), c in zip(named, found, strict=True)
        ]
    return []


def comment_split_label(conn: sqlite3.Connection, parts: Sequence[AllocationPart]) -> str:
    def name(part: AllocationPart) -> str:
        category = None if part.category_id is None else get_category(conn, part.category_id)
        return category.name if category is not None else part.note or ""

    return " + ".join(f"{name(p)} {format_money(-p.amount)}" for p in parts)


def new_fund(conn: sqlite3.Connection, typed: str) -> int:
    """A new target fund of the owner's, named as typed."""
    me = self_person(conn)
    if me is None:
        raise LedgerError("спершу налаштуйте власника (kalyta-admin setup)")
    return create_fund(conn, person_name(typed), me, FundKind.TARGET)


def new_category(conn: sqlite3.Connection, typed: str, txn_id: int) -> int:
    """A category of the transaction's kind (income or expense), named as typed."""
    amount = conn.execute("SELECT amount FROM txn WHERE id = ?", (txn_id,)).fetchone()[0]
    kind = CategoryKind.INCOME if amount > 0 else CategoryKind.EXPENSE
    return add_category(conn, category_name(typed), kind)


def category_name(typed: str) -> str:
    """ "кава_вдома" -> "Кава вдома"."""
    return person_name(typed.replace("_", " "))


def person_name(typed: str) -> str:
    """How a typed name is stored: "мама" -> "Мама"."""
    cleaned = " ".join(typed.split())
    return cleaned[:1].upper() + cleaned[1:]


def _people(conn: sqlite3.Connection) -> list[tuple[int, str]]:
    return [(r["id"], r["name"]) for r in conn.execute("SELECT id, name FROM person")]


def find_person(conn: sqlite3.Connection, name: str) -> int:
    """A person other than the owner, by exact, then prefix, then partial name."""
    needle = name.strip().casefold()
    me = self_person(conn)
    people = [p for p in _people(conn) if p[0] != me]
    for match in (_exact, _prefix, _contains):
        hits = [p for p in people if match(needle, p[1])]
        if len(hits) > 1:
            options = ", ".join(f"«{p[1]}»" for p in hits)
            raise ParseError(f"«{name}» підходить до кількох: {options}. Уточніть ім'я.")
        if hits:
            return int(hits[0][0])
    raise UnknownNameError(name, f"Не знаю людини «{name}».")


def _exact(needle: str, name: str) -> bool:
    return name.casefold() == needle


def _prefix(needle: str, name: str) -> bool:
    return name.casefold().startswith(needle)


def _contains(needle: str, name: str) -> bool:
    return needle in name.casefold()


# --- message <-> transaction -------------------------------------------------


class MessageRole(StrEnum):
    TXN = "txn"  # a transaction message: stays and shows the result
    PROMPT = "prompt"  # "write the split": removed once answered
    ASIDE = "aside"  # a reply, an error, an offer: removed once decided


@dataclass(frozen=True, slots=True)
class MessageTarget:
    txn_id: int
    origin: int | None  # the transaction message to update after a decision
    role: MessageRole = MessageRole.TXN


def remember_message(
    conn: sqlite3.Connection,
    chat_id: int,
    message_id: int,
    txn_id: int,
    *,
    role: MessageRole = MessageRole.TXN,
    origin: int | None = None,
) -> None:
    conn.execute(
        "INSERT OR REPLACE INTO bot_message (chat_id, message_id, txn_id, role, origin_id)"
        " VALUES (?, ?, ?, ?, ?)",
        (chat_id, message_id, txn_id, role.value, origin),
    )


def message_target(conn: sqlite3.Connection, chat_id: int, message_id: int) -> MessageTarget | None:
    row = conn.execute(
        "SELECT txn_id, role, origin_id FROM bot_message WHERE chat_id = ? AND message_id = ?",
        (chat_id, message_id),
    ).fetchone()
    if row is None:
        return None
    origin = message_id if row["role"] == MessageRole.TXN else row["origin_id"]
    return MessageTarget(int(row["txn_id"]), origin, MessageRole(row["role"]))


def take_prompts(conn: sqlite3.Connection, chat_id: int) -> list[int]:
    """Every open prompt in a chat, forgotten here; the caller deletes them.

    Only one prompt should be open at a time: with several, the client may put
    the owner's answer under an old one, i.e. under another transaction.
    """
    with transaction(conn):
        ids = [
            int(r[0])
            for r in conn.execute(
                "SELECT message_id FROM bot_message WHERE chat_id = ? AND role = 'prompt'",
                (chat_id,),
            )
        ]
        conn.execute("DELETE FROM bot_message WHERE chat_id = ? AND role = 'prompt'", (chat_id,))
    return ids


def txn_for_message(conn: sqlite3.Connection, chat_id: int, message_id: int) -> int | None:
    target = message_target(conn, chat_id, message_id)
    return None if target is None else target.txn_id


def txn_messages(conn: sqlite3.Connection, chat_id: int, txn_id: int) -> list[int]:
    """Messages that show a transaction (its announcement, a /todo queue on it)."""
    return [
        int(r[0])
        for r in conn.execute(
            "SELECT message_id FROM bot_message"
            " WHERE chat_id = ? AND txn_id = ? AND role = 'txn' ORDER BY message_id",
            (chat_id, txn_id),
        )
    ]


def take_asides(conn: sqlite3.Connection, chat_id: int, txn_id: int) -> list[int]:
    """Prompts and asides of a transaction, forgotten here; the caller deletes them."""
    with transaction(conn):
        ids = [
            int(r[0])
            for r in conn.execute(
                "SELECT message_id FROM bot_message"
                " WHERE chat_id = ? AND txn_id = ? AND role <> 'txn' ORDER BY message_id",
                (chat_id, txn_id),
            )
        ]
        conn.execute(
            "DELETE FROM bot_message WHERE chat_id = ? AND txn_id = ? AND role <> 'txn'",
            (chat_id, txn_id),
        )
    return ids


def result_summary(view: TxnView) -> str:
    """One block saying how a transaction was just allocated (for the /todo queue)."""
    lines = [
        f"✓ {html.escape(view.description)} {format_money(view.amount, sign=True)}: "
        + describe_allocations(view)
    ]
    lines.extend(settlement_line(s) for s in view.settlements)
    return "\n".join(lines)


# --- reports -----------------------------------------------------------------

MONTHS = (
    "січень", "лютий", "березень", "квітень", "травень", "червень",
    "липень", "серпень", "вересень", "жовтень", "листопад", "грудень",
)  # fmt: skip


def month_bounds(year: int, month: int) -> tuple[int, int]:
    """[start, end) of a calendar month in Kyiv time, as Unix seconds."""
    start = datetime(year, month, 1, tzinfo=LOCAL_TZ)
    end = datetime(year + month // 12, month % 12 + 1, 1, tzinfo=LOCAL_TZ)
    return int(start.timestamp()), int(end.timestamp())


def parse_month(text: str, *, now: int) -> tuple[int, int]:
    """ "" -> this month; "2026-11" / "11.2026" / "11" -> that month."""
    today = datetime.fromtimestamp(now, LOCAL_TZ)
    text = text.strip()
    if not text:
        return today.year, today.month
    try:
        if "-" in text:
            year, month = (int(x) for x in text.split("-", 1))
        elif "." in text:
            month, year = (int(x) for x in text.split(".", 1))
        else:
            month, year = int(text), today.year
            if month > today.month:
                year -= 1  # "11" in January means last November
    except ValueError:
        raise ParseError("Місяць: /month, /month 11 або /month 2026-11") from None
    if not 1 <= month <= 12 or not 2000 <= year <= 2100:
        raise ParseError("Місяць: /month, /month 11 або /month 2026-11")
    return year, month


# The owner's own money (not settlements, not others' funds), no own transfers,
# no cancelled holds.
MINE = (
    " FROM allocation al JOIN txn t ON t.id = al.txn_id JOIN fund f ON f.id = al.fund_id"
    " LEFT JOIN category c ON c.id = al.category_id"
    " WHERE f.owner_id = ? AND f.is_settlement = 0 AND t.cancelled_at IS NULL"
    "   AND t.time >= ? AND t.time < ?"
    "   AND NOT EXISTS (SELECT 1 FROM txn_link l WHERE l.out_txn_id = t.id OR l.in_txn_id = t.id)"
)


@dataclass(frozen=True, slots=True)
class CategoryTotal:
    id: int | None  # None: no category
    name: str
    total: int  # positive


@dataclass(frozen=True, slots=True)
class MonthTotals:
    year: int
    month: int
    expense: list[CategoryTotal]  # largest first
    income: list[CategoryTotal]
    held: int  # spent from other people's money and settlements

    @property
    def title(self) -> str:
        return month_title(self.year, self.month)


def month_title(year: int, month: int) -> str:
    return f"{MONTHS[month - 1].capitalize()} {year}"


def month_totals(conn: sqlite3.Connection, year: int, month: int) -> MonthTotals:
    me = self_person(conn)
    start, end = month_bounds(year, month)
    groups: dict[str, list[CategoryTotal]] = {}
    for key, sign in (("expense", "<"), ("income", ">")):
        rows = conn.execute(
            "SELECT c.id, coalesce(c.name, 'Без категорії') AS name, sum(al.amount) AS total"
            + MINE
            + f" AND al.amount {sign} 0 GROUP BY c.id ORDER BY abs(sum(al.amount)) DESC",
            (me, start, end),
        ).fetchall()
        groups[key] = [CategoryTotal(r["id"], r["name"], abs(int(r["total"]))) for r in rows]
    held = conn.execute(
        "SELECT coalesce(sum(-al.amount), 0) FROM allocation al JOIN txn t ON t.id = al.txn_id"
        " JOIN fund f ON f.id = al.fund_id"
        " WHERE al.amount < 0 AND f.owner_id <> ? AND t.cancelled_at IS NULL"
        "   AND t.time >= ? AND t.time < ?",
        (me, start, end),
    ).fetchone()[0]
    return MonthTotals(year, month, groups["expense"], groups["income"], int(held))


@dataclass(frozen=True, slots=True)
class CategoryEntry:
    txn_id: int
    part: int  # allocation id
    time: int
    description: str
    note: str | None
    amount: int


def month_category(
    conn: sqlite3.Connection, year: int, month: int, category_id: int | None, *, income: bool
) -> list[CategoryEntry]:
    """The parts behind one line of ``month_totals``, latest first."""
    rows = conn.execute(
        "SELECT t.id AS txn_id, al.id AS part, t.time, t.shown AS description, al.note, al.amount"
        + MINE
        + f" AND al.amount {'>' if income else '<'} 0 AND al.category_id IS ?"
        " ORDER BY t.time DESC, al.id DESC",
        (self_person(conn), *month_bounds(year, month), category_id),
    )
    return [CategoryEntry(**dict(r)) for r in rows]


def month_report(conn: sqlite3.Connection, year: int, month: int) -> str:
    totals = month_totals(conn, year, month)
    lines = [f"<b>{totals.title}</b>"]
    for title, rows in (("Витрати", totals.expense), ("Доходи", totals.income)):
        lines.append(f"\n<b>{title}: {format_money(sum(r.total for r in rows))}</b>")
        lines.extend(f"{html.escape(r.name)}: {format_money(r.total)}" for r in rows)
        if not rows:
            lines.append("—")
    if totals.held:
        lines.append(f"\nВитрачено з чужих грошей і розрахунків: {format_money(totals.held)}")
    _, pending = todo(conn, limit=0)
    if pending:
        lines.append(f"\nНерозподілених операцій (усього): {pending} — /todo")
    return "\n".join(lines)


def find_report(conn: sqlite3.Connection, query: str, *, limit: int = 15) -> str:
    needle = " ".join(query.split()).casefold()
    if len(needle) < 2:
        return "Що шукати? Наприклад: <code>/find лампа</code>"
    rows = conn.execute(
        "SELECT t.id, t.time, t.amount, t.description, coalesce(t.comment, '') AS comment,"
        " coalesce((SELECT group_concat(coalesce(al.note, ''), ' ') FROM allocation al"
        "           WHERE al.txn_id = t.id), '') || ' ' || coalesce(t.draft_note, '')"
        " || ' ' || coalesce(t.title, '')"
        " || ' ' || coalesce((SELECT group_concat(i.name, ' ') FROM receipt_item i"
        "   JOIN receipt r ON r.id = i.receipt_id WHERE r.txn_id = t.id), '') AS notes"
        " FROM txn t ORDER BY t.time DESC, t.id DESC"
    ).fetchall()
    hits = [
        r for r in rows if needle in f"{r['description']} {r['comment']} {r['notes']}".casefold()
    ]
    if not hits:
        return f"Нічого не знайшов за «{html.escape(query.strip())}»"
    lines = [f"<b>Знайдено: {len(hits)}</b>" + (f", останні {limit}" if len(hits) > limit else "")]
    for r in hits[:limit]:
        view = load_txn(conn, int(r["id"]))
        assert view is not None
        when = datetime.fromtimestamp(view.time, LOCAL_TZ).strftime("%d.%m.%y")
        if view.status is AllocationState.BALANCED:
            state = describe_allocations(view)
        elif view.status is AllocationState.CANCELLED:
            state = "скасовано банком"
        else:
            state = "не розподілено"
        comment = f" 💬 {html.escape(view.comment)}" if view.comment else ""
        lines.append(
            f"{when} <b>{format_money(view.amount, sign=True)}</b>"
            f" {html.escape(view.description)}{comment} — {state}"
        )
    return "\n".join(lines)


@dataclass(frozen=True, slots=True)
class SettlementEvent:
    time: int
    amount: int  # > 0: I took the person's money (owe more); < 0: the other way
    what: str
    note: str | None
    running: int  # the balance after this event
    txn_id: int | None  # None: a debt recorded without money moving


def settlement_events(
    conn: sqlite3.Connection, person_id: int
) -> tuple[Settlement, list[SettlementEvent]]:
    """A person's settlement and everything that moved it, oldest first."""
    fund_id = settlement_fund(conn, person_id)
    (state,) = settlements(conn, fund_ids={fund_id})
    rows = conn.execute(
        "SELECT t.time AS time, al.amount AS amount, t.shown AS what, al.note AS note,"
        "       t.id AS txn_id"
        " FROM allocation al JOIN txn t ON t.id = al.txn_id WHERE al.fund_id = ?"
        " UNION ALL"
        " SELECT time, CASE WHEN to_fund_id = ? THEN amount ELSE -amount END,"
        "        'без руху грошей', note, NULL"
        " FROM fund_transfer WHERE ? IN (from_fund_id, to_fund_id)"
        " ORDER BY time",
        (fund_id, fund_id, fund_id),
    ).fetchall()
    running = 0
    events = []
    for r in rows:
        running += int(r["amount"])
        events.append(
            SettlementEvent(r["time"], int(r["amount"]), r["what"], r["note"], running, r["txn_id"])
        )
    return state, events


def settlement_history(conn: sqlite3.Connection, person_id: int, *, limit: int = 20) -> str:
    state, events = settlement_events(conn, person_id)
    lines = [f"<b>Розрахунок: {html.escape(state.person)}</b>"]
    shown: list[str] = []
    for e in events:
        when = datetime.fromtimestamp(e.time, LOCAL_TZ).strftime("%d.%m.%y")
        note = f" ({html.escape(e.note)})" if e.note else ""
        shown.append(
            f"{when} {format_money(e.amount, sign=True)} {html.escape(e.what)}{note}"
            f" → {format_money(e.running, sign=True)}"
        )
    if len(shown) > limit:
        lines.append(f"… ще {len(shown) - limit} раніше")
    lines.extend(shown[-limit:] or ["Ще нічого не було"])
    lines.append("\n" + settlement_line(state))
    lines.append("<i>+ — ви тримаєте гроші людини (винні їй), − — вона винна вам</i>")
    return "\n".join(lines)


@dataclass(frozen=True, slots=True)
class FundEvent:
    txn_id: int | None  # None: moved between funds without a transaction
    time: int
    amount: int
    what: str
    note: str | None
    category: str | None
    undecided: bool  # old and never allocated: counted here as in the account's home fund
    top_ups: int = 0  # automatic jar top-ups from this payment, folded into it


def fund_events(conn: sqlite3.Connection, fund_id: int, *, now: int) -> tuple[int, list[FundEvent]]:
    """What a fund's balance is made of: the opening balance, and events latest first.

    Together they add up to the ``fund_balance`` view.
    """
    opening = conn.execute(
        "SELECT coalesce(sum(o.amount), 0) FROM opening_balance o"
        " JOIN account a ON a.id = o.account_id WHERE a.fund_id = ?",
        (fund_id,),
    ).fetchone()[0]
    days = todo_days(conn)
    rows = conn.execute(
        "SELECT t.id AS txn_id, t.time, al.amount, t.shown AS what, al.note,"
        "       c.name AS category, 0 AS undecided, al.id AS seq"
        " FROM allocation al JOIN txn t ON t.id = al.txn_id"
        " LEFT JOIN category c ON c.id = al.category_id WHERE al.fund_id = :fund"
        " UNION ALL"
        " SELECT NULL, time, CASE WHEN to_fund_id = :fund THEN amount ELSE -amount END,"
        "        'Між фондами', note, NULL, 0, id"
        " FROM fund_transfer WHERE :fund IN (from_fund_id, to_fund_id)"
        " UNION ALL"
        " SELECT t.id, t.time, t.amount, t.shown, t.draft_note, NULL, 1, t.id"
        " FROM txn t JOIN account a ON a.id = t.account_id"
        " WHERE a.fund_id = :fund AND t.cancelled_at IS NULL AND t.time < :stale"
        "   AND NOT EXISTS (SELECT 1 FROM allocation al WHERE al.txn_id = t.id)"
        " ORDER BY time DESC, seq DESC",
        {"fund": fund_id, "stale": now - days * 86_400 if days else 0},
    ).fetchall()
    here = {r["txn_id"] for r in rows}
    parent_of = {c: p for c, p in automatic_top_ups(conn).items() if c in here}
    folded: dict[int, int] = {}
    for r in rows:
        if r["txn_id"] in parent_of:
            parent = parent_of[r["txn_id"]]
            folded[parent] = folded.get(parent, 0) + int(r["amount"])
    # The payment itself may be undecided or on another fund: one line for its top-ups.
    apart = [
        FundEvent(p["id"], p["time"], folded.pop(p["id"]), p["what"], "на банки", None, False)
        for p in (
            conn.execute(
                "SELECT id, time, shown AS what FROM txn WHERE id = ?", (parent,)
            ).fetchone()
            for parent in set(folded) - here
        )
    ]
    events = [
        FundEvent(
            r["txn_id"],
            r["time"],
            int(r["amount"]),
            r["what"],
            r["note"],
            r["category"],
            bool(r["undecided"]),
            folded.pop(r["txn_id"], 0),  # a split payment: once
        )
        for r in rows
        if r["txn_id"] not in parent_of
    ]
    # Stable: equal moments keep the order of the query.
    return int(opening), sorted([*events, *apart], key=lambda e: -e.time)


def _period_line(
    conn: sqlite3.Connection,
    cfg: deduction.DeductionConfig,
    title: str,
    since: int,
    until: int | None = None,
) -> str:
    income = sum(e.amount for e in deduction.incomes(conn, cfg, since=since, until=until))
    return f"{title}: дохід {format_money(income)} → {format_money(deduction.share(cfg, income))}"


def deduction_report(conn: sqlite3.Connection) -> str:
    st = deduction.status(conn)
    if st is None:
        return (
            "Відрахування (десятина тощо) вимкнене. Увімкнути можна в застосунку"
            " (/app → «Огляд» → «Відрахування») або на сервері:\n"
            "<code>sudo kalyta-admin deduction on --name Десятина --percent 10</code>"
        )
    name = html.escape(st.config.name)
    since = datetime.fromtimestamp(st.config.since, LOCAL_TZ).strftime("%d.%m.%Y")
    lines = [
        f"<b>{name} ({st.config.percent}%)</b> з {since}",
        f"Дохід, що враховується: {format_money(st.income)}",
        f"Нараховано: {format_money(st.accrued)}",
        f"Сплачено: {format_money(st.paid)}",
    ]
    if st.forgiven:
        lines.append(f"Скинуто переплату: {format_money(st.forgiven)}")
    if st.due > 0:
        lines.append(f"<b>До сплати: {format_money(st.due)}</b>")
    elif st.due < 0:
        lines.append(f"<b>Сплачено наперед: {format_money(-st.due)}</b>")
    else:
        lines.append("<b>Сплачено повністю ✓</b>")
    early, early_income = deduction.before_start(conn, st.config)
    if early:
        lines.append(
            f"<i>Доходи до {since} не враховано: {early} на {format_money(early_income)}</i>"
        )
    lines.append("")
    paid = deduction.payments(conn, st.config)
    if paid and st.config.period != "payment":  # else it is the current period below
        last = day(paid[0].time)
        lines.append(_period_line(conn, st.config, f"Після сплати {last}", paid[0].time + 1))
    for back, title in enumerate(deduction.PERIODS[st.config.period]):
        bounds = deduction.span(conn, st.config, int(time.time()), back=back)
        if bounds is not None:
            lines.append(_period_line(conn, st.config, title, *bounds))
    if st.uncategorized:
        lines.append(
            f"\n⚠️ Надходжень без категорії: {st.uncategorized} — вони не враховані."
            " Відповідайте на них хештегом, напр. <code>#робота</code>"
        )
    lines.append(
        f"\nСплата — витрата з категорією <code>#{html.escape(_tag(st.config.name))}</code>"
    )
    return "\n".join(lines)


def start_import(
    conn: sqlite3.Connection, since: str, *, now: int, only: Collection[int] | None = None
) -> int:
    """Queue older history from an ISO date; the caller wakes the import loop."""
    try:
        day = datetime.strptime(since, "%Y-%m-%d").replace(tzinfo=LOCAL_TZ)
    except ValueError:
        raise ParseError("Дата у форматі РРРР-ММ-ДД, напр. 2026-01-01") from None
    if day.timestamp() >= now:
        raise ParseError("Дата має бути в минулому")
    if day.year < 2017:  # before monobank existed: only empty answers, a minute each
        raise ParseError("monobank працює з 2017 року — виберіть пізнішу дату")
    try:
        return history.start(conn, int(day.timestamp()), now=now, only=only)
    except history.ImportRunningError:
        raise ParseError("Імпорт уже триває") from None
    except history.NothingToImportError:
        raise ParseError("Платежі з цієї дати вже завантажено") from None


def import_report(conn: sqlite3.Connection) -> str:
    tasks = history.latest(conn)
    usage = (
        "Завантажити старіші: <code>/import 2026-01-01</code> — усі рахунки з цієї дати."
        " Вибрати рахунки можна в застосунку: «Огляд» → «Імпортувати старіші платежі»."
    )
    if not tasks:
        return usage
    left = sum(t.requests_left for t in tasks)
    marks = {"queued": "⏳", "done": "✓", "failed": "⚠️", "stopped": "⏹"}
    title = "Імпорт триває" if left else "Імпорт завершено"
    if not left and any(t.status == "stopped" for t in tasks):
        title = "Імпорт зупинено"
    lines = [f"<b>{title}</b>: нових операцій {sum(t.operations for t in tasks)}"]
    for t in tasks:
        have = datetime.fromtimestamp(t.done_to, LOCAL_TZ).strftime("%d.%m.%Y")
        error = f" — {html.escape(t.error)}" if t.error else ""
        lines.append(f"{marks[t.status]} {html.escape(t.account)}: є з {have}{error}")
    if left:
        lines.append(
            f"\nЛишилось щонайменше {left} хв (monobank дозволяє запит на хвилину)."
            " Зупинити: <code>/import stop</code> — завантажене лишиться."
        )
    else:
        lines.append(f"\n{usage}")
    return "\n".join(lines)


CASH_USAGE = (
    "<code>/cash 120 кава</code> — витратили, <code>/cash +500 за роботу</code> — отримали."
    " Далі розподіліть, як звичайний платіж."
)


def cash_report(conn: sqlite3.Connection) -> str:
    found = wallet(conn)
    if found is None:
        return "Гаманець вимкнений. Увімкнути: /app → «Огляд» → «Гаманець»."
    return f"💵 У гаманці має бути <b>{format_money(found.balance)}</b>\n{CASH_USAGE}"


def cash_entry(conn: sqlite3.Connection, text: str, *, now: int) -> int:
    """ "120 кава" -> cash spent, "+500 за роботу" -> received; returns the transaction."""
    if wallet(conn) is None:
        raise ParseError("Гаманець вимкнений. Увімкнути: /app → «Огляд» → «Гаманець»")
    first, _, what = text.strip().partition(" ")
    amount = parse_amount(first.lstrip("+-−"))
    if not amount:
        raise ParseError("Формат: /cash 120 кава або /cash +500 за роботу")
    return add_entry(conn, amount if first.startswith("+") else -amount, what, time=now)


def cash_entry_on(
    conn: sqlite3.Connection, amount: int, what: str, day: date | None, *, now: int
) -> int:
    """The same with a day; one before today is written down at its noon."""
    at = now
    if day is not None and day < datetime.fromtimestamp(now, LOCAL_TZ).date():
        found = wallet(conn)
        noon = int(datetime(day.year, day.month, day.day, 12, tzinfo=LOCAL_TZ).timestamp())
        # The day the wallet was opened on counts from that moment.
        opened_then = found and datetime.fromtimestamp(found.since, LOCAL_TZ).date() == day
        at = max(noon, found.since) if found and opened_then else noon
    try:
        return add_entry(conn, amount, what, time=at)
    except BeforeWalletError:
        raise ParseError("Тоді гаманця ще не було: ця готівка вже в початковій сумі") from None


def _tag(name: str) -> str:
    return "_".join(name.split())


def categories_report(conn: sqlite3.Connection) -> str:
    every = categories_list(conn)
    lines = ["<b>Категорії</b> (у тексті — хештегом, «_» замість пробілу)"]
    for kind, title in ((CategoryKind.EXPENSE, "Витрати"), (CategoryKind.INCOME, "Доходи")):
        names = []
        for c in every:
            if c.kind is not kind:
                continue
            mark = " ★" if c.counted else (" ⊕" if c.deduction else "")
            names.append(f"#{html.escape(_tag(c.name))}{mark}")
        lines.append(f"\n<b>{title}:</b> " + ", ".join(names))
    if deduction.config(conn) is not None:
        lines.append("\n★ — враховується для відрахування, ⊕ — сплата відрахування")
    lines.append("Нова категорія з'являється, коли пишете невідомий хештег.")
    return "\n".join(lines)


def debts_report(conn: sqlite3.Connection) -> str:
    open_ones = settlements(conn, nonzero=True)
    if not open_ones:
        return "<b>Розрахунки</b>\nНіхто нікому не винен ✓"
    lines = ["<b>Розрахунки</b>", *(settlement_line(s) for s in open_ones)]
    owe = sum(s.balance for s in open_ones if s.balance > 0)
    owed = -sum(s.balance for s in open_ones if s.balance < 0)
    lines.append(f"\nВи винні: {format_money(owe)} · вам винні: {format_money(owed)}")
    return "\n".join(lines)


def funds_report(conn: sqlite3.Connection) -> str:
    lines = ["<b>Фонди</b>"]
    for fund in fund_choices(conn):
        balance = conn.execute(
            "SELECT balance FROM fund_balance WHERE fund_id = ?", (fund.id,)
        ).fetchone()[0]
        flag = " 🛟" if fund.emergency else ""
        lines.append(f"{html.escape(fund.name)}{flag}: <b>{format_money(balance)}</b>")
    if settlements(conn, nonzero=True):
        lines.append("\nРозрахунки з людьми — /debts")
    _, pending = todo(conn, limit=0)
    if pending:
        lines.append(f"\nЧекають розподілу: {pending} — /todo")
    return "\n".join(lines)
