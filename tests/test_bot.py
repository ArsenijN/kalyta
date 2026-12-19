"""Bot behaviour: announcement rules, text allocation, and routing through real aiogram."""

from __future__ import annotations

import asyncio
import datetime
import sqlite3
from typing import Any

import pytest
from aiogram import Bot
from aiogram.types import Message, Update

from kalyta.bot import logic
from kalyta.bot.app import BotContext, build_dispatcher
from kalyta.bot.parse import ParseError, parse_allocation
from kalyta.ledger import (
    AllocationState,
    FundKind,
    allocation_status,
    create_fund,
    create_person,
    ensure_self_person,
    personal_fund,
    set_account_fund,
)
from kalyta.mono import StatementItem
from kalyta.mono.models import MonoAccount, MonoJar
from kalyta.sync import link_accounts, upsert_statement_item
from kalyta.transfers import process_own_transfers
from tests.mono_fakes import account, item, jar

T0 = 1_900_000_000
OWNER = 100_000_001


@pytest.fixture
def w(conn: sqlite3.Connection) -> dict[str, int]:
    linked = link_accounts(
        conn,
        [
            MonoAccount.from_json(account("card")),
            MonoJar.from_json(jar("j-save", "Чорний день")),
            MonoAccount.from_json(account("eur", currency=978)),
        ],
    )
    card, save, eur = (x.local_id for x in linked)
    me = ensure_self_person(conn, "Я")
    personal = personal_fund(conn)
    set_account_fund(conn, card, personal)
    emergency = create_fund(conn, "Чорний день", me, FundKind.SAVINGS, emergency=True)
    set_account_fund(conn, save, emergency)
    brakes = create_fund(conn, "Гальма", create_person(conn, "Тато"), FundKind.TARGET)
    aunt = create_person(conn, "Тітка")
    return {
        "card": card,
        "save": save,
        "eur": eur,
        "me": me,
        "personal": personal,
        "emergency": emergency,
        "brakes": brakes,
        "aunt": aunt,
    }


def op(
    conn: sqlite3.Connection, account_id: int, op_id: str, t: int, amount: int, **kw: Any
) -> int:
    upsert_statement_item(conn, account_id, StatementItem.from_json(item(op_id, t, amount, **kw)))
    return conn.execute("SELECT id FROM txn WHERE external_id = ?", (op_id,)).fetchone()[0]


def allocations(
    conn: sqlite3.Connection, txn_id: int
) -> list[tuple[int, int, int | None, str | None]]:
    return [
        tuple(r)
        for r in conn.execute(
            "SELECT amount, fund_id, beneficiary_id, note FROM allocation"
            " WHERE txn_id = ? ORDER BY id",
            (txn_id,),
        )
    ]


# --- what gets announced -----------------------------------------------------


def test_purchases_now_transfers_after_settling(
    conn: sqlite3.Connection, w: dict[str, int]
) -> None:
    now = int(conn.execute("SELECT unixepoch()").fetchone()[0])
    shop = op(conn, w["card"], "c1", T0, -15_600, mcc=5411)
    transfer = op(conn, w["card"], "c2", T0, -6_000, mcc=4829)
    assert logic.due_notifications(conn, now=now) == [shop]
    assert logic.due_notifications(conn, now=now + logic.TRANSFER_SETTLE_DELAY) == [shop, transfer]


def test_auto_handled_jar_side_and_foreign_are_silent(
    conn: sqlite3.Connection, w: dict[str, int]
) -> None:
    later = T0 + 10**6
    op(conn, w["eur"], "e1", T0, -2_500)
    # savings withdrawal: the card side is asked, the jar side is not
    out = op(conn, w["save"], "j1", T0 + 100, -20_000, mcc=4829)
    card_side = op(conn, w["card"], "c1", T0 + 101, 20_000, mcc=4829)
    process_own_transfers(conn)
    assert logic.due_notifications(conn, now=later) == [card_side]
    pending = conn.execute("SELECT count(*) FROM txn WHERE notified_at IS NULL").fetchone()[0]
    assert pending == 1  # only the card side waits for its message
    assert out not in logic.todo(conn)[0]


