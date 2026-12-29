"""Questions in plain words: what is understood without a model, and what is counted."""

from __future__ import annotations

import asyncio
import json
import sqlite3
from datetime import date, datetime, timedelta
from typing import Any

import httpx
import pytest
from aiohttp.test_utils import TestClient

from kalyta import assistant, receipts, wallet
from kalyta.bot import logic
from kalyta.bot.parse import parse_allocation
from kalyta.ledger import create_person
from kalyta.local_model import LocalModel
from kalyta.question import Period, mentions, read_question
from kalyta.receipt_text import LOCAL_TZ, Item
from tests.bot_helpers import OWNER, T0, op, run_updates, update
from tests.test_webapp import post, run

NOW = int(datetime(2030, 3, 13, 15, tzinfo=LOCAL_TZ).timestamp())  # a Wednesday


def span(first: date, last: date) -> tuple[int, int]:
    return tuple(  # type: ignore[return-value]
        int(datetime(d.year, d.month, d.day, tzinfo=LOCAL_TZ).timestamp())
        for d in (first, last + timedelta(days=1))
    )


@pytest.mark.parametrize(
    ("said", "first", "last"),
    [
        ("сьогодні", date(2030, 3, 13), date(2030, 3, 13)),
        ("вчора", date(2030, 3, 12), date(2030, 3, 12)),
        ("цього тижня", date(2030, 3, 11), date(2030, 3, 13)),
        ("за минулий тиждень", date(2030, 3, 4), date(2030, 3, 10)),
        ("минулого місяця", date(2030, 2, 1), date(2030, 2, 28)),
        ("в цьому місяці", date(2030, 3, 1), date(2030, 3, 31)),
        ("за останні 10 днів", date(2030, 3, 4), date(2030, 3, 13)),
        ("за два тижні", date(2030, 2, 28), date(2030, 3, 13)),
        ("у грудні", date(2029, 12, 1), date(2029, 12, 31)),
        ("у грудні 2027 року", date(2027, 12, 1), date(2027, 12, 31)),
        ("в січні минулого року", date(2029, 1, 1), date(2029, 1, 31)),
        ("з 1 по 15 лютого", date(2030, 2, 1), date(2030, 2, 15)),
        ("15 листопада", date(2029, 11, 15), date(2029, 11, 15)),
        ("5.03", date(2030, 3, 5), date(2030, 3, 5)),
    ],
)
def test_time(conn: sqlite3.Connection, said: str, first: date, last: date) -> None:
    form = read_question(conn, f"скільки я витратив {said}?", now=NOW)
    assert form.about == "spending" and form.words is None
    assert form.period is not None
    assert (form.period.start, form.period.end) == span(first, last)


def test_years_and_ever(conn: sqlite3.Connection) -> None:
    for said, name in (
        ("цього року", "2030 рік"),
        ("торік", "2029 рік"),
        ("за 2028 рік", "2028 рік"),
        ("за весь час", "за весь час"),
    ):
        period = read_question(conn, f"витрати {said}", now=NOW).period
        assert isinstance(period, Period) and period.name == name
    assert read_question(conn, "витрати 31 лютого", now=NOW).about == "spending"


@pytest.mark.parametrize(
    ("asked", "expected"),
    [
        ("Скільки я витратив на каву?", {"about": "spending", "words": "каву"}),
        ("скільки пішло на продукти", {"about": "spending", "category": "Продукти"}),
        ("коли я востаннє купував ліхтар?", {"show": "latest", "words": "ліхтар"}),
        ("що я купував вчора?", {"about": "spending", "show": "latest", "words": None}),
        ("на що пішли гроші?", {"about": "spending", "show": "total", "words": None}),
        ("топ покупок", {"about": "spending", "show": "largest", "words": None}),
        ("скільки я заробив?", {"about": "income"}),
        ("хто мені винен?", {"about": "debts", "person": None}),
        ("скільки я винен тітці?", {"about": "debts", "person": "Тітка"}),
        ("скільки десятини заплатити?", {"about": "deduction"}),
        ("скільки я сплатив десятини?", {"about": "spending"}),
        ("скільки лишилось на гальма?", {"about": "balance", "fund": "Гальма"}),
        ("скільки в мене готівки?", {"about": "balance", "cash": True}),
        ("чи варто мені брати кредит?", {"about": None}),
        ("яка завтра погода?", {"about": None}),
    ],
)
def test_meaning(
    conn: sqlite3.Connection, w: dict[str, int], asked: str, expected: dict[str, Any]
) -> None:
    form = read_question(conn, asked, now=NOW)
    assert {key: getattr(form, key) for key in expected} == expected


def test_words_match_from_their_beginning() -> None:
    assert mentions("Кав'ярня «Зерно»", "каву")
    assert not mentions("Ласкаво просимо", "каву")
    assert mentions("Книгарня «Сторінка»", "книгарні сторінці")


def ask(conn: sqlite3.Connection, asked: str, llm: LocalModel | None = None) -> assistant.Answer:
    return asyncio.run(assistant.ask(conn, llm, asked, now=T0 + 3600))


