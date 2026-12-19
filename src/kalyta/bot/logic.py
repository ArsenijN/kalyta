"""Bot behaviour without Telegram: what to announce, how it reads, how text allocates.

Kept free of aiogram so it can be tested directly against the database.
"""

from __future__ import annotations

import html
import sqlite3
from collections.abc import Collection, Sequence
from dataclasses import dataclass
from datetime import datetime
from zoneinfo import ZoneInfo

from kalyta.bot.parse import ParseError, TextPart
from kalyta.db import transaction
from kalyta.ledger import (
    FUND_CURRENCY,
    AllocationPart,
    AllocationState,
    FundKind,
    allocation_status,
    personal_fund,
    self_person,
    set_allocations,
)
from kalyta.money import format_money

LOCAL_TZ = ZoneInfo("Europe/Kyiv")

# Transfers (MCC 4829) wait this long before being announced, so the jar half of
# a card <-> jar transfer can arrive and the pair is recognised as internal.
TRANSFER_SETTLE_DELAY = 150
TRANSFER_MCC = 4829

_SELF_ALIASES = {"я", "мені", "собі", "мене", "мій", "моє"}


@dataclass(frozen=True, slots=True)
class FundChoice:
    id: int
    name: str
    kind: FundKind
    emergency: bool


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
    allocations: tuple[str, ...]


# --- what to announce --------------------------------------------------------


def due_notifications(conn: sqlite3.Connection, *, now: int) -> list[int]:
    """Transactions to tell the owner about; the rest of the due ones are marked silently."""
    rows = conn.execute(
        "SELECT t.id, a.is_jar, a.currency_code, s.status,"
        " EXISTS (SELECT 1 FROM txn_link l WHERE t.id IN (l.out_txn_id, l.in_txn_id)) AS linked"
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
        )
        if silent:
            mark_notified(conn, r["id"], at=now)
        else:
            announce.append(r["id"])
    return announce


def mark_notified(conn: sqlite3.Connection, txn_id: int, *, at: int) -> None:
    conn.execute("UPDATE txn SET notified_at = ? WHERE id = ?", (at, txn_id))


def todo(
    conn: sqlite3.Connection, *, limit: int = 10, skip: Collection[int] = ()
) -> tuple[list[int], int]:
    """Oldest transactions still needing a decision (minus ``skip``), and how many there are."""
    where = (
        " FROM txn t JOIN account a ON a.id = t.account_id"
        " JOIN txn_allocation_status s ON s.txn_id = t.id"
        " WHERE s.status <> 'balanced' AND a.currency_code = ?"
        "   AND NOT (a.is_jar AND EXISTS (SELECT 1 FROM txn_link l"
        "            WHERE t.id IN (l.out_txn_id, l.in_txn_id)))"
    )
    total = conn.execute("SELECT count(*)" + where, (FUND_CURRENCY,)).fetchone()[0]
    skipped = set(skip)
    ids: list[int] = []
    for (txn_id,) in conn.execute(
        "SELECT t.id" + where + " ORDER BY t.time, t.id", (FUND_CURRENCY,)
    ):
        if len(ids) >= limit:
            break
        if txn_id not in skipped:
            ids.append(txn_id)
    return ids, int(total)


# --- how it reads ------------------------------------------------------------