def test_settled_hold_with_changed_amount_is_announced_again(
    conn: sqlite3.Connection, w: dict[str, int]
) -> None:
    t = op(conn, w["card"], "c1", T0, -10_000, hold=True)
    logic.allocate_whole(conn, t, w["personal"])
    logic.mark_notified(conn, t, at=T0)
    op(conn, w["card"], "c1", T0, -10_000, hold=False)  # same amount: stays quiet
    assert conn.execute("SELECT notified_at FROM txn WHERE id = ?", (t,)).fetchone()[0] == T0
    op(conn, w["card"], "c1", T0, -10_250, hold=False)
    assert conn.execute("SELECT notified_at FROM txn WHERE id = ?", (t,)).fetchone()[0] is None
    assert "Сума змінилась" in logic.render(logic.load_txn(conn, t))  # type: ignore[arg-type]


# --- allocating --------------------------------------------------------------


def test_text_split_between_people_and_funds(conn: sqlite3.Connection, w: dict[str, int]) -> None:
    t = op(conn, w["card"], "c1", T0, -90_000)
    logic.allocate_text(conn, t, parse_allocation("тітка 720 лампи, я"))
    assert allocations(conn, t) == [
        (-72_000, w["personal"], w["aunt"], "лампи"),
        (-18_000, w["personal"], w["me"], None),
    ]


def test_income_split_into_funds_by_prefix(conn: sqlite3.Connection, w: dict[str, int]) -> None:
    t = op(conn, w["card"], "c1", T0, 600_000)
    logic.allocate_text(conn, t, parse_allocation("галь 4000, особисті"))
    assert allocations(conn, t) == [
        (400_000, w["brakes"], None, None),
        (200_000, w["personal"], None, None),
    ]


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ("тітка 500", "бракує"),
        ("тітка 700, я 300", "забагато"),
        ("тітка 900, я", "нічого не лишається"),
        ("невідомо 900", "Не знайшов"),
        ("чорний 900", "крайній випадок"),
    ],
)
def test_text_errors_change_nothing(
    conn: sqlite3.Connection, w: dict[str, int], text: str, message: str
) -> None:
    t = op(conn, w["card"], "c1", T0, -90_000)
    with pytest.raises(ParseError, match=message):
        logic.allocate_text(conn, t, parse_allocation(text))
    assert allocations(conn, t) == []


def test_ambiguous_name_is_rejected(conn: sqlite3.Connection, w: dict[str, int]) -> None:
    create_person(conn, "Галина")
    t = op(conn, w["card"], "c1", T0, -1_000)
    with pytest.raises(ParseError, match="кількох"):
        logic.allocate_text(conn, t, parse_allocation("га 10"))


def test_emergency_fund_with_confirmation(conn: sqlite3.Connection, w: dict[str, int]) -> None:
    t = op(conn, w["card"], "c1", T0, -1_000)
    logic.allocate_text(conn, t, parse_allocation("чорний! 10"))
    assert allocations(conn, t) == [(-1_000, w["emergency"], w["me"], None)]


def test_savings_withdrawal_decision_allocates_both_halves(
    conn: sqlite3.Connection, w: dict[str, int]
) -> None:
    out = op(conn, w["save"], "j1", T0, -20_000)
    card_side = op(conn, w["card"], "c1", T0 + 1, 20_000)
    process_own_transfers(conn)
    logic.allocate_whole(conn, card_side, w["personal"])
    assert allocations(conn, card_side) == [(20_000, w["personal"], None, None)]
    assert allocations(conn, out) == [(-20_000, w["emergency"], None, None)]
    assert allocation_status(conn, out).state is AllocationState.BALANCED


def test_one_tap_spending_from_someone_elses_fund_has_no_beneficiary(
    conn: sqlite3.Connection, w: dict[str, int]
) -> None:
    t = op(conn, w["card"], "c1", T0, -389_600)
    logic.allocate_whole(conn, t, w["brakes"])
    assert allocations(conn, t) == [(-389_600, w["brakes"], None, None)]


def test_keyboard_order_puts_emergency_last(conn: sqlite3.Connection, w: dict[str, int]) -> None:
    names = [f.name for f in logic.fund_choices(conn)]
    assert names == ["Особисті", "Гальма", "Чорний день"]


# --- routing through aiogram -------------------------------------------------


