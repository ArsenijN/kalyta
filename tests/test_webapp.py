"""The Mini App: launch-data checks, the JSON API, the page, and the bot side."""

from __future__ import annotations

import asyncio
import json
import sqlite3
from collections.abc import Awaitable, Callable
from datetime import datetime
from typing import Any
from urllib.parse import urlencode

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from kalyta import deduction, wallet
from kalyta.bot import logic
from kalyta.bot.app import BotContext, app_listener, publish_commands
from kalyta.bot.parse import parse_allocation
from kalyta.ledger import (
    AllocationState,
    FundKind,
    allocation_status,
    create_fund,
    create_person,
)
from kalyta.settlements import record_debt
from kalyta.transfers import link_own_transfers, process_own_transfers
from kalyta.webapp.api import WEBAPP_KEY, WebApp, add_routes
from kalyta.webapp.auth import MAX_AGE, AuthError, sign, verify_init_data
from tests.bot_helpers import OWNER, T0, FakeBot, allocations, op

TOKEN = "123456:" + "B" * 35
NOW = T0 + 3600


def launch_data(user: int = OWNER, *, at: int = NOW, token: str = TOKEN, **extra: str) -> str:
    fields = {
        "auth_date": str(at),
        "query_id": "AAsynthetic",
        "user": json.dumps({"id": user, "first_name": "T"}),
        **extra,
    }
    return urlencode({**fields, "hash": sign(fields, token)})


# --- launch data -------------------------------------------------------------


def test_valid_launch_data_names_the_owner() -> None:
    assert verify_init_data(launch_data(), TOKEN, OWNER, now=NOW) == OWNER


@pytest.mark.parametrize(
    ("data", "why"),
    [
        ("", "no launch data"),
        (launch_data(token="999:" + "C" * 35), "bad signature"),
        (launch_data(user=OWNER + 1), "not the owner"),
        (launch_data(at=NOW - MAX_AGE - 1), "expired"),
        (launch_data(at=NOW + 3600), "expired"),
        (launch_data() + "&auth_date=1", "duplicate"),
        (launch_data().replace("query_id=AAsynthetic", "query_id=AAforged"), "bad signature"),
    ],
)
def test_bad_launch_data_is_refused(data: str, why: str) -> None:
    with pytest.raises(AuthError, match=why):
        verify_init_data(data, TOKEN, OWNER, now=NOW)


# --- the API -----------------------------------------------------------------


def run(
    conn: sqlite3.Connection,
    scenario: Callable[[TestClient], Awaitable[None]],
    *,
    token: str = TOKEN,
    changed: list[int] | None = None,
) -> None:
    async def go() -> None:
        app = web.Application()
        add_routes(
            app,
            WebApp(
                conn,
                token,
                OWNER,
                on_allocated=(changed.append if changed is not None else lambda _: None),
                clock=lambda: NOW,
            ),
        )
        async with TestClient(TestServer(app)) as client:
            await scenario(client)

    asyncio.run(go())


AUTH = {"Authorization": "tma " + launch_data()}


async def get(client: TestClient, path: str, status: int = 200) -> Any:
    response = await client.get(path, headers=AUTH)
    assert response.status == status, await response.text()
    return await response.json()


async def post(client: TestClient, path: str, body: Any, status: int = 200) -> Any:
    response = await client.post(path, json=body, headers=AUTH)
    assert response.status == status, await response.text()
    return await response.json()


def test_every_endpoint_needs_the_owners_launch_data(
    conn: sqlite3.Connection, w: dict[str, int]
) -> None:
    txn = op(conn, w["card"], "a1", T0, -5_000)
    paths = ["/api/overview", "/api/txns?view=todo", f"/api/txns/{txn}", "/api/month"]
    stranger = {"Authorization": "tma " + launch_data(user=OWNER + 1)}

    async def scenario(client: TestClient) -> None:
        for path in paths:
            assert (await client.get(path)).status == 401
            assert (await client.get(path, headers=stranger)).status == 401
            bearer = {"Authorization": "Bearer " + launch_data()}
            assert (await client.get(path, headers=bearer)).status == 401
        sent = await client.post(f"/api/txns/{txn}/allocate", json={"fund_id": w["personal"]})
        assert sent.status == 401

    run(conn, scenario)
    assert allocations(conn, txn) == []


def test_without_a_bot_token_the_api_is_off(conn: sqlite3.Connection) -> None:
    async def scenario(client: TestClient) -> None:
        assert (await client.get("/api/overview", headers=AUTH)).status == 503

    run(conn, scenario, token="")


def test_overview_lists_funds_and_work_left(conn: sqlite3.Connection, w: dict[str, int]) -> None:
    op(conn, w["card"], "a1", T0, -5_000)

    async def scenario(client: TestClient) -> None:
        data = await get(client, "/api/overview")
        assert data["todo"] == 1
        names = [f["name"] for f in data["funds"]]
        assert "Чорний день" in names
        assert data["settlements"] == []
        assert data["deduction"] is None

    run(conn, scenario)


def test_one_tap_allocation_tells_the_bot(conn: sqlite3.Connection, w: dict[str, int]) -> None:
    txn = op(conn, w["card"], "a1", T0, -5_000)
    changed: list[int] = []

    async def scenario(client: TestClient) -> None:
        todo = await get(client, "/api/txns?view=todo")
        assert [t["id"] for t in todo["items"]] == [txn]
        detail = await get(client, f"/api/txns/{txn}")
        assert any(c["fund_id"] == w["personal"] for c in detail["choices"])
        assert detail["categories"]  # expense categories to pick from
        done = await post(client, f"/api/txns/{txn}/allocate", {"fund_id": w["personal"]})
        assert done["txn"]["status"] == "balanced"
        assert done["txn"]["allocations"][0]["amount"] == -5_000
        assert (await get(client, "/api/txns?view=todo"))["total"] == 0

    run(conn, scenario, changed=changed)
    assert changed == [txn]
    assert allocations(conn, txn) == [(-5_000, w["personal"], w["me"], None)]


