"""Bot behaviour without Telegram: what to announce, how it reads, how text allocates.

Kept free of aiogram so it can be tested directly against the database.
"""

from __future__ import annotations

import html
import sqlite3
from collections.abc import Collection, Sequence
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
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
from kalyta.settlements import (
    TRANSFER_MCC,
    Settlement,
    learn_counterparty,
    settlement_fund,
    settlements,
)

LOCAL_TZ = ZoneInfo("Europe/Kyiv")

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
    settlements: tuple[Settlement, ...] = ()


class UnknownNameError(ParseError):
    """No fund or person by that name; the owner may want to add the person."""

    def __init__(self, name: str, message: str) -> None:
        super().__init__(message)
        self.name = name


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
            "SELECT al.amount, f.name AS fund, f.is_settlement, o.name AS owner,"
            " p.name AS person, al.note"
            " FROM allocation al JOIN fund f ON f.id = al.fund_id"
            " JOIN person o ON o.id = f.owner_id"
            " LEFT JOIN person p ON p.id = al.beneficiary_id"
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
        description=row["description"],
        amount=row["amount"],
        hold=bool(row["hold"]),
        comment=row["comment"],
        status=status.state,
        allocated=status.allocated,
        partner_account=row["partner_account"],
        allocations=allocations,
        settlements=tuple(settlements(conn, fund_ids=settlement_funds)) if settlement_funds else (),
    )


def _describe_allocation(r: sqlite3.Row) -> str:
    if r["is_settlement"]:
        label, extra = "👤 " + html.escape(r["owner"]), r["note"]
    else:
        label = html.escape(r["fund"])
        extra = ", ".join(x for x in (r["person"], r["note"]) if x)
    tail = f" ({html.escape(extra)})" if extra else ""
    return f"{label} {format_money(abs(r['amount']))}{tail}"


def settlement_line(s: Settlement) -> str:
    """ "Мама: ви винні 30,00 ₴" (gender-neutral on purpose)."""
    name = html.escape(s.person)
    if s.balance > 0:
        return f"👤 {name}: ви винні <b>{format_money(s.balance)}</b>"
    if s.balance < 0:
        return f"👤 {name}: винні вам <b>{format_money(-s.balance)}</b>"
    return f"👤 {name}: розрахувалися ✓"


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


def allocate_whole(conn: sqlite3.Connection, txn_id: int, fund_id: int) -> None:
    """One tap: the whole amount to one fund.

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
    apply(conn, txn_id, [AllocationPart(amount, fund_id, beneficiary)])


def allocate_text(conn: sqlite3.Connection, txn_id: int, parts: Sequence[TextPart]) -> None:
    amount = int(conn.execute("SELECT amount FROM txn WHERE id = ?", (txn_id,)).fetchone()[0])
    # One transaction: a settlement opened while resolving names is rolled back
    # with the rest if the text turns out to be wrong.
    with transaction(conn):
        apply(conn, txn_id, resolve_parts(conn, amount, parts))


def apply(conn: sqlite3.Connection, txn_id: int, parts: Sequence[AllocationPart]) -> None:
    """Allocate a transaction; for an own transfer also its unallocated other half.

    The other half stays in its account's home fund: e.g. money taken out of a
    savings jar leaves the savings fund and lands where the owner said.
    """
    with transaction(conn):
        set_allocations(conn, txn_id, parts)
        learn_counterparty(conn, txn_id)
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
    return MessageTarget(int(row["txn_id"]), origin)


def txn_for_message(conn: sqlite3.Connection, chat_id: int, message_id: int) -> int | None:
    target = message_target(conn, chat_id, message_id)
    return None if target is None else target.txn_id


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
        + "; ".join(view.allocations)
    ]
    lines.extend(settlement_line(s) for s in view.settlements)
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