def load_txn(conn: sqlite3.Connection, txn_id: int) -> TxnView | None:
    row = conn.execute(
        "SELECT t.id, a.name AS account_name, a.is_jar, t.time, t.description, t.amount,"
        " t.hold, t.comment,"
        " (SELECT pa.name FROM txn_link l JOIN txn p"
        "    ON p.id = CASE WHEN l.out_txn_id = t.id THEN l.in_txn_id ELSE l.out_txn_id END"
        "  JOIN account pa ON pa.id = p.account_id"
        "  WHERE t.id IN (l.out_txn_id, l.in_txn_id)) AS partner_account"
        " FROM txn t JOIN account a ON a.id = t.account_id WHERE t.id = ?",
        (txn_id,),
    ).fetchone()
    if row is None:
        return None
    status = allocation_status(conn, txn_id)
    allocations = tuple(
        _describe_allocation(r)
        for r in conn.execute(
            "SELECT al.amount, f.name AS fund, p.name AS person, al.note"
            " FROM allocation al JOIN fund f ON f.id = al.fund_id"
            " LEFT JOIN person p ON p.id = al.beneficiary_id"
            " WHERE al.txn_id = ? ORDER BY al.id",
            (txn_id,),
        )
    )
    return TxnView(
        id=row["id"],
        account_name=row["account_name"],
        is_jar=bool(row["is_jar"]),
        time=row["time"],
        description=row["description"],
        amount=row["amount"],
        hold=bool(row["hold"]),
        comment=row["comment"],
        status=status.state,
        allocated=status.allocated,
        partner_account=row["partner_account"],
        allocations=allocations,
    )


def _describe_allocation(r: sqlite3.Row) -> str:
    extra = ", ".join(x for x in (r["person"], r["note"]) if x)
    tail = f" ({html.escape(extra)})" if extra else ""
    return f"{html.escape(r['fund'])} {format_money(abs(r['amount']))}{tail}"


def render(view: TxnView) -> str:
    """HTML text of a transaction message."""
    icon = "💰" if view.amount > 0 else "💸"
    if view.partner_account:
        icon = "🏦"
    when = datetime.fromtimestamp(view.time, LOCAL_TZ).strftime("%d.%m, %H:%M")
    lines = [
        f"{icon} <b>{format_money(view.amount, sign=True)}</b> · {html.escape(view.description)}",
        f"<i>{when} · {html.escape(view.account_name)}</i>",
    ]
    if view.partner_account:
        lines.append(f"Переказ між своїми рахунками: {html.escape(view.partner_account)}")
    if view.hold:
        lines.append("⏳ ще не проведено банком — сума може змінитися")
    if view.comment:
        lines.append(f"💬 {html.escape(view.comment)}")
    if view.status is AllocationState.BALANCED:
        lines.append("✓ " + "; ".join(view.allocations))
    elif view.status is AllocationState.UNBALANCED:
        lines.append(
            f"⚠️ Сума змінилась: розподілено {format_money(abs(view.allocated))}"
            f" з {format_money(abs(view.amount))}. Розподіліть заново."
        )
    return "\n".join(lines)


def fund_choices(conn: sqlite3.Connection) -> list[FundChoice]:
    """Open UAH funds in the order the keyboard shows them."""
    order = {
        FundKind.PERSONAL: 0,
        FundKind.ALLOWANCE: 1,
        FundKind.TARGET: 2,
        FundKind.SAVINGS: 3,
        FundKind.EXTERNAL: 4,
    }
    rows = conn.execute(
        "SELECT id, name, kind, is_emergency FROM fund WHERE status = 'open'"
    ).fetchall()
    funds = [
        FundChoice(r["id"], r["name"], FundKind(r["kind"]), bool(r["is_emergency"])) for r in rows
    ]
    return sorted(funds, key=lambda f: (f.emergency, order[f.kind], f.name.casefold()))


# --- allocating --------------------------------------------------------------


def allocate_whole(conn: sqlite3.Connection, txn_id: int, fund_id: int) -> None:
    """One tap: the whole amount to one fund (spending from own funds is for me)."""
    amount = int(conn.execute("SELECT amount FROM txn WHERE id = ?", (txn_id,)).fetchone()[0])
    beneficiary = None
    if amount < 0:
        owner = conn.execute("SELECT owner_id FROM fund WHERE id = ?", (fund_id,)).fetchone()
        me = self_person(conn)
        if owner is not None and owner[0] == me:
            beneficiary = me
    apply(conn, txn_id, [AllocationPart(amount, fund_id, beneficiary)])