def test_an_emergency_fund_needs_confirming(conn: sqlite3.Connection, w: dict[str, int]) -> None:
    txn = op(conn, w["card"], "a1", T0, -5_000)

    async def scenario(client: TestClient) -> None:
        body = {"fund_id": w["emergency"]}
        refused = await post(client, f"/api/txns/{txn}/allocate", body, status=400)
        assert "крайній випадок" in refused["error"]
        await post(client, f"/api/txns/{txn}/allocate", {**body, "confirmed": True})

    run(conn, scenario)
    assert allocation_status(conn, txn).state is AllocationState.BALANCED


def test_unknown_name_can_become_a_person_then_the_text_applies(
    conn: sqlite3.Connection, w: dict[str, int]
) -> None:
    txn = op(conn, w["card"], "a1", T0, -5_000)
    text = {"text": "сусід 20 хліб; я"}
    changed: list[int] = []

    async def scenario(client: TestClient) -> None:
        refused = await post(client, f"/api/txns/{txn}/allocate", text, status=400)
        assert refused["unknown"] == {"name": "Сусід", "kind": "person"}
        await post(client, "/api/names", {"kind": "person", "name": "Сусід"})
        done = await post(client, f"/api/txns/{txn}/allocate", text)
        assert [a["label"] for a in done["txn"]["allocations"]] == ["Сусід", "Особисті"]
        overview = await get(client, "/api/overview")
        (debt,) = overview["settlements"]
        assert debt["person"] == "Сусід" and debt["balance"] == -2_000
        history = await get(client, f"/api/people/{debt['person_id']}")
        assert history["events"][0]["amount"] == -2_000

    run(conn, scenario, changed=changed)
    assert changed == [txn]  # the refused attempt changed nothing


def test_unknown_name_can_become_a_fund(conn: sqlite3.Connection, w: dict[str, int]) -> None:
    txn = op(conn, w["card"], "a1", T0, -5_000)

    async def scenario(client: TestClient) -> None:
        await post(client, f"/api/txns/{txn}/allocate", {"text": "ремонт"}, status=400)
        await post(client, "/api/names", {"kind": "fund", "name": "ремонт"})
        done = await post(client, f"/api/txns/{txn}/allocate", {"text": "ремонт"})
        assert done["txn"]["allocations"][0]["label"] == "Ремонт"

    run(conn, scenario)


def test_category_tags_and_new_categories(conn: sqlite3.Connection, w: dict[str, int]) -> None:
    pay = op(conn, w["card"], "in1", T0, 90_000, mcc=4829, description="Від: Замовник")

    async def scenario(client: TestClient) -> None:
        url = f"/api/txns/{pay}/allocate"
        refused = await post(client, url, {"text": "я #ілюстрації"}, status=400)
        assert refused["unknown"] == {"name": "Ілюстрації", "kind": "category"}
        await post(client, "/api/names", {"kind": "category", "name": "Ілюстрації"}, status=400)
        await post(client, "/api/names", {"kind": "category", "name": "Ілюстрації", "txn_id": pay})
        await post(client, url, {"text": "я #ілюстрації"})
        await post(client, url, {"text": "#робота"})  # only a tag: changes the category
        detail = await get(client, f"/api/txns/{pay}")
        assert detail["txn"]["allocations"][0]["category"] == "Робота"
        assert "Ілюстрації" in [c["name"] for c in detail["categories"]]  # an income category

    run(conn, scenario)


def test_bad_requests_are_explained(conn: sqlite3.Connection, w: dict[str, int]) -> None:
    txn = op(conn, w["card"], "a1", T0, -5_000)

    async def scenario(client: TestClient) -> None:
        url = f"/api/txns/{txn}/allocate"
        assert "бракує" in (await post(client, url, {"text": "я 10"}, status=400))["error"]
        await post(client, url, {"text": "  "}, status=400)
        await post(client, url, {"text": "я " * 300}, status=400)
        await post(client, url, {"fund_id": 99_999}, status=400)
        await post(client, url, ["not", "an", "object"], status=400)
        await get(client, "/api/txns/99999", status=404)
        await get(client, "/api/month?month=2030-13", status=400)
        await post(client, "/api/names", {"kind": "planet", "name": "Марс"}, status=400)

    run(conn, scenario)
    assert allocations(conn, txn) == []


def test_search_and_month(conn: sqlite3.Connection, w: dict[str, int]) -> None:
    lamp = op(conn, w["card"], "a1", T0, -5_000, description="Лампа і дріт")
    op(conn, w["card"], "a2", T0 + 60, -7_000, description="Кава")
    logic.allocate_whole(conn, lamp, w["personal"])
    year, month = logic.parse_month("", now=T0)
    which = f"{year:04d}-{month:02d}"

    async def scenario(client: TestClient) -> None:
        found = await get(client, "/api/txns?q=лампа")
        assert [t["id"] for t in found["items"]] == [lamp]
        assert (await get(client, f"/api/txns?month={which}"))["total"] == 2
        report = await get(client, f"/api/month?month={which}")
        (line,) = report["expense"]
        assert line["total"] == 5_000
        url = f"/api/month/category?month={which}&kind=expense"
        category = await get(client, f"{url}&id={line['id']}")
        assert [(e["txn_id"], e["amount"]) for e in category["entries"]] == [(lamp, -5_000)]
        assert category["total"] == line["total"]
        assert (await get(client, url))["entries"] == []  # nothing without a category
        await get(client, f"{url}&id=99999", status=404)
        await get(client, f"{url}&id=x", status=400)

    run(conn, scenario)


