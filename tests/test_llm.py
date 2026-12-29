"""Suggestions from a local model: existing funds and categories only, never applied by itself."""

from __future__ import annotations

import asyncio
import json
import sqlite3
from typing import Any

import httpx
import pytest

from kalyta.bot import logic
from kalyta.bot.app import keyboard
from kalyta.bot.parse import parse_allocation
from kalyta.ledger import AllocationState, allocation_status
from kalyta.llm import question, suggest
from kalyta.local_model import LocalModel, ModelError, ModelRefusedError
from kalyta.settlements import errand, settlement_fund
from kalyta.suggestions import ask_ahead, cached
from tests.bot_helpers import T0, op


def model(content: Any, seen: list[dict[str, Any]] | None = None, status: int = 200) -> LocalModel:
    def answer(request: httpx.Request) -> httpx.Response:
        if seen is not None:
            seen.append(json.loads(request.content))
        text = content if isinstance(content, str) else json.dumps(content)
        return httpx.Response(status, json={"choices": [{"message": {"content": text}}]})

    return LocalModel("http://pc.test", "small", transport=httpx.MockTransport(answer))


def test_suggests_from_what_exists(conn: sqlite3.Connection, w: dict[str, int]) -> None:
    decided = op(conn, w["card"], "a1", T0, -5_000, description="Кавʼярня «Зерно»")
    logic.allocate_text(conn, decided, parse_allocation("я #кафе"))
    txn = op(conn, w["card"], "a2", T0 + 60, -7_000, description="Кавʼярня «Млин»", mcc=1)
    seen: list[dict[str, Any]] = []
    good = {"fund": "Особисті", "category": "Кафе"}
    found = asyncio.run(suggest(conn, model(good, seen), txn))
    assert (found.fund_id, found.category) == (w["personal"], "Кафе")
    assert allocation_status(conn, txn).state is AllocationState.UNALLOCATED
    prompt = seen[0]["messages"][0]["content"]
    assert "«Зерно»" in prompt and "«Млин»" in prompt and seen[0]["model"] == "small"
    schema = seen[0]["response_format"]["json_schema"]["schema"]["properties"]
    assert "Чорний день" not in schema["fund"]["enum"]  # the emergency fund
    assert "Робота" not in schema["category"]["enum"]  # an income category
    # A server that ignores the schema.
    invented = asyncio.run(suggest(conn, model({"fund": "Чорний день", "category": "Робота"}), txn))
    assert (invented.fund_id, invented.fund, invented.category) == (None, None, None)


def test_the_rules_and_the_evidence_come_first(conn: sqlite3.Connection, w: dict[str, int]) -> None:
    """The model once put a kebab on a friend, under groceries."""
    settlement_fund(conn, w["aunt"])

    def ask(op_id: str, **kw: Any) -> tuple[list[Any], Any]:
        txn = op(conn, w["card"], op_id, T0, -20_000, **kw)
        seen: list[dict[str, Any]] = []
        found = asyncio.run(
            suggest(conn, model({"fund": "Тітка", "category": "Продукти"}, seen), txn)
        )
        schema = seen[0]["response_format"]["json_schema"]["schema"]["properties"]
        return schema["fund"]["enum"], (found.fund, found.category)

    offered, found = ask("a1", description="Кебаб", mcc=5814)
    assert "Тітка" not in offered and "Гальма" in offered
    assert found == (None, "Кафе")
    assert ask("a2", description="Кебаб", mcc=5814, comment="для Тітки")[1] == ("Тітка", "Кафе")
    assert ask("a3", description="Переказ", mcc=4829)[1] == ("Тітка", "Продукти")
    before = op(conn, w["card"], "a4", T0, -100, description="Ліки", mcc=1)
    logic.allocate_text(conn, before, parse_allocation("тітка"))
    assert ask("a5", description="Ліки", mcc=1)[1][0] == "Тітка"


def test_money_sent_for_a_purchase(conn: sqlite3.Connection, w: dict[str, int]) -> None:
    aunt = settlement_fund(conn, w["aunt"])
    sent = op(conn, w["card"], "i1", T0, 30_000, mcc=4829, description="Від: Тітка")
    first = op(conn, w["card"], "o1", T0 + 600, -20_000, description="Кебаб", mcc=5814)
    assert errand(conn, first) is None  # not known whose the money is
    logic.allocate_text(conn, sent, parse_allocation("тітка"))
    found = errand(conn, first)
    assert found is not None and (found.fund_id, found.amount) == (aunt, 30_000)
    assert "Тітка" in str(keyboard(conn, first).inline_keyboard[0][0].text)
    asked = question(conn, first)
    assert "Тітка" in asked.funds and asked.neighbours[0]["фонд"] == "Тітка"
    second = op(conn, w["card"], "o2", T0 + 900, -15_000, description="Кіно", mcc=1)
    assert errand(conn, second) is not None
    logic.allocate_text(conn, first, parse_allocation("тітка"))
    assert errand(conn, second) is None  # only 100.00 is left
    late = op(conn, w["card"], "o3", T0 + 2 * 86_400, -100, description="Кіно", mcc=1)
    assert errand(conn, late) is None
    logic.allocate_text(conn, sent, parse_allocation("я"))  # a gift, not an errand
    assert errand(conn, first) is None


def test_answers_are_ready_before_they_are_asked_for(
    conn: sqlite3.Connection, w: dict[str, int], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("kalyta.bot.logic.time.time", lambda: T0 + 100)
    txn = op(conn, w["card"], "a1", T0, -5_000, description="Лампа", mcc=1)
    seen: list[dict[str, Any]] = []
    llm = model({"fund": "Особисті", "category": "Дім"}, seen)

    def ahead(llm: LocalModel = llm) -> None:
        asyncio.run(ask_ahead(conn, llm, failed))

    failed: set[str] = set()
    ahead()
    ahead()
    ready = cached(conn, llm, txn)
    assert ready is not None and (ready.fund, ready.category, len(seen)) == ("Особисті", "Дім", 1)
    logic.new_fund(conn, "Ремонт")  # there is more to choose from now
    assert cached(conn, llm, txn) is None
    ahead()
    assert len(seen) == 2 and cached(conn, llm, txn) is not None
    op(conn, w["card"], "a2", T0 + 50, -100, description="Кава", mcc=1)
    bad: list[dict[str, Any]] = []
    for _ in range(2):  # no usable answer: not asked for again and again
        ahead(model("не знаю", bad))
    assert len(bad) == 2


def test_a_refusal_says_why(conn: sqlite3.Connection, w: dict[str, int]) -> None:
    txn = op(conn, w["card"], "a1", T0, -5_000)
    body = {"error": {"message": "No models loaded."}}
    transport = httpx.MockTransport(lambda _: httpx.Response(400, json=body))
    with pytest.raises(ModelRefusedError, match="400: No models loaded"):
        asyncio.run(suggest(conn, LocalModel("http://pc.test", transport=transport), txn))


@pytest.mark.parametrize("llm", [model("не знаю"), model([]), model("{}"), model({}, status=500)])
def test_bad_answers(conn: sqlite3.Connection, w: dict[str, int], llm: LocalModel) -> None:
    txn = op(conn, w["card"], "a1", T0, -5_000)
    with pytest.raises(ModelError):
        asyncio.run(suggest(conn, llm, txn))