def test_spending_is_counted_as_in_the_month(conn: sqlite3.Connection, w: dict[str, int]) -> None:
    shared = op(conn, w["card"], "a", T0, -10_000, description="Супермаркет", mcc=5411)
    logic.allocate_text(conn, shared, parse_allocation("тітка 40, я #продукти"))
    op(conn, w["card"], "b", T0 + 60, -500, description="Ларьок", mcc=1)
    found = ask(conn, "скільки я витратив?")
    assert found.amount == 6_000  # the aunt's 40 is not the owner's spending
    assert [(line.label, line.amount) for line in found.lines] == [("Продукти", 6_000)]
    assert "Ще не розподілено: 1 на 5,00 ₴" in found.notes[0]
    assert ask(conn, "скільки пішло на продукти?").lines[0].txn_id == shared
    biggest = ask(conn, "найбільші витрати")
    assert (biggest.title, biggest.amount) == ("Найбільші витрати", None)
    assert ask(conn, "скільки я витратив у 2020 році?").amount == 0


def test_goods_are_found_in_receipts(conn: sqlite3.Connection, w: dict[str, int]) -> None:
    paid = op(conn, w["card"], "a", T0, -10_000, description="Крамниця", mcc=1)
    receipt = receipts.add_photo(conn, b"x", txn_id=paid)
    receipts.save(conn, receipt, [Item("Ліхтар", 7_000), Item("Батарейки", 3_000)])
    for text in (None, "я"):  # not decided yet, and then decided
        if text:
            logic.allocate_text(conn, paid, parse_allocation(text))
        found = ask(conn, "скільки я витратив на батарейки?")
        assert (found.amount, found.lines[0].txn_id) == (3_000, paid)
        assert ask(conn, "коли я купував у крамниці?").amount == 10_000


def test_balances_debts_and_cash(conn: sqlite3.Connection, w: dict[str, int]) -> None:
    assert ask(conn, "хто кому винен?").notes == ("Ніхто нікому не винен ✓",)
    lent = op(conn, w["card"], "a", T0, -2_500, mcc=4829)
    logic.allocate_text(conn, lent, parse_allocation("тітка"))
    line = ask(conn, "скільки мені винна тітка?").lines[0]
    assert (line.label, line.amount, line.sub) == ("Тітка", 2_500, "винні вам")
    wallet.open_wallet(conn, 9_900, now=T0)
    assert ask(conn, "скільки готівки в гаманці?").amount == 9_900
    assert ask(conn, "скільки в мене грошей на гальма?").title == "Фонд «Гальма»"
    assert ask(conn, "скільки десятини треба сплатити?").notes == ("Вимкнене.",)


def model(content: Any, asked: list[str], status: int = 200) -> LocalModel:
    def reply(request: httpx.Request) -> httpx.Response:
        asked.append(json.loads(request.content)["messages"][0]["content"])
        text = json.dumps(content)
        return httpx.Response(status, json={"choices": [{"message": {"content": text}}]})

    return LocalModel("http://pc.test", transport=httpx.MockTransport(reply))


def test_the_model_helps_only_where_the_rules_do_not(
    conn: sqlite3.Connection, w: dict[str, int]
) -> None:
    ride = op(conn, w["card"], "a", T0, -9_000, description="Поїздка", mcc=1)
    logic.allocate_text(conn, ride, parse_allocation("я #транспорт"))
    asked: list[str] = []
    good = model({"about": "spending", "category": "Транспорт"}, asked)
    assert ask(conn, "скільки пішло на транспорт?", good).amount == 9_000 and asked == []
    found = ask(conn, "скільки пішло на таксі?", good)
    assert (found.title, found.amount, len(asked)) == ("Витрати: Транспорт", 9_000, 1)
    assert "«таксі»" in found.notes[0]
    enough = ask(
        conn, "чи вистачить на гальма?", model({"about": "balance", "category": "Дім"}, asked)
    )
    assert (enough.title, enough.notes) == ("Фонд «Гальма»", ())
    # It knows no better: not a sum of something else.
    lost = ask(conn, "скільки пішло на єдинорога?", model({"about": "x", "category": "y"}, asked))
    assert (lost.amount, lost.title) == (0, "Витрати: «єдинорога»")
    other = model({"about": "other", "category": None}, asked)
    assert ask(conn, "яка погода?", other).title == "Не зрозумів запитання"
    for broken in (model([], asked), model({}, asked, status=500)):
        assert ask(conn, "скільки пішло на таксі?", broken).amount == 0


def test_in_the_app_and_the_bot(conn: sqlite3.Connection, w: dict[str, int]) -> None:
    create_person(conn, "Друг <b>")

    async def scenario(client: TestClient) -> None:
        found = await post(client, "/api/ask", {"question": "хто мені винен?"})
        assert found["title"] == "Хто кому винен"
        for wrong in ("", "я" * 301, 5):
            await post(client, "/api/ask", {"question": wrong}, 400)

    run(conn, scenario)
    for text in ("хто мені винен?", "/ask хто мені винен"):
        said = run_updates(conn, OWNER, update(1, text=text)).calls[-1][1]
        assert "Хто кому винен" in said
    said = run_updates(conn, OWNER, update(1, text="скільки я винен <друг>?")).calls[-1][1]
    assert "&lt;друг&gt;" in said
    assert "відповідайте" in run_updates(conn, OWNER, update(1, text="мама 20")).calls[-1][1]