def test_looking_at_a_person_does_not_open_a_settlement(
    conn: sqlite3.Connection, w: dict[str, int]
) -> None:
    async def scenario(client: TestClient) -> None:
        await get(client, f"/api/people/{w['aunt']}", status=404)

    run(conn, scenario)
    assert conn.execute("SELECT count(*) FROM fund WHERE is_settlement = 1").fetchone()[0] == 0


def test_the_page_is_served_locked_down(conn: sqlite3.Connection) -> None:
    async def scenario(client: TestClient) -> None:
        page = await client.get("/app/")
        assert page.status == 200
        assert "app.js" in await page.text()
        csp = page.headers["Content-Security-Policy"]
        assert "script-src 'self';" in csp
        for asset in ("app.js", "app.css"):
            assert (await client.get(f"/app/{asset}")).status == 200
        assert (await client.get("/app/api.py")).status == 404
        assert (await client.get("/app/%2e%2e%2fapi.py")).status == 404
        moved = await client.get("/app", allow_redirects=False)
        assert moved.status == 308
        api = await client.get("/api/overview")
        assert api.headers["Cache-Control"] == "no-store"

    run(conn, scenario)


# --- the bot side ------------------------------------------------------------


def test_a_change_in_the_app_updates_the_chat(conn: sqlite3.Connection, w: dict[str, int]) -> None:
    txn = op(conn, w["card"], "a1", T0, -5_000)
    logic.remember_message(conn, OWNER, 700, txn)
    logic.remember_message(conn, OWNER, 701, txn, role=logic.MessageRole.PROMPT, origin=700)
    bot = FakeBot()

    async def go() -> None:
        changed = app_listener(bot, BotContext(conn, OWNER))
        logic.allocate_whole(conn, txn, w["personal"])
        changed(txn)
        for _ in range(5):
            await asyncio.sleep(0)

    asyncio.run(go())
    assert bot.deleted == [701]  # the open prompt is gone
    edits = [text for name, text in bot.calls if name == "EditMessageText"]
    assert len(edits) == 1 and "✓ Особисті" in edits[0]


def test_menu_button_opens_the_app(conn: sqlite3.Connection) -> None:
    bot = FakeBot()
    asyncio.run(publish_commands(bot, BotContext(conn, OWNER, app_url="https://k.example/app/")))
    assert [name for name, _ in bot.calls][-1] == "SetChatMenuButton"


def test_the_profile_photo_is_uploaded_once(conn: sqlite3.Connection) -> None:
    for expected in (1, 0):  # the second start finds it unchanged
        bot = FakeBot()
        asyncio.run(publish_commands(bot, BotContext(conn, OWNER)))
        assert [name for name, _ in bot.calls].count("SetMyProfilePhoto") == expected


def test_a_round_up_into_a_jar_is_one_line(conn: sqlite3.Connection, w: dict[str, int]) -> None:
    card = op(conn, w["card"], "c1", T0, -440, description="На чорний день")
    op(conn, w["save"], "j1", T0 + 2, 440, description="До 10₴")
    link_own_transfers(conn)

    async def scenario(client: TestClient) -> None:
        listed = await get(client, "/api/txns")
        assert [t["id"] for t in listed["items"]] == [card]
        (line,) = listed["items"]
        assert line["partner"] and line["partner_description"] == "До 10₴"
        assert [t["id"] for t in (await get(client, "/api/txns?q=до 10"))["items"]] == [card]

    run(conn, scenario)


def test_top_ups_are_inside_their_payment(conn: sqlite3.Connection, w: dict[str, int]) -> None:
    shop = op(conn, w["card"], "p1", T0, -22_707)
    child = op(conn, w["card"], "c1", T0 + 1, -293)
    op(conn, w["save"], "j1", T0 + 2, 293, description="До 10₴")
    process_own_transfers(conn)

    async def scenario(client: TestClient) -> None:
        for path in ("/api/txns", "/api/txns?q=до 10"):
            assert [t["id"] for t in (await get(client, path))["items"]] == [shop]
        detail = await get(client, f"/api/txns/{shop}")
        assert [t["id"] for t in detail["top_ups"]] == [child]
        assert (await get(client, f"/api/txns/{child}"))["cause"]["id"] == shop

        # In the fund: one line for the top-ups while the payment is undecided,
        # then a part of the payment's own line.
        path = f"/api/funds/{w['personal']}"
        (event,) = (await get(client, path))["events"]
        assert (event["txn_id"], event["amount"], event["note"]) == (shop, -293, "на банки")
        logic.allocate_whole(conn, shop, w["personal"])
        fund = await get(client, path)
        (event,) = fund["events"]
        assert (event["txn_id"], event["amount"], event["top_ups"]) == (shop, -22_707, -293)
        assert fund["balance"] == fund["opening"] - 23_000

    run(conn, scenario)


def test_undecided_ones_by_month(conn: sqlite3.Connection, w: dict[str, int]) -> None:
    done = op(conn, w["card"], "a1", T0, -100)
    undecided = op(conn, w["card"], "a2", T0 + 1, -200)
    old = op(conn, w["card"], "a3", T0 - 400 * 86_400, -300)
    logic.allocate_whole(conn, done, w["personal"])

    async def scenario(client: TestClient) -> None:
        data = await get(client, "/api/txns?open=1")
        assert [t["id"] for t in data["items"]] == [undecided, old]
        assert [m["open"] for m in data["months"]] == [1, 1]
        page = await get(client, "/api/txns?limit=1")
        assert len(page["items"]) == 1 and page["total"] == 3
        await get(client, "/api/txns?limit=x", status=400)

    run(conn, scenario)


