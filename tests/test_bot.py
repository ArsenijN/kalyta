"""Bot behaviour: announcement rules, text allocation, and routing through real aiogram."""

from __future__ import annotations

import asyncio
import sqlite3
import time
from datetime import datetime

import pytest

from kalyta.bot import logic
from kalyta.bot.app import COMMANDS, BotContext, build_dispatcher, publish_commands
from kalyta.bot.parse import ParseError, parse_allocation
from kalyta.ledger import (
    AllocationState,
    allocation_status,
    create_person,
    fund_balance,
)
from kalyta.settlements import settlement_fund
from kalyta.transfers import process_own_transfers
from tests.bot_helpers import OWNER, T0, FakeBot, allocations, op, run_updates, update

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
    later = T0 + 10**5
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
    aunt = settlement_fund(conn, w["aunt"])  # a person's name means their settlement
    assert allocations(conn, t) == [
        (-72_000, aunt, w["aunt"], "лампи"),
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
    assert [t for t in sends if t != "…"] == []  # results show up in the queue itself
    assert "Перша" in edits[0]
    assert "Друга" in edits[1]  # after the first was allocated
    assert "✓ Перша" in edits[1]  # with how the previous one went
    assert "Третя" in edits[2]  # "later" skipped the second
    assert "Пропущено 1" in edits[3]  # third allocated by reply; only the skipped one is left
    assert "✓ Третя" in edits[3]
    assert "👤 Тітка: винні вам" in edits[3]
    assert bot.deleted == [504]  # the owner's reply is tidied away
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
        (-72_000, settlement_fund(conn, w["aunt"]), w["aunt"], "лампи"),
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


def test_split_cleans_up_after_itself_even_across_a_restart(
    conn: sqlite3.Connection, w: dict[str, int]
) -> None:
    t = op(conn, w["card"], "c1", T0, -15_000, description="Переказ")
    logic.remember_message(conn, OWNER, 700, t)
    bot = FakeBot()

    async def before_restart() -> int:
        dp = build_dispatcher(BotContext(conn, OWNER))
        await dp.feed_update(bot, update(1, data=f"s:{t}", message_id=700))
        prompt_id = bot.sent[-1]
        await dp.feed_update(bot, update(2, text="особисті 1", reply_to=prompt_id))  # wrong sum
        return prompt_id

    prompt_id = asyncio.run(before_restart())
    error_id = bot.sent[-1]
    assert bot.deleted == []  # a failed reply keeps the prompt for another try

    async def after_restart() -> None:
        dp = build_dispatcher(BotContext(conn, OWNER))
        await dp.feed_update(bot, update(3, text="особисті 20, особисті", reply_to=prompt_id))

    sent_before = len(bot.sent)
    asyncio.run(after_restart())
    # prompt, both replies and the error are gone; nothing new was sent
    assert sorted(bot.deleted) == sorted([prompt_id, 502, error_id, 503])
    assert len(bot.sent) == sent_before
    edits = [text for name, text in bot.calls if name == "EditMessageText"]
    assert "✓" in edits[-1] and "Переказ" in edits[-1]  # the transaction message shows it
    leftover = conn.execute("SELECT count(*) FROM bot_message WHERE role <> 'txn'").fetchone()[0]
    assert leftover == 0


def test_reply_straight_to_the_transaction_message(
    conn: sqlite3.Connection, w: dict[str, int]
) -> None:
    t = op(conn, w["card"], "c1", T0, -15_000, description="Переказ")
    other = op(conn, w["card"], "c2", T0 + 1, -500, description="Інша")
    logic.remember_message(conn, OWNER, 700, t)
    bot = FakeBot()
    ctx = BotContext(conn, OWNER)

    async def go() -> None:
        dp = build_dispatcher(ctx)
        await dp.feed_update(bot, update(1, text="/todo"))  # an open queue showing `t`
        await dp.feed_update(bot, update(2, text="особисті", reply_to=700))

    asyncio.run(go())
    assert bot.deleted == [502]
    edits = [text for name, text in bot.calls if name == "EditMessageText"]
    assert any("✓" in e and "Переказ" in e for e in edits)  # the message replied to
    assert "Інша" in edits[-1]  # the open queue moved past the allocated one
    assert allocation_status(conn, other).state is AllocationState.UNALLOCATED


def test_command_menu_lists_every_command(conn: sqlite3.Connection, w: dict[str, int]) -> None:
    bot = FakeBot()
    asyncio.run(publish_commands(bot))
    assert [name for name, _ in bot.calls] == [
        "SetMyCommands",
        "SetMyDescription",
        "SetMyShortDescription",
    ]
    # every advertised command is handled: none falls through to the "reply to..." hint
    commands = [update(i, text=f"/{c}") for i, (c, _) in enumerate(COMMANDS)]
    texts = [t for _, t in run_updates(conn, OWNER, *commands).calls]
    assert not any("відповідайте (reply)" in t for t in texts)


def test_old_prompts_cannot_redo_a_decided_transaction(
    conn: sqlite3.Connection, w: dict[str, int]
) -> None:
    a = op(conn, w["card"], "c1", T0, -1_000, description="Перша")
    b = op(conn, w["card"], "c2", T0 + 1, -2_000, description="Друга")
    logic.remember_message(conn, OWNER, 700, a)
    logic.remember_message(conn, OWNER, 701, b)
    bot = FakeBot()
    ctx = BotContext(conn, OWNER)

    async def go() -> None:
        dp = build_dispatcher(ctx)
        await dp.feed_update(bot, update(1, data=f"s:{a}", message_id=700))
        prompt_a = bot.sent[-1]
        await dp.feed_update(bot, update(2, data=f"s:{b}", message_id=701))
        assert bot.deleted == [prompt_a]  # one prompt at a time
        prompt_b = bot.sent[-1]
        # `a` decided by a button: its prompt (already gone) and b's stay as they are
        await dp.feed_update(bot, update(3, data=f"a:{a}:{w['personal']}", message_id=700))
        await dp.feed_update(bot, update(4, text="особисті", reply_to=prompt_b))
        assert prompt_b in bot.deleted
        # an answer the client put under a leftover prompt of a decided transaction
        logic.remember_message(conn, OWNER, 990, a, role=logic.MessageRole.PROMPT, origin=700)
        await dp.feed_update(bot, update(5, text="тітка", reply_to=990))

    asyncio.run(go())
    assert allocations(conn, a) == [(-1_000, w["personal"], w["me"], None)]  # untouched
    assert "стару підказку" in bot.calls[-1][1]
    assert 990 in bot.deleted
    assert allocation_status(conn, b).state is AllocationState.BALANCED


def test_hints_guide_and_their_switch(conn: sqlite3.Connection, w: dict[str, int]) -> None:
    shop = op(conn, w["card"], "c1", T0, -1_000, mcc=5411)
    incoming = op(conn, w["card"], "c2", T0 + 1, 5_000, mcc=4829)
    shop_view, in_view = logic.load_txn(conn, shop), logic.load_txn(conn, incoming)
    assert shop_view is not None and in_view is not None
    assert "💡 Собі — «Особисті»" in logic.render(shop_view)
    assert "Від людини" in logic.render(in_view)
    logic.allocate_whole(conn, shop, w["personal"])
    done = logic.load_txn(conn, shop)
    assert done is not None and "💡" not in logic.render(done)  # only while undecided

    bot = run_updates(
        conn,
        OWNER,
        update(1, text="/guide"),
        update(2, text="/hints off"),
        update(3, text="/hints"),
    )
    texts = [t for _, t in bot.calls]
    assert "Шпаргалка" in texts[0]
    assert "вимкнені" in texts[2]
    in_view = logic.load_txn(conn, incoming)
    assert in_view is not None and "💡" not in logic.render(in_view)


def test_owe_reply_explains_and_shows_the_undo(conn: sqlite3.Connection, w: dict[str, int]) -> None:
    bot = run_updates(conn, OWNER, update(1, text="/owe тітка 20000,50 готівка"))
    reply = bot.calls[-1][1]
    assert "отримали готівку" in reply
    assert "/owed Тітка 20000,50" in reply


def test_old_unallocated_ones_are_not_asked_about(
    conn: sqlite3.Connection, w: dict[str, int]
) -> None:
    old = op(conn, w["card"], "old", T0, -1_000)
    recent = op(conn, w["card"], "new", T0 + 40 * 86_400, -2_000)
    later = T0 + 41 * 86_400
    assert logic.todo(conn, now=later) == ([recent], 1)
    assert logic.stale_count(conn, now=later) == 1
    logic.set_todo_days(conn, 0)  # no limit
    assert logic.todo(conn, now=later) == ([old, recent], 2)
    assert logic.stale_count(conn, now=later) == 0


def test_a_comment_alone_allocates_or_annotates(
    conn: sqlite3.Connection, w: dict[str, int]
) -> None:
    txn = op(conn, w["card"], "c1", T0, -184_925)
    logic.allocate_text(conn, txn, parse_allocation("к: 2 кави, булочка"))
    assert allocations(conn, txn) == [(-184_925, w["personal"], w["me"], "2 кави, булочка")]
    logic.allocate_whole(conn, txn, w["brakes"])
    logic.allocate_text(conn, txn, parse_allocation("к: колодки"))  # the fund stays
    assert allocations(conn, txn) == [(-184_925, w["brakes"], None, "колодки")]
    logic.allocate_text(conn, txn, parse_allocation("тітка 100, я"))
    with pytest.raises(ParseError, match="на частини"):
        logic.allocate_text(conn, txn, parse_allocation("к: щось"))


def test_imported_history_is_not_announced(conn: sqlite3.Connection, w: dict[str, int]) -> None:
    now = T0 + 60 * 86_400
    op(conn, w["card"], "old", T0, -1_000)
    new = op(conn, w["card"], "new", now - 3600, -2_000)
    assert logic.due_notifications(conn, now=now) == [new]


def test_old_undecided_operations_stay_in_the_balance(
    conn: sqlite3.Connection, w: dict[str, int]
) -> None:
    now = int(time.time())
    before = fund_balance(conn, w["personal"])
    old = op(conn, w["card"], "old", now - 60 * 86_400, -1_000)
    op(conn, w["card"], "new", now, -5_000)
    assert fund_balance(conn, w["personal"]) == before - 1_000  # the recent one waits
    logic.allocate_whole(conn, old, w["brakes"])
    assert fund_balance(conn, w["personal"]) == before
    assert fund_balance(conn, w["brakes"]) == -1_000


def test_the_split_prompt_names_the_payment(conn: sqlite3.Connection, w: dict[str, int]) -> None:
    txn = op(conn, w["card"], "c1", T0, -184_925, description="Крамниця")
    (_, text), *_ = run_updates(conn, OWNER, update(1, data=f"s:{txn}")).calls
    assert "Крамниця" in text and "тітка" not in text


@pytest.mark.parametrize(
    ("total", "text", "expected"),
    [
        # As monobank split these bills: the odd kopiyka is the other person's.
        (-22_675, "я 50% музика; тітка 50% музика", [-11_337, -11_338]),
        (-22_675, "я 50% музика; тітка", [-11_337, -11_338]),
        (-22_675, "тітка 50 %, я", [-11_338, -11_337]),
        (-22_655, "тітка 50%; я 50%", [-11_328, -11_327]),
        (-10_000, "тітка 33,33%; тітка 33,33%; я 33,34%", [-3_333, -3_333, -3_334]),
        (-10_001, "тітка 25%; тітка 25%; я 50%", [-2_500, -2_500, -5_001]),
        (-10_000, "тітка 25%; гальма 10; я", [-2_500, -1_000, -6_500]),
    ],
)
def test_shares(
    conn: sqlite3.Connection, w: dict[str, int], total: int, text: str, expected: list[int]
) -> None:
    txn = op(conn, w["card"], "a1", T0, total)
    logic.allocate_text(conn, txn, parse_allocation(text))
    assert [a[0] for a in allocations(conn, txn)] == expected


def test_shares_must_make_the_whole(conn: sqlite3.Connection, w: dict[str, int]) -> None:
    txn = op(conn, w["card"], "a1", T0, -22_675)
    with pytest.raises(ParseError, match="бракує"):
        logic.allocate_text(conn, txn, parse_allocation("я 50% музика"))
    with pytest.raises(ParseError, match="від 0 до 100"):
        parse_allocation("я 150%")
    assert parse_allocation("я знижка 20%")[0].note == "знижка 20%"
    assert parse_allocation("я 100 знижка 20%")[0].percent is None


def test_evening_reminder(conn: sqlite3.Connection, w: dict[str, int]) -> None:
    def at(text: str) -> int:
        return int(datetime.fromisoformat(text).replace(tzinfo=logic.LOCAL_TZ).timestamp())

    op(conn, w["card"], "a1", at("2030-03-20T10:00"), -1_000)
    evening = at("2030-03-20T20:30")
    assert logic.reminder_due(conn, now=evening) == 0  # off by default
    for bad in ("25:00", "20:61", "увечері"):
        with pytest.raises(ParseError):
            logic.set_reminder(conn, bad, now=evening)
    logic.set_reminder(conn, "20:30", now=evening - 3_600)
    assert logic.reminder_due(conn, now=evening - 60) == 0
    assert logic.reminder_due(conn, now=evening + 10) == 1
    logic.mark_reminded(conn, now=evening + 10)
    assert logic.reminder_due(conn, now=evening + 40) == 0  # once a day
    assert logic.reminder_due(conn, now=evening + 86_400) == 1
    assert logic.reminder_due(conn, now=evening + 86_400 + 3 * 3_600) == 0  # too late
    logic.set_reminder(conn, None, now=evening)
    assert logic.reminder(conn) is None