class FakeBot(Bot):
    """Records Bot API calls instead of sending them."""

    def __init__(self) -> None:
        super().__init__("123456:" + "A" * 35)
        self.calls: list[tuple[str, str]] = []
        self.next_id = 900

    async def __call__(self, method: Any, request_timeout: int | None = None) -> Any:
        name = type(method).__name__
        self.calls.append((name, getattr(method, "text", None) or ""))
        if name in ("SendMessage", "EditMessageText"):
            self.next_id += 1
            return Message.model_validate(
                {
                    "message_id": self.next_id,
                    "date": datetime.datetime.now(),
                    "chat": {"id": OWNER, "type": "private"},
                    "text": method.text or "x",
                }
            ).as_(self)
        return True


def update(
    n: int,
    *,
    user: int = OWNER,
    text: str | None = None,
    reply_to: int | None = None,
    data: str | None = None,
    message_id: int = 1,
) -> Update:
    sender = {"id": user, "is_bot": False, "first_name": "T"}
    chat = {"id": user, "type": "private"}
    now = datetime.datetime.now()
    if data is not None:
        message = {"message_id": message_id, "date": now, "chat": chat, "text": "x"}
        query = {
            "id": str(n),
            "from": sender,
            "chat_instance": "c",
            "data": data,
            "message": message,
        }
        return Update.model_validate({"update_id": n, "callback_query": query})
    msg: dict[str, Any] = {
        "message_id": 500 + n,
        "date": now,
        "chat": chat,
        "from": sender,
        "text": text,
    }
    if text and text.startswith("/"):
        msg["entities"] = [{"type": "bot_command", "offset": 0, "length": len(text.split()[0])}]
    if reply_to is not None:
        msg["reply_to_message"] = {"message_id": reply_to, "date": now, "chat": chat, "text": "x"}
    return Update.model_validate({"update_id": n, "message": msg})


def run_updates(conn: sqlite3.Connection, owner: int | None, *updates: Update) -> FakeBot:
    bot = FakeBot()
    ctx = BotContext(conn, owner)

    async def go() -> None:
        dp = build_dispatcher(ctx)
        for u in updates:
            await dp.feed_update(bot, u)

    asyncio.run(go())
    return bot


def test_strangers_get_no_answer(conn: sqlite3.Connection, w: dict[str, int]) -> None:
    bot = run_updates(conn, OWNER, update(1, user=42, text="/funds"), update(2, user=42, text="hi"))
    assert bot.calls == []


def test_owner_commands(conn: sqlite3.Connection, w: dict[str, int]) -> None:
    op(conn, w["card"], "c1", T0, -15_600, description="Магазин Колосок")
    bot = run_updates(conn, OWNER, update(1, text="/funds"), update(2, text="/todo"))
    texts = [t for _, t in bot.calls]
    assert "Особисті" in texts[0]
    assert any("Магазин Колосок" in t for t in texts[1:])


def test_todo_is_one_message_that_walks_the_queue(
    conn: sqlite3.Connection, w: dict[str, int]
) -> None:
    first = op(conn, w["card"], "c1", T0, -100, description="Перша")
    second = op(conn, w["card"], "c2", T0 + 1, -200, description="Друга")
    third = op(conn, w["card"], "c3", T0 + 2, -300, description="Третя")
    bot = FakeBot()
    ctx = BotContext(conn, OWNER)

    async def go() -> None:
        dp = build_dispatcher(ctx)
        await dp.feed_update(bot, update(1, text="/todo"))
        (queue_id,) = ctx.queues  # the single /todo message
        await dp.feed_update(bot, update(2, data=f"a:{first}:{w['personal']}", message_id=queue_id))
        await dp.feed_update(bot, update(3, data=f"l:{second}", message_id=queue_id))
        await dp.feed_update(bot, update(4, text="тітка 3", reply_to=queue_id))
        await dp.feed_update(bot, update(5, text="/todo"))

    asyncio.run(go())
    sends = [t for name, t in bot.calls if name == "SendMessage"]
    edits = [t for name, t in bot.calls if name == "EditMessageText"]
    assert len([t for t in sends if t != "…"]) == 1  # only the reply with the result
    assert "Перша" in edits[0]
    assert "Друга" in edits[1]  # after the first was allocated
    assert "Третя" in edits[2]  # "later" skipped the second
    assert "Пропущено 1" in edits[3]  # third allocated by reply; only the skipped one is left
    assert "Друга" in edits[4]  # a new /todo starts over and shows it again
    assert allocation_status(conn, third).state is AllocationState.BALANCED
    assert allocation_status(conn, second).state is AllocationState.UNALLOCATED