def test_comment_and_category_go_with_the_fund(conn: sqlite3.Connection, w: dict[str, int]) -> None:
    txn = op(conn, w["card"], "a1", T0, -184_925)

    async def scenario(client: TestClient) -> None:
        url = f"/api/txns/{txn}/allocate"
        await post(client, url, {"tag": "Кафе"}, status=400)
        body = {"fund_id": w["personal"], "note": "2 кави, булочка", "tag": "Кафе"}
        (part,) = (await post(client, url, body))["txn"]["allocations"]
        assert (part["note"], part["category"]) == ("2 кави, булочка", "Кафе")
        (part,) = (await post(client, url, {"note": ""}))["txn"]["allocations"]
        assert (part["note"], part["category"]) == (None, "Кафе")

    run(conn, scenario)


def test_a_payment_is_renamed(conn: sqlite3.Connection, w: dict[str, int]) -> None:
    paid = op(conn, w["card"], "a1", T0, -5_000, description="VYHADANYI 12")
    logic.allocate_whole(conn, paid, w["personal"])
    url = f"/api/txns/{paid}/name"
    told: list[int] = []

    async def scenario(client: TestClient) -> None:
        renamed = {"name": "Моя крамниця", "original": "VYHADANYI 12"}
        assert await post(client, url, {"name": " Моя  крамниця "}) == renamed
        # The bank sends the operation again (a hold settles): the name stays.
        op(conn, w["card"], "a1", T0, -5_000, description="VYHADANYI 12", hold=False, mcc=5411)
        shown = (await get(client, f"/api/txns/{paid}"))["txn"]
        assert (shown["description"], shown["original"]) == ("Моя крамниця", "VYHADANYI 12")
        for q in ("крамниця", "vyhadanyi"):  # found by both
            assert (await get(client, f"/api/txns?q={q}"))["total"] == 1
            assert "Моя крамниця" in logic.find_report(conn, q)
        raw = conn.execute("SELECT description FROM txn WHERE id = ?", (paid,)).fetchone()[0]
        assert raw == "VYHADANYI 12"  # what categories are learnt from
        await post(client, url, {"name": "я" * 101}, status=400)
        await post(client, url, {}, status=400)
        await post(client, "/api/txns/99999/name", {"name": "x"}, status=404)
        await post(client, "/api/receipts/99999/name", {"name": "x"}, status=404)
        assert await post(client, url, {"name": ""}) == {"name": "VYHADANYI 12", "original": None}

    run(conn, scenario, changed=told)
    assert told == [paid, paid]


def test_note_is_kept_before_allocating(conn: sqlite3.Connection, w: dict[str, int]) -> None:
    whole = op(conn, w["card"], "a1", T0, -63_500)
    split = op(conn, w["card"], "a2", T0 + 60, -10_000)
    changed: list[int] = []

    async def scenario(client: TestClient) -> None:
        url = f"/api/txns/{whole}/allocate"
        txn = (await post(client, url, {"note": " настільна  лампа "}))["txn"]
        assert (txn["note"], txn["status"]) == ("настільна лампа", "unallocated")
        assert changed == [whole]
        found = await get(client, "/api/txns?q=" + "лампа")
        assert [t["id"] for t in found["items"]] == [whole]
        # e.g. a fund button in the bot, which knows nothing of the note
        logic.allocate_whole(conn, whole, w["personal"])
        txn = (await get(client, f"/api/txns/{whole}"))["txn"]
        assert (txn["note"], txn["allocations"][0]["note"]) == (None, "настільна лампа")

        # a cleared field does not bring the old note back
        url = f"/api/txns/{split}/allocate"
        await post(client, url, {"note": "старе"})
        txn = (await post(client, url, {"fund_id": w["personal"], "note": ""}))["txn"]
        assert txn["allocations"][0]["note"] is None

    run(conn, scenario, changed=changed)


def test_kept_note_goes_to_the_owners_part(conn: sqlite3.Connection, w: dict[str, int]) -> None:
    txn = op(conn, w["card"], "a1", T0, -10_000)
    create_person(conn, "Олена")

    async def scenario(client: TestClient) -> None:
        body = {"text": "олена 40; я", "note": "квитки"}
        parts = (await post(client, f"/api/txns/{txn}/allocate", body))["txn"]["allocations"]
        assert [(p["amount"], p["note"]) for p in parts] == [(-4_000, None), (-6_000, "квитки")]

    run(conn, scenario)


def test_counterparty_is_shown_when_the_description_lacks_it(
    conn: sqlite3.Connection, w: dict[str, int]
) -> None:
    txn = op(conn, w["card"], "a1", T0, -10_000)
    for name, description, shown in [
        ("ФОП Вигаданий", "Оплата рахунку", "ФОП Вигаданий"),
        ("Олена Т.", "Олена Т.", None),
        (None, "Кавʼярня", None),
    ]:
        conn.execute(
            "UPDATE txn SET counter_name = ?, description = ? WHERE id = ?",
            (name, description, txn),
        )
        view = logic.load_txn(conn, txn)
        assert view is not None and view.counterparty == shown


def test_balance_after_an_operation(conn: sqlite3.Connection, w: dict[str, int]) -> None:
    known, unknown = (op(conn, w["card"], ext_id, T0, -10_000) for ext_id in ("a1", "a2"))
    conn.execute("UPDATE txn SET balance = 0 WHERE id = ?", (known,))
    conn.execute("UPDATE txn SET balance = NULL WHERE id = ?", (unknown,))

    async def scenario(client: TestClient) -> None:
        assert (await get(client, f"/api/txns/{known}"))["txn"]["balance"] == 0
        assert (await get(client, f"/api/txns/{unknown}"))["txn"]["balance"] is None

    run(conn, scenario)


