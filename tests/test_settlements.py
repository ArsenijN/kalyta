"""Settlements with people: who owes whom, learned counterparties, bot flows."""

from __future__ import annotations

import asyncio
import sqlite3

import pytest

from kalyta.bot import logic
from kalyta.bot.app import BotContext, build_dispatcher, keyboard
from kalyta.bot.parse import ParseError, parse_allocation
from kalyta.ledger import FundKind, LedgerError, create_person, fund_balance
from kalyta.settlements import (
    convert_to_fund,
    counterparty_key,
    record_debt,
    settlement_fund,
    settlements,
    suggested_settlement,
)
from tests.bot_helpers import OWNER, T0, FakeBot, allocations, op, update


def total_of_funds(conn: sqlite3.Connection) -> int:
    return int(conn.execute("SELECT sum(balance) FROM fund_balance").fetchone()[0])


def balance_of(conn: sqlite3.Connection, person_id: int) -> int:
    return fund_balance(conn, settlement_fund(conn, person_id))


def test_errand_money_nets_out(conn: sqlite3.Connection, w: dict[str, int]) -> None:
    """They send money, I buy for them and keep a bit for me, then return the rest."""
    mum = create_person(conn, "Мама")
    sent = op(conn, w["card"], "c1", T0, 20_000, mcc=4829, description="Від: Мама Синтетична")
    shop = op(conn, w["card"], "c2", T0 + 60, -21_000, description="Магазин Колосок")
    back = op(conn, w["card"], "c3", T0 + 120, -3_000, mcc=4829, description="Мама Синтетична")

    logic.allocate_text(conn, sent, parse_allocation("мама"))
    assert balance_of(conn, mum) == 20_000  # I hold her 200

    logic.allocate_text(conn, shop, parse_allocation("мама 170 продукти, я"))
    assert balance_of(conn, mum) == 3_000
    view = logic.load_txn(conn, shop)
    assert view is not None
    assert "Мама: ви винні <b>30,00 ₴</b>" in logic.render(view)

    logic.allocate_text(conn, back, parse_allocation("мама"))
    assert balance_of(conn, mum) == 0
    view = logic.load_txn(conn, back)
    assert view is not None
    assert "розрахувалися ✓" in logic.render(view)
    assert logic.debts_report(conn).endswith("Ніхто нікому не винен ✓")


def test_buying_for_someone_with_my_money_means_they_owe_me(
    conn: sqlite3.Connection, w: dict[str, int]
) -> None:
    t = op(conn, w["card"], "c1", T0, -72_000)
    before = total_of_funds(conn)
    logic.allocate_text(conn, t, parse_allocation("тітка 720 лампа"))
    assert balance_of(conn, w["aunt"]) == -72_000
    assert fund_balance(conn, w["personal"]) == 0  # my money did not go anywhere
    assert total_of_funds(conn) == before - 72_000  # funds still add up to the cash
    report = logic.debts_report(conn)
    assert "Тітка: винні вам <b>720,00 ₴</b>" in report


def test_debt_without_cash_moves_money_between_my_fund_and_theirs(
    conn: sqlite3.Connection, w: dict[str, int]
) -> None:
    friend = create_person(conn, "Друг")
    before = total_of_funds(conn)
    record_debt(conn, friend, 2_000_000, i_owe=True, time=T0, note="телефон")
    assert balance_of(conn, friend) == 2_000_000
    assert fund_balance(conn, w["personal"]) == -2_000_000
    # a payment by card is then an ordinary allocation to the settlement
    pay = op(conn, w["card"], "c1", T0 + 10, -500_000, mcc=4829, description="Друг Синтетичний")
    logic.allocate_text(conn, pay, parse_allocation("друг"))
    assert balance_of(conn, friend) == 1_500_000
    assert total_of_funds(conn) == before - 500_000

    record_debt(conn, w["aunt"], 30_000, i_owe=False, time=T0)
    assert balance_of(conn, w["aunt"]) == -30_000
    with pytest.raises(LedgerError):
        record_debt(conn, friend, 0, i_owe=True, time=T0)