def allocate_text(conn: sqlite3.Connection, txn_id: int, parts: Sequence[TextPart]) -> None:
    amount = int(conn.execute("SELECT amount FROM txn WHERE id = ?", (txn_id,)).fetchone()[0])
    apply(conn, txn_id, resolve_parts(conn, amount, parts))


def apply(conn: sqlite3.Connection, txn_id: int, parts: Sequence[AllocationPart]) -> None:
    """Allocate a transaction; for an own transfer also its unallocated other half.

    The other half stays in its account's home fund: e.g. money taken out of a
    savings jar leaves the savings fund and lands where the owner said.
    """
    with transaction(conn):
        set_allocations(conn, txn_id, parts)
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
    known = sum(p.amount for p in parts if p.amount is not None)
    remainder = abs(total) - known
    if any(p.amount is None for p in parts):
        if remainder <= 0:
            raise ParseError(
                f"На залишок нічого не лишається: вказано {format_money(known)}"
                f" з {format_money(abs(total))}"
            )
    elif remainder != 0:
        more_or_less = "бракує" if remainder > 0 else "забагато"
        raise ParseError(
            f"Сума частин {format_money(known)}, а операція {format_money(abs(total))}:"
            f" {more_or_less} {format_money(abs(remainder))}"
        )

    result: list[AllocationPart] = []
    for part in parts:
        fund_id, beneficiary = _resolve_name(conn, part, spending=total < 0)
        amount = remainder if part.amount is None else part.amount
        result.append(AllocationPart(sign * amount, fund_id, beneficiary, note=part.note))
    return result


def _resolve_name(
    conn: sqlite3.Connection, part: TextPart, *, spending: bool
) -> tuple[int, int | None]:
    me = self_person(conn)
    name = part.name.casefold()
    if not name or name in _SELF_ALIASES:
        return personal_fund(conn), (me if spending else None)

    funds = [(f.id, f.name, f.emergency) for f in fund_choices(conn)]
    people = [(r["id"], r["name"]) for r in conn.execute("SELECT id, name FROM person")]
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
            return personal_fund(conn), person_hits[0][0]
    raise ParseError(
        f"Не знайшов фонд чи людину «{part.name}». Фонди: " + ", ".join(f"«{f[1]}»" for f in funds)
    )


def _exact(needle: str, name: str) -> bool:
    return name.casefold() == needle


def _prefix(needle: str, name: str) -> bool:
    return name.casefold().startswith(needle)


def _contains(needle: str, name: str) -> bool:
    return needle in name.casefold()


# --- message <-> transaction -------------------------------------------------


def remember_message(conn: sqlite3.Connection, chat_id: int, message_id: int, txn_id: int) -> None:
    conn.execute(
        "INSERT OR REPLACE INTO bot_message (chat_id, message_id, txn_id) VALUES (?, ?, ?)",
        (chat_id, message_id, txn_id),
    )


def txn_for_message(conn: sqlite3.Connection, chat_id: int, message_id: int) -> int | None:
    row = conn.execute(
        "SELECT txn_id FROM bot_message WHERE chat_id = ? AND message_id = ?",
        (chat_id, message_id),
    ).fetchone()
    return None if row is None else int(row[0])


def funds_report(conn: sqlite3.Connection) -> str:
    lines = ["<b>Фонди</b>"]
    for fund in fund_choices(conn):
        balance = conn.execute(
            "SELECT balance FROM fund_balance WHERE fund_id = ?", (fund.id,)
        ).fetchone()[0]
        flag = " 🛟" if fund.emergency else ""
        lines.append(f"{html.escape(fund.name)}{flag}: <b>{format_money(balance)}</b>")
    _, pending = todo(conn, limit=0)
    if pending:
        lines.append(f"\nЧекають розподілу: {pending} — /todo")
    return "\n".join(lines)