def test_deduction_from_the_app(conn: sqlite3.Connection, w: dict[str, int]) -> None:
    first = op(conn, w["card"], "i1", NOW - 20 * 86_400, 100_000)
    paid = op(conn, w["card"], "o1", NOW - 10 * 86_400, -10_000)
    second = op(conn, w["card"], "i2", NOW - 86_400, 50_000)

    async def scenario(client: TestClient) -> None:
        assert (await get(client, "/api/deduction")) == {"on": False}
        body = {"name": "Десятина", "percent": "10", "since": "2030-01-01"}
        await post(client, "/api/deduction", {**body, "percent": "багато"}, status=400)
        await post(client, "/api/deduction", {**body, "since": "колись"}, status=400)
        await post(client, "/api/deduction", body)
        for txn in (first, second):
            logic.allocate_text(conn, txn, parse_allocation("я #робота"))
        logic.allocate_text(conn, paid, parse_allocation("я #десятина"))
        data = await get(client, "/api/deduction")  # since the last payment
        assert (data["due"], data["income"], data["share"]) == (5_000, 50_000, 5_000)
        assert data["percent"] == "10"
        assert [e["txn_id"] for e in data["incomes"]] == [second]
        assert [e["txn_id"] for e in data["payments"]] == [paid]
        assert data["every"] == "month"  # unless chosen
        await post(client, "/api/deduction", {**body, "every": "fortnight"}, status=400)
        await post(client, "/api/deduction", {**body, "every": "week"})
        data = await get(client, "/api/deduction?period=current")
        assert (data["every"], data["labels"]["current"]) == ("week", "Цей тиждень")
        assert data["until"] - data["since"] == 7 * 86_400
        before = await get(client, "/api/deduction?period=previous")
        assert before["until"] == data["since"]
        assert (await get(client, "/api/deduction?period=all"))["share"] == 15_000
        # Last week's income is there; what does not count says why.
        week = before["since"] + 86_400
        good = op(conn, w["card"], "w1", week, 70_000)
        logic.allocate_text(conn, good, parse_allocation("я #робота"))
        back = op(conn, w["card"], "w2", week + 1, 3_000)
        logic.allocate_text(conn, back, parse_allocation("я #повернення"))
        op(conn, w["card"], "w3", week + 2, 4_000)
        before = await get(client, "/api/deduction?period=previous")
        assert [e["txn_id"] for e in before["incomes"]] == [good]
        assert [e["reason"] for e in before["skipped"]] == ["undecided", "category"]
        # Counting that category too takes the income in, although it was decided before.
        (source,) = [s for s in before["sources"] if s["name"] == "Повернення"]
        assert source["counted"] is False
        await post(client, "/api/deduction/source", {"id": source["id"], "counted": True})
        after = await get(client, "/api/deduction?period=previous")
        assert after["income"] == before["income"] + 3_000
        await post(client, "/api/deduction/source", {"id": source["id"], "counted": False})
        await post(client, "/api/deduction/source", {"id": 99_999, "counted": True}, status=404)
        await post(client, "/api/deduction/source", {"id": "1", "counted": 1}, status=400)
        await post(client, "/api/deduction", {**body, "since": "2030-03-17"})
        early = await get(client, "/api/deduction?period=previous")
        assert early["until"] <= early["started"] and early["incomes"] == []
        assert "early" in [e["reason"] for e in early["skipped"]]
        assert early["early"] == {"count": 3, "income": 220_000}  # only what would count
        assert "не враховано: 3 на 2 200,00 ₴" in logic.deduction_report(conn)
        await post(client, "/api/deduction", body)
        await get(client, "/api/deduction?period=era", status=400)

    run(conn, scenario)
    assert "Після сплати" in logic.deduction_report(conn)
    assert "Минулий тиждень" in logic.deduction_report(conn)


def test_deduction_from_payment_to_payment(conn: sqlite3.Connection, w: dict[str, int]) -> None:
    """No fixed day: a period ends when the owner pays, to however many recipients that day."""
    day = 86_400

    def income(ext_id: str, time: int, amount: int) -> None:
        txn = op(conn, w["card"], ext_id, time, amount)
        logic.allocate_text(conn, txn, parse_allocation("я #робота"))

    def pay(ext_id: str, time: int, amount: int) -> None:
        txn = op(conn, w["card"], ext_id, time, -amount)
        logic.allocate_text(conn, txn, parse_allocation("я #десятина"))

    async def scenario(client: TestClient) -> None:
        async def spans() -> list[int]:
            return [
                (await get(client, f"/api/deduction?period={p}"))["income"]
                for p in ("current", "previous")
            ]

        body = {"name": "Десятина", "percent": "10", "since": "2030-01-01", "every": "payment"}
        await post(client, "/api/deduction", body)
        income("i1", NOW - 20 * day, 100_000)
        data = await get(client, "/api/deduction?period=previous")  # nothing paid yet
        assert (data["period"], data["income"], data["until"]) == ("current", 100_000, None)
        assert data["labels"] == {"current": "Після сплати", "previous": None}
        pay("p1", NOW - 15 * day, 10_000)
        assert await spans() == [0, 100_000]
        income("i2", NOW - 10 * day, 50_000)
        pay("p2", NOW - 6 * day, 2_000)
        pay("p3", NOW - 6 * day + 60, 3_000)  # the same day, another recipient
        income("i3", NOW - day, 70_000)
        assert await spans() == [70_000, 50_000]
        assert (await get(client, "/api/deduction"))["due"] == 7_000

    run(conn, scenario)
    report = logic.deduction_report(conn)
    assert report.count("Після сплати") == 1 and "Попередня сплата" in report