def test_no_settlement_with_myself_and_my_name_means_personal(
    conn: sqlite3.Connection, w: dict[str, int]
) -> None:
    with pytest.raises(LedgerError):
        settlement_fund(conn, w["me"])
    t = op(conn, w["card"], "c1", T0, -1_000)
    logic.allocate_text(conn, t, parse_allocation("я 10"))
    assert allocations(conn, t) == [(-1_000, w["personal"], w["me"], None)]


def test_settlements_stay_out_of_fund_buttons_and_names(
    conn: sqlite3.Connection, w: dict[str, int]
) -> None:
    fund = settlement_fund(conn, w["aunt"])
    assert fund not in {f.id for f in logic.fund_choices(conn)}
    # "тітка" matches the person only, not also her settlement fund's name
    t = op(conn, w["card"], "c1", T0, -1_000)
    logic.allocate_text(conn, t, parse_allocation("тітка"))
    assert allocations(conn, t) == [(-1_000, fund, w["aunt"], None)]


def test_wrong_text_opens_no_settlement(conn: sqlite3.Connection, w: dict[str, int]) -> None:
    t = op(conn, w["card"], "c1", T0, -1_000)
    with pytest.raises(ParseError):
        logic.allocate_text(conn, t, parse_allocation("тітка 5, нікого"))
    assert settlements(conn) == []


def test_counterparty_keys() -> None:
    def key(**kw: object) -> str | None:
        row = {"mcc": 4829, "counter_iban": None, "counter_name": None, "description": ""}
        row.update(kw)
        return counterparty_key(row)  # type: ignore[arg-type]

    assert key(description="Від: Олена  Синтетична") == "name:олена синтетична"
    assert key(description="Олена Синтетична") == "name:олена синтетична"
    assert key(counter_iban="UA00 0000 0000 0000 0000 0000 0000 1") == ("iban:UA" + "0" * 26 + "1")
    assert key(mcc=5411, description="Магазин Колосок") is None  # a shop is not a person


def test_learned_counterparty_suggests_settlement(
    conn: sqlite3.Connection, w: dict[str, int]
) -> None:
    mum = create_person(conn, "Мама")
    first = op(conn, w["card"], "c1", T0, 3_000, mcc=4829, description="Від: Мама Синтетична")
    logic.allocate_text(conn, first, parse_allocation("мама"))

    back = op(conn, w["card"], "c2", T0 + 60, -3_000, mcc=4829, description="Мама Синтетична")
    suggested = suggested_settlement(conn, back)
    assert suggested is not None and suggested.person_id == mum
    top = keyboard(conn, back).inline_keyboard[0][0]
    assert top.text == "👤 Мама"
    assert top.callback_data == f"a:{back}:{suggested.fund_id}"

    shop = op(conn, w["card"], "c3", T0 + 90, -3_000, description="Мама Синтетична")
    assert suggested_settlement(conn, shop) is None  # same text, but not a transfer

    logic.allocate_whole(conn, back, suggested.fund_id)
    assert allocations(conn, back) == [(-3_000, suggested.fund_id, mum, None)]
    assert balance_of(conn, mum) == 0


# --- through aiogram ---------------------------------------------------------


def test_unknown_name_in_reply_offers_to_add_the_person(
    conn: sqlite3.Connection, w: dict[str, int]
) -> None:
    t = op(conn, w["card"], "c1", T0, 20_000, mcc=4829)
    logic.remember_message(conn, OWNER, 700, t)
    bot = FakeBot()
    ctx = BotContext(conn, OWNER)

    async def go() -> None:
        dp = build_dispatcher(ctx)
        await dp.feed_update(bot, update(1, text="бабуся", reply_to=700))
        _as_fund, as_person = sorted(ctx.pending)  # two choices: a fund or a person
        assert conn.execute("SELECT count(*) FROM person WHERE name = 'Бабуся'").fetchone()[0] == 0
        await dp.feed_update(bot, update(2, data=f"p:{as_person}", message_id=950))

    asyncio.run(go())
    granny = conn.execute("SELECT id FROM person WHERE name = 'Бабуся'").fetchone()[0]
    assert allocations(conn, t) == [(20_000, settlement_fund(conn, granny), None, None)]
    assert not ctx.pending
    assert any("Бабуся: ви винні" in text for _, text in bot.calls)
    offer = bot.sent[0]
    assert sorted(bot.deleted) == [501, offer]  # the reply and the offer are tidied away