def test_button_and_reply_allocate(conn: sqlite3.Connection, w: dict[str, int]) -> None:
    a = op(conn, w["card"], "c1", T0, -15_600)
    b = op(conn, w["card"], "c2", T0 + 5, -90_000)
    logic.remember_message(conn, OWNER, 700, a)
    logic.remember_message(conn, OWNER, 701, b)
    bot = run_updates(
        conn,
        OWNER,
        update(1, data=f"a:{a}:{w['personal']}", message_id=700),
        update(2, text="тітка 720 лампи, я", reply_to=701),
        update(3, text="тітка 1", reply_to=701),  # wrong sum: error, nothing changes
    )
    assert allocation_status(conn, a).state is AllocationState.BALANCED
    assert allocations(conn, b) == [
        (-72_000, w["personal"], w["aunt"], "лампи"),
        (-18_000, w["personal"], w["me"], None),
    ]
    last_text = bot.calls[-1][1]
    assert "⚠️" in last_text
    assert "бракує" in last_text


def test_emergency_button_asks_first(conn: sqlite3.Connection, w: dict[str, int]) -> None:
    t = op(conn, w["card"], "c1", T0, -1_000)
    logic.remember_message(conn, OWNER, 700, t)
    run_updates(conn, OWNER, update(1, data=f"a:{t}:{w['emergency']}", message_id=700))
    assert allocations(conn, t) == []
    run_updates(conn, OWNER, update(2, data=f"e:{t}:{w['emergency']}", message_id=700))
    assert allocations(conn, t) == [(-1_000, w["emergency"], w["me"], None)]


def test_no_owner_configured_answers_nobody(conn: sqlite3.Connection, w: dict[str, int]) -> None:
    bot = run_updates(conn, None, update(1, text="/start"))
    assert bot.calls == []


def test_split_prompt_is_removed_and_origin_updated(
    conn: sqlite3.Connection, w: dict[str, int]
) -> None:
    t = op(conn, w["card"], "c1", T0, -15_000, description="Переказ")
    other = op(conn, w["card"], "c2", T0 + 1, -500, description="Інша")
    logic.remember_message(conn, OWNER, 700, t)
    bot = FakeBot()
    ctx = BotContext(conn, OWNER)

    async def go() -> None:
        dp = build_dispatcher(ctx)
        await dp.feed_update(bot, update(1, text="/todo"))  # queue shows `t` (oldest)
        await dp.feed_update(bot, update(2, data=f"s:{t}", message_id=700))
        (prompt_id,) = ctx.prompt_origin
        await dp.feed_update(bot, update(3, text="особисті 20, особисті", reply_to=prompt_id))

    asyncio.run(go())
    names = [name for name, _ in bot.calls]
    assert "DeleteMessage" in names
    assert not ctx.prompt_origin
    edits = [t for name, t in bot.calls if name == "EditMessageText"]
    assert any("✓" in e and "Переказ" in e for e in edits)  # the original message
    assert "Інша" in edits[-1]  # the open queue moved past the allocated one
    assert allocation_status(conn, other).state is AllocationState.UNALLOCATED


def test_failed_reply_keeps_the_prompt(conn: sqlite3.Connection, w: dict[str, int]) -> None:
    t = op(conn, w["card"], "c1", T0, -15_000)
    logic.remember_message(conn, OWNER, 700, t)
    bot = FakeBot()
    ctx = BotContext(conn, OWNER)

    async def go() -> None:
        dp = build_dispatcher(ctx)
        await dp.feed_update(bot, update(1, data=f"s:{t}", message_id=700))
        (prompt_id,) = ctx.prompt_origin
        await dp.feed_update(bot, update(2, text="особисті 1", reply_to=prompt_id))

    asyncio.run(go())
    assert "DeleteMessage" not in [name for name, _ in bot.calls]
    assert len(ctx.prompt_origin) == 1