def test_overpayment_can_be_forgotten(conn: sqlite3.Connection, w: dict[str, int]) -> None:
    """The payment covered income from before the start, so it looks like too much."""
    day = 86_400

    def add(ext_id: str, time: int, amount: int, text: str) -> None:
        logic.allocate_text(conn, op(conn, w["card"], ext_id, time, amount), parse_allocation(text))

    def date_of(time: int) -> str:
        return datetime.fromtimestamp(time, logic.LOCAL_TZ).date().isoformat()

    async def scenario(client: TestClient) -> None:
        async def state() -> tuple[int, int, int]:
            data = await get(client, "/api/deduction")
            return data["due"], data["overpaid"], data["forgiven"]

        await post(client, "/api/deduction/reset", {"date": date_of(NOW)}, status=400)  # off
        body = {"name": "Десятина", "percent": "10", "every": "payment"}
        await post(client, "/api/deduction", {**body, "since": date_of(NOW - 10 * day)})
        add("i1", NOW - 9 * day, 20_000, "я #робота")
        add("p1", NOW - 6 * day, -42_000, "я #десятина")
        add("i2", NOW - 2 * day, 554_000, "я #робота")
        assert await state() == (55_400 - 40_000, 40_000, 0)
        for bad in (date_of(NOW + 2 * day), date_of(NOW - 8 * day), "колись", None):
            sent = {} if bad is None else {"date": bad}
            await post(client, "/api/deduction/reset", sent, status=400)
        # Whatever day after the payment is chosen, the later income is due in full.
        for time in (NOW, NOW - 6 * day):
            await post(client, "/api/deduction/reset", {"date": date_of(time)})
            assert await state() == (55_400, 40_000, 40_000)
        shown = (await get(client, "/api/deduction"))["reset"]
        assert date_of(shown) == date_of(NOW - 6 * day)
        assert "Скинуто переплату" in logic.deduction_report(conn)
        # What is overpaid afterwards counts again, and paying too little is never forgotten.
        add("p2", NOW - day, -60_000, "я #десятина")
        assert await state() == (-4_600, 44_600, 40_000)
        await post(client, "/api/deduction/reset", {"date": None})
        assert await state() == (-44_600, 44_600, 0)

    run(conn, scenario)


@pytest.mark.parametrize(
    ("period", "current", "previous"),
    [
        ("day", ("2030-01-02", "2030-01-03"), ("2030-01-01", "2030-01-02")),
        ("week", ("2029-12-31", "2030-01-07"), ("2029-12-24", "2029-12-31")),
        ("month", ("2030-01-01", "2030-02-01"), ("2029-12-01", "2030-01-01")),
        ("quarter", ("2030-01-01", "2030-04-01"), ("2029-10-01", "2030-01-01")),
        ("year", ("2030-01-01", "2031-01-01"), ("2029-01-01", "2030-01-01")),
    ],
)
def test_deduction_periods(
    period: str, current: tuple[str, str], previous: tuple[str, str]
) -> None:
    def at(text: str) -> int:
        return int(datetime.fromisoformat(text).replace(tzinfo=logic.LOCAL_TZ).timestamp())

    now = at("2030-01-02") + 3_600  # a Wednesday
    for back, (start, end) in enumerate((current, previous)):
        assert deduction.period_bounds(period, now, back=back) == (at(start), at(end))


def test_fund_screen(conn: sqlite3.Connection, w: dict[str, int]) -> None:
    txn = op(conn, w["card"], "a1", T0, -5_000)
    logic.allocate_whole(conn, txn, w["personal"], note="кава")

    async def scenario(client: TestClient) -> None:
        fund = await get(client, f"/api/funds/{w['personal']}")
        (event,) = fund["events"]
        assert (event["txn_id"], event["amount"], event["note"]) == (txn, -5_000, "кава")
        assert fund["month"] == {"in": 0, "out": -5_000}
        await get(client, "/api/funds/999", status=404)

    run(conn, scenario)


def test_import_from_the_app(conn: sqlite3.Connection, w: dict[str, int]) -> None:
    op(conn, w["card"], "a1", T0, -5_000)
    started: list[bool] = []

    async def scenario(client: TestClient) -> None:
        body = {"since": "2030-01-01", "accounts": [w["card"]]}
        assert (await get(client, "/api/import"))["available"] is False
        await post(client, "/api/import", body, status=503)
        client.app[WEBAPP_KEY].start_import = lambda: started.append(True)
        await post(client, "/api/import", {**body, "accounts": []}, status=400)
        assert (await get(client, "/api/overview"))["import"] is None
        data = await post(client, "/api/import", body)
        state = (await get(client, "/api/overview"))["import"]
        assert (state["running"], state["percent"], state["error"]) == (True, 0, None)
        assert state["requests_left"] == data["requests_left"]
        assert data["running"] and data["requests_left"] >= 1 and started == [True]
        await post(client, "/api/import", body, status=400)  # already running
        data = await post(client, "/api/import", {"stop": True})
        assert not data["running"] and data["tasks"][0]["status"] == "stopped"

    run(conn, scenario)