def test_owe_and_debts_commands(conn: sqlite3.Connection, w: dict[str, int]) -> None:
    bot = FakeBot()
    ctx = BotContext(conn, OWNER)

    async def go() -> None:
        dp = build_dispatcher(ctx)
        await dp.feed_update(bot, update(1, text="/owe Друг 20000 за телефон"))
        (key,) = ctx.pending  # unknown person: offered first
        await dp.feed_update(bot, update(2, data=f"p:{key}", message_id=950))
        await dp.feed_update(bot, update(3, text="/owed тітка 300"))
        await dp.feed_update(bot, update(4, text="/owe тітка"))  # no amount
        await dp.feed_update(bot, update(5, text="/debts"))

    asyncio.run(go())
    texts = [text for _, text in bot.calls]
    assert any("Друг: ви винні <b>20 000,00 ₴</b>" in t for t in texts)
    assert any("Тітка: винні вам <b>300,00 ₴</b>" in t for t in texts)
    assert any("Формат: /owe" in t for t in texts)
    report = texts[-1]
    assert report.index("Друг") < report.index("Тітка")  # bigger debt first
    note = conn.execute("SELECT note FROM fund_transfer ORDER BY id LIMIT 1").fetchone()[0]
    assert note == "за телефон"


def test_unknown_name_can_become_a_fund(conn: sqlite3.Connection, w: dict[str, int]) -> None:
    t = op(conn, w["card"], "c1", T0, 150_000, mcc=4829)
    logic.remember_message(conn, OWNER, 700, t)
    bot = FakeBot()
    ctx = BotContext(conn, OWNER)

    async def go() -> None:
        dp = build_dispatcher(ctx)
        await dp.feed_update(bot, update(1, text="особисті 1000, тусовка", reply_to=700))
        as_fund, _as_person = sorted(ctx.pending)
        await dp.feed_update(bot, update(2, data=f"p:{as_fund}", message_id=950))

    asyncio.run(go())
    fund = conn.execute(
        "SELECT id, kind, is_settlement, owner_id FROM fund WHERE name = 'Тусовка'"
    ).fetchone()
    assert tuple(fund[1:]) == ("target", 0, w["me"])
    assert allocations(conn, t)[1] == (50_000, fund[0], None, None)
    assert conn.execute("SELECT count(*) FROM person WHERE name = 'Тусовка'").fetchone()[0] == 0
    assert not ctx.pending  # the other choice went with it


def test_person_added_by_mistake_becomes_a_fund(
    conn: sqlite3.Connection, w: dict[str, int]
) -> None:
    party = create_person(conn, "Тусовка")
    income = op(conn, w["card"], "c1", T0, 150_000, mcc=4829)
    logic.allocate_text(conn, income, parse_allocation("тусовка"))
    spent = op(conn, w["card"], "c2", T0 + 60, -32_500, mcc=5812)
    logic.allocate_text(conn, spent, parse_allocation("тусовка"))
    record_debt(conn, party, 1_000, i_owe=True, time=T0 + 90)
    fund = settlement_fund(conn, party)
    before = fund_balance(conn, fund)

    assert convert_to_fund(conn, party, FundKind.TARGET) == fund
    row = conn.execute("SELECT name, kind, owner_id, is_settlement FROM fund WHERE id = ?", (fund,))
    assert tuple(row.fetchone()) == ("Тусовка", "target", w["me"], 0)
    assert fund_balance(conn, fund) == before  # every allocation and transfer kept
    assert allocations(conn, spent)[0][2] == w["me"]  # spending from my fund is for me
    assert conn.execute("SELECT count(*) FROM person WHERE id = ?", (party,)).fetchone()[0] == 0
    assert settlements(conn) == []
    assert "Тусовка" in {f.name for f in logic.fund_choices(conn)}


def test_converting_a_real_person_is_refused(conn: sqlite3.Connection, w: dict[str, int]) -> None:
    with pytest.raises(LedgerError):
        convert_to_fund(conn, w["aunt"], FundKind.TARGET)  # no settlement yet
    with pytest.raises(LedgerError):
        convert_to_fund(conn, w["me"], FundKind.TARGET)