def test_split_payment_with_a_deduction(conn: sqlite3.Connection, w: dict[str, int]) -> None:
    deduction.enable(conn, "Десятина", 1_000, since=T0 - 1)
    comment = "Десятина 1 200,50₴ + Цдака (100 грн)"
    txn = op(conn, w["card"], "p1", T0, -130_050, mcc=4829, comment=comment)
    url = f"/api/txns/{txn}"

    def paid() -> int:
        status = deduction.status(conn)
        assert status is not None
        return status.paid

    async def scenario(client: TestClient) -> None:
        data = await get(client, url)
        assert data["proposal"].startswith("Десятина") and "Цдака" in data["proposal"]
        parts = (await post(client, url + "/allocate", {"proposal": True}))["txn"]["allocations"]
        assert [(p["amount"], p["category"], p["note"]) for p in parts] == [
            (-120_050, "Десятина", None),
            (-10_000, None, "Цдака"),
        ]
        assert paid() == 120_050
        # A category for all parts at once would count the other one as paid, too.
        await post(client, url + "/allocate", {"tag": "Десятина"}, status=400)
        body = {"tag": "Благодійність", "note": "цдака за тиждень", "part": parts[1]["id"]}
        parts = (await post(client, url + "/allocate", body))["txn"]["allocations"]
        assert [p["category"] for p in parts] == ["Десятина", "Благодійність"]
        await post(client, url + "/allocate", {**body, "part": 999}, status=400)
        # Named only in the comments of the parts.
        text = {"text": "особисті 1200,50 десятина; особисті 100 цдака"}
        parts = (await post(client, url + "/allocate", text))["txn"]["allocations"]
        assert [p["category"] for p in parts] == ["Десятина", None]
        assert paid() == 120_050

    run(conn, scenario)


def test_deduction_is_not_guessed_for_parts_of_a_split(
    conn: sqlite3.Connection, w: dict[str, int]
) -> None:
    deduction.enable(conn, "Десятина", 1_000, since=T0 - 1)
    first = op(conn, w["card"], "p1", T0, -1_000, mcc=4829, description="Фонд Приклад")
    logic.allocate_text(conn, first, parse_allocation("я #десятина"))  # learned for this payee
    second = op(conn, w["card"], "p2", T0 + 1, -3_000, mcc=4829, description="Фонд Приклад")
    logic.allocate_text(conn, second, parse_allocation("я 20 #десятина; я 10 інше щось"))
    view = logic.load_txn(conn, second)
    assert view is not None and [a.category for a in view.allocations] == ["Десятина", None]


def test_statement_around_an_operation(conn: sqlite3.Connection, w: dict[str, int]) -> None:
    ids = [op(conn, w["card"], f"a{n}", T0 + 1_000 * n, -10_000 - n) for n in range(5)]
    child = op(conn, w["card"], "c1", T0 + 2_001, -100)  # 1 % of the third
    jar_side = op(conn, w["save"], "j1", T0 + 2_002, 100, description="1%")
    process_own_transfers(conn)

    async def scenario(client: TestClient) -> None:
        path = f"/api/txns/{ids[2]}/around?newer=1&older=1"
        data = await get(client, path)
        assert [t["id"] for t in data["items"]] == [ids[3], ids[2], ids[1]]
        assert (data["focus"], data["newer"], data["older"]) == (ids[2], 1, 1)
        everything = await get(client, f"/api/txns/{ids[4]}/around")
        assert len(everything["items"]) == 5 and everything["older"] == 0
        # What is folded into the payment leads to the payment.
        for folded in (child, jar_side):
            assert (await get(client, f"/api/txns/{folded}/around"))["focus"] == ids[2]
        await get(client, "/api/txns/99999/around", status=404)
        await get(client, f"/api/txns/{ids[2]}/around?newer=x", status=400)

    run(conn, scenario)


def test_person_history_leads_to_the_operations(
    conn: sqlite3.Connection, w: dict[str, int]
) -> None:
    txn = op(conn, w["card"], "a1", T0, -5_000)
    logic.allocate_text(conn, txn, parse_allocation("тітка 20 хліб; я"))
    record_debt(conn, w["aunt"], 1_000, i_owe=True, time=T0 + 1, note="готівка")

    async def scenario(client: TestClient) -> None:
        events = (await get(client, f"/api/people/{w['aunt']}"))["events"]
        assert [(e["txn_id"], e["amount"]) for e in events] == [(None, 1_000), (txn, -2_000)]

    run(conn, scenario)


def test_current_split_as_text_reads_back_the_same(
    conn: sqlite3.Connection, w: dict[str, int]
) -> None:
    create_fund(conn, "Відпустка 2026", w["me"], FundKind.TARGET)
    txn = op(conn, w["card"], "a1", T0, -22_675)
    text = (
        'я 100,50 "2 кави, булочка" #Кафе\n"Відпустка 2026" 50 #Продукти\n'
        "Чорний день! 26,25 ремонт #Дім\nТітка 50 хліб #Продукти"
    )

    async def scenario(client: TestClient) -> None:
        url = f"/api/txns/{txn}"
        assert (await get(client, url))["text"] == ""
        done = await post(client, url + "/allocate", {"text": text})
        assert done["text"] == text
        again = await post(client, url + "/allocate", {"text": done["text"]})
        assert again["text"] == text
        # Something is left over: the answer says who may take it.
        body = {"text": "Тітка 50 хліб"}
        missing = (await post(client, url + "/allocate", body, status=400))["missing"]
        assert missing["amount"] == 17_675
        choices = {c["label"]: c["text"] for c in missing["choices"]}
        assert choices["Відпустка 2026"] == '"Відпустка 2026"' and "👤 Тітка" in choices
        assert choices["Особисті"] == "я" and "Чорний день" not in choices
        body = {"text": "Тітка 50 хліб\n" + choices["Відпустка 2026"]}
        assert (await post(client, url + "/allocate", body))["text"].endswith("176,75 #Продукти")

    run(conn, scenario)


def test_note_moves_with_the_money(conn: sqlite3.Connection, w: dict[str, int]) -> None:
    txn = op(conn, w["card"], "a1", T0, -10_000)

    def notes() -> list[str | None]:
        return [a[3] for a in allocations(conn, txn)]

    logic.allocate_whole(conn, txn, w["personal"], note="музика")
    logic.allocate_text(conn, txn, parse_allocation("тітка"))
    assert notes() == ["музика"]
    logic.allocate_text(conn, txn, parse_allocation("тітка 50; я"))
    assert notes() == ["музика", "музика"]
    logic.allocate_text(conn, txn, parse_allocation("тітка 40; я"))  # removed on purpose
    assert notes() == [None, None]
    logic.allocate_whole(conn, txn, w["personal"], note="інше")
    logic.allocate_whole(conn, txn, w["brakes"])
    assert notes() == ["інше"]


def test_categories_from_the_app(conn: sqlite3.Connection, w: dict[str, int]) -> None:
    txn = op(conn, w["card"], "a1", T0, -1_000)
    logic.allocate_text(conn, txn, parse_allocation("я #кафе"))

    async def scenario(client: TestClient) -> None:
        async def ids() -> dict[str, int]:
            return {c["name"]: c["id"] for c in (await get(client, "/api/categories"))["items"]}

        found = await ids()
        cafe = f"/api/categories/{found['Кафе']}"
        await post(client, cafe, {"name": " "}, status=400)
        assert "вже є" in (await post(client, cafe, {"name": "дім"}, status=400))["error"]
        await post(client, cafe, {"name": "Кавʼярні"})
        await post(client, cafe, {"merge": found["Робота"]}, status=400)
        await post(client, cafe, {"merge": found["Дім"]})
        await post(client, cafe, {"delete": True}, status=404)
        items = (await get(client, "/api/categories"))["items"]
        assert [c["used"] for c in items if c["name"] == "Дім"] == [1]
        await post(client, f"/api/categories/{found['Дім']}", {"delete": True})
        assert "Дім" not in await ids()
        # No model is set up: the app does not offer it.
        assert (await get(client, f"/api/txns/{txn}"))["assistant"] is False
        await post(client, f"/api/txns/{txn}/suggest", {}, status=503)

    run(conn, scenario)


def test_old_undecided_can_be_hidden(conn: sqlite3.Connection, w: dict[str, int]) -> None:
    now = int(conn.execute("SELECT unixepoch()").fetchone()[0])
    old, older = now - 60 * 86_400, now - 90 * 86_400
    for n, time in enumerate((now - 100, old, older)):
        op(conn, w["card"], f"a{n}", time, -1_000)
    date_of = lambda time: datetime.fromtimestamp(time, logic.LOCAL_TZ).date().isoformat()  # noqa: E731

    async def scenario(client: TestClient) -> None:
        async def state() -> tuple[int, int]:
            data = await get(client, "/api/txns?view=todo")
            return data["total"], data["stale"]

        assert await state() == (1, 2)
        await post(client, "/api/stale", {}, status=400)
        await post(client, "/api/stale", {"date": "2050-01-01"}, status=400)
        await post(client, "/api/stale", {"date": date_of(older)})
        assert await state() == (1, 1)
        hidden = (await get(client, "/api/txns?view=todo"))["hidden"]
        assert date_of(hidden) == date_of(older)
        await post(client, "/api/stale", {"date": date_of(old)})
        assert await state() == (1, 0)  # the recent one still waits
        assert (await get(client, "/api/txns?open=1"))["total"] == 3  # and all can be found
        await post(client, "/api/stale", {"date": None})
        assert await state() == (1, 2)

    run(conn, scenario)


def test_no_table_is_scanned_for_every_operation(
    conn: sqlite3.Connection, w: dict[str, int]
) -> None:
    """With thousands of operations a subquery without an index makes every screen crawl."""
    paid = op(conn, w["card"], "a1", T0, -9_100)
    op(conn, w["card"], "a2", T0 + 2, -900, mcc=4829)
    op(conn, w["save"], "j2", T0 + 2, 900, description="До 10₴")
    process_own_transfers(conn)
    deduction.enable(conn, "Десятина", 1_000, since=T0 - 1)
    wallet.open_wallet(conn, 0, now=T0 - 1)
    wallet.link(conn, op(conn, w["card"], "a3", T0 + 9, -5_000, mcc=6011))
    seen: set[str] = set()

    async def scenario(client: TestClient) -> None:
        conn.set_trace_callback(seen.add)
        await post(client, f"/api/txns/{paid}/allocate", {"fund_id": w["personal"]})
        for path in (
            "overview",
            "txns",
            "txns?view=todo",
            "txns?q=кава",
            "txns?open=1&month=2030-03",
            f"txns/{paid}",
            f"txns/{paid}/around",
            "month",
            f"funds/{w['personal']}",
            "deduction?period=all",
            "wallet",
        ):
            await get(client, "/api/" + path)
        conn.set_trace_callback(None)

    run(conn, scenario)
    selects = [q for q in seen if q.lstrip().startswith("SELECT")]
    assert len(selects) > 20
    for query in selects:
        repeated: set[int] = set()  # plan nodes run once per row of the outer query
        for node, parent, _, detail in conn.execute("EXPLAIN QUERY PLAN " + query):
            if parent in repeated or detail.startswith("CORRELATED"):
                repeated.add(node)
                # "d" is the one-row setting inside the fund_balance view.
                one_row = detail in ("SCAN CONSTANT ROW", "SCAN d")
                assert one_row or not detail.startswith("SCAN"), f"{detail}\n{query}"
