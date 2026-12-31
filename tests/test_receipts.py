"""Receipts: the text to items, finding the payment, the queue, the API and the bot.

The texts are made up, with the kinds of mistakes Tesseract makes on photos.
"""

from __future__ import annotations

import asyncio
import dataclasses
import io
import json
import shutil
import sqlite3
from datetime import datetime
from itertools import chain
from typing import Any

import pytest
import zxingcpp
from aiogram.exceptions import TelegramBadRequest
from aiogram.types import Update
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer
from PIL import Image, ImageDraw, ImageFont

from kalyta import (
    fiscal,
    ocr,
    paddle,
    payment_slip,
    pdf,
    pile,
    qr_check,
    reading,
    receipt_files,
    receipt_link,
    receipt_xml,
    receipts,
    wallet,
)
from kalyta.bot import logic
from kalyta.bot.app import (
    BotContext,
    app_listener,
    build_dispatcher,
    receipt_listener,
    receipt_read,
)
from kalyta.ledger import LedgerError
from kalyta.llm import question
from kalyta.receipt_text import LOCAL_TZ, Item, Receipt, parse_qr, read
from kalyta.webapp.api import WebApp, add_routes
from tests.bot_helpers import OWNER, T0, FakeBot, op, run_updates, update
from tests.test_webapp import AUTH, TOKEN, get, post, run

NOW = T0 + 3600
PRINTED = datetime.fromtimestamp(T0, LOCAL_TZ)
STAMP = PRINTED.strftime("%d.%m.%Y %H-%M-%S")
QR = (
    "https://cabinet.tax.gov.ua/cashregs/check?id=1234567&date="
    f"{PRINTED:%Y%m%d}&time= {PRINTED:%H:%M:%S}&fn=4000000001&sm=150.50&mac=abc"
)

TEXT = f"""
    ТОВ "ВИГАДАНИЙ МАГАЗИН"
  м. Містечко, вул. Перша, 1
         ПН 000000000000
АРТ № 1001 Ліхтар кишеньковий
синій 1ШТ                           50,00 A
Штрихкод 4820000000001
АРТ № 1700 Батарейки сольові        100,503
----------------------------
ІДЕНТ. ЕКВАЙРА                 ZZ01
ТЕРМІНАЛ                       ZZ0001
СУМА                        150,50 грн
До сплати                   150,50
     {STAMP}
"""


def test_items_total_and_moment_are_read() -> None:
    found = read([TEXT], now=NOW)
    assert found.shop == "ВИГАДАНИЙ МАГАЗИН"
    assert found.total == 15050 and found.adds_up
    assert found.printed_at == T0 - PRINTED.second and found.exact_time
    assert [(i.name, i.amount) for i in found.items] == [
        ("Ліхтар кишеньковий синій 1ШТ", 5000),
        ("Батарейки сольові", 10050),
    ]


def test_weighed_goods_and_the_price_of_one_piece() -> None:
    text = """Крамниця вигадана
1.250 х 64.00
Яблука зелені.
80.00
2 шт x 12.00
Булочка здобна             24.00 A
Безготівкова            104.00 ГРН
"""
    items = read([text], now=NOW).items
    assert [(i.name, i.amount, i.quantity) for i in items] == [
        ("Яблука зелені", 8000, "1.250 × 64.00"),
        ("Булочка здобна", 2400, "2 × 12.00"),
    ]


def test_a_repeated_price_and_a_discount() -> None:
    text = """Крамниця вигадана
Шоколад чорний 90 г
30,00
30,00 A
Знижка 5,00
СУМА 25,00
"""
    found = read([text], now=NOW)
    assert found.adds_up
    assert [i.amount for i in found.items] == [3000, -500]


def test_discounts_that_come_to_the_total_are_still_discounts() -> None:
    text = """Крамниця вигадана
Штрихкод 4820000000001
Хліб вигаданий    32,00 А
3НМЖКА    -16,00 А
Булка вигадана    34,00 А
3НМЖКА    -17,00 А
СУМА    33,00 ГРН
"""
    found = read([text], now=NOW)
    assert found.clean
    assert [(i.name, i.amount) for i in found.items] == [
        ("Хліб вигаданий", 3200),
        ("Знижка", -1600),
        ("Булка вигадана", 3400),
        ("Знижка", -1700),
    ]


def test_long_names_between_the_code_and_the_price() -> None:
    text = """Крамниця вигадана
          Штрих код 4820000000001
    1     Коржик 0,5 кг Вигаданий
          хліб Приклад нарізний               30.50 А
    2     0.100 X 300.00
          Штрих код 40000
          Сиp напiвтвepдий
          EXAMPLE Гірський 45%
          Країна, вагов                       30.00 А
          Штрих код 4820000000002
    3     Ковбаса 450 г Вигадана
          Гільдія Приклад в/к в/с
          вак/                         100.00 А
          ЗНИЖКА                       -10.00 А
          ЦІНА КГ/ШТ ЗІ ЗНИЖКОЮ 90.00 А
    БЕЗГОТІВКОВА                       150.50 ГРН
"""
    found = read([paddle.unmixed(text)], now=NOW)
    assert found.clean
    assert [(i.name, i.amount, i.quantity) for i in found.items] == [
        ("Коржик 0,5 кг Вигаданий хліб Приклад нарізний", 3050, None),
        ("Сир напівтвердий EXAMPLE Гірський 45% Країна, вагов", 3000, "0.100 × 300.00"),
        ("Ковбаса 450 г Вигадана Гільдія Приклад в/к в/с вак", 10000, None),
        ("Знижка", -1000, None),
    ]


def test_a_number_at_the_end_of_a_name_is_not_thousands() -> None:
    text = """Крамниця вигадана
Штрихкод 4820000000001
Лампа біла 1    146.00А
Шафа вигадана    1 200.00 А
СУМА    1 346.00
"""
    found = read([text], now=NOW)
    assert found.total == 134600
    assert [(i.name, i.amount) for i in found.items] == [
        ("Лампа біла 1", 14600),
        ("Шафа вигадана", 120000),
    ]


def test_reads_again_until_the_prices_add_up() -> None:
    asked = []

    def ways() -> Any:
        for text in (TEXT.replace("50,00 A", "60,00 A"), TEXT, "never needed"):
            asked.append(text)
            yield text

    assert read(ways(), now=NOW).adds_up
    assert len(asked) == 2


def test_does_not_pretend_that_wrong_prices_add_up() -> None:
    found = read([TEXT.replace("50,00 A", "60,00 A")], now=NOW)
    assert found.missing == -1000 and not found.adds_up
    # No total in sight: the prices are not evidence for themselves.
    assert not read(["Крамниця\nМолоко 2,5%\n44,00 A\n"], now=NOW).adds_up


def test_a_sum_that_fits_by_chance_is_not_trusted() -> None:
    by_chance = """Крамниця вигадана
Ліхтар синій       21,00 A
21,00
21,00
Лампа біла         95,00 A
СУМА  158,00
"""
    good = """Крамниця вигадана
Ліхтар синій       21,00 A
Батарейки сольові  42,00 A
4,90
Лампа біла
9500
СУМА  158,00
"""
    found = read([by_chance, good], now=NOW)
    assert [i.amount for i in found.items] == [2100, 4200, 9500] and found.clean
    assert not read([by_chance], now=NOW).clean


def test_a_misread_year_is_this_one() -> None:
    wrong = PRINTED.strftime("%d.%m.2926 %H-%M")
    assert read([TEXT.replace(STAMP, wrong)], now=NOW).printed_at == T0 - PRINTED.second


@pytest.mark.parametrize("text", ["", "\n\n", "@@ ## 12 ,,"])
def test_nothing_to_read(text: str) -> None:
    assert read([text], now=NOW).items == ()


def test_qr_code() -> None:
    exact = Receipt(15050, T0 - PRINTED.second, True, fiscal="4000000001/1234567")
    assert parse_qr(QR) == exact
    # Tills write the sum and the time in their own ways.
    for sm in ("150.5", "150.500", "150,50"):
        assert parse_qr(QR.replace("150.50", sm)) == exact
    morning = parse_qr(QR.replace(f"{PRINTED:%H:%M:%S}", "9:05"))
    assert morning is not None and morning.printed_at is not None
    assert f"{datetime.fromtimestamp(morning.printed_at, LOCAL_TZ):%H:%M}" == "09:05"
    for wrong in (
        "hello",
        QR.replace("https", "http"),
        QR.replace("cabinet.tax.gov.ua", "cabinet.tax.gov.ua.example.com"),
        QR.replace("150.50", "x"),
        QR.replace(f"{PRINTED:%Y%m%d}", "20269999"),
    ):
        assert parse_qr(wrong) is None


def test_goods_at_the_top_are_not_the_shop() -> None:
    found = read(["код УКТЗЕД 0000000000\n" + TEXT.split("Перша, 1")[1]], now=NOW)
    assert found.shop is None and found.adds_up


# --- the tax service's file ------------------------------------------------------


# Tills print a Latin "i" in Ukrainian words.
CLASSIC = f"""<?xml version="1.0" encoding="windows-1251"?>
<RQ V="1"><DAT DI="1" FN="4000000001"><C T="0"><L N="1">Касир: Вигадана Особа</L>
<P C="1" N="2" NM="Лiхтар  кишеньковий LED mini" PRC="2500" Q="2000" SM="5000" TX="1"></P>
<L N="3">1/шт.</L><P C="2" N="4" NM="Батарейки сольовi" SM="10550" TX="1"></P>
<D N="5" TR="0" SM="500"></D><M N="6" NM="КАРТКОЮ" SM="15050" T="1"></M>
<E N="7" SM="15050" TS="{PRINTED:%Y%m%d%H%M%S}"></E></C></DAT></RQ>"""

SOFTWARE = f"""<?xml version="1.0" encoding="windows-1251"?>
<CHECK><CHECKHEAD><DOCTYPE>0</DOCTYPE><DOCSUBTYPE>0</DOCSUBTYPE><ORGNM>ФОП Вигадана</ORGNM>
<POINTNM>Крамниця</POINTNM><ORDERDATE>{PRINTED:%d%m%Y}</ORDERDATE>
<ORDERTIME>{PRINTED:%H%M%S}</ORDERTIME></CHECKHEAD><CHECKTOTAL><SUM>150.50</SUM></CHECKTOTAL>
<CHECKBODY><ROW ROWNUM="1"><NAME>Сир</NAME><AMOUNT>1.250</AMOUNT><PRICE>64.00</PRICE>
<COST>80.00</COST></ROW><ROW ROWNUM="2"><NAME>Хліб</NAME><AMOUNT>1</AMOUNT><PRICE>75.50</PRICE>
<COST>75.50</COST><DISCOUNTSUM>5.00</DISCOUNTSUM></ROW></CHECKBODY></CHECK>"""

BOUGHT = (
    Item("Ліхтар кишеньковий LED mini", 5000, "2 × 25,00"),
    Item("Батарейки сольові", 10550),
    Item("Знижка", -500),
)


def test_xml_of_both_kinds_of_tills() -> None:
    at = T0 - PRINTED.second
    assert receipt_xml.parse(CLASSIC.encode("cp1251")) == Receipt(15050, at, True, None, BOUGHT)
    found = receipt_xml.parse(SOFTWARE.encode("cp1251"))
    assert found is not None and found.adds_up and found.shop == "Крамниця"
    assert found.printed_at == at
    assert found.items == (
        Item("Сир", 8000, "1,25 × 64,00"),
        Item("Хліб", 7550),
        Item("Знижка", -500),
    )


@pytest.mark.parametrize(
    "text",
    [
        "",
        "not xml",
        "<RQ/>",
        "<CHECK/>",
        CLASSIC.replace('<C T="0">', '<C T="1">'),
        CLASSIC.replace('SM="15050" TS', 'SM="x" TS'),
        CLASSIC.replace("windows-1251", "no-such-encoding"),
        CLASSIC.replace("<RQ", "<!DOCTYPE RQ><RQ"),
        SOFTWARE.replace("150.50", "NaN"),
        SOFTWARE.replace("<DOCSUBTYPE>0", "<DOCSUBTYPE>1"),
    ],
)
def test_other_files_are_not_receipts(text: str) -> None:
    assert receipt_xml.parse(text.encode("cp1251")) is None


# --- the payment ---------------------------------------------------------------


@pytest.fixture
def reader(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Photos "say" these texts; Tesseract is not needed."""
    said = [TEXT]
    monkeypatch.setattr(ocr, "available", lambda: True)
    monkeypatch.setattr(ocr, "open_photo", lambda photo: photo)
    monkeypatch.setattr(ocr, "look", lambda image: (image, []))
    monkeypatch.setattr(ocr, "qr_codes", lambda _: [])
    monkeypatch.setattr(ocr, "texts", lambda _: iter(said))
    return said


def read_all(conn: sqlite3.Connection) -> None:
    # The tests live in another year than the clock; years are guessed from the latter.
    conn.execute("UPDATE receipt SET created_at = ?", (NOW,))

    async def go() -> None:
        while await receipts.read_next(conn) is not None:
            pass

    asyncio.run(go())


def stored(conn: sqlite3.Connection, receipt_id: int) -> receipts.StoredReceipt:
    found = receipts.load(conn, receipt_id)
    assert found is not None
    return found


def test_finds_the_payment_by_sum_and_time(
    conn: sqlite3.Connection, w: dict[str, int], reader: list[str]
) -> None:
    near = op(conn, w["card"], "near", T0 + 60, -15050)
    op(conn, w["card"], "later", T0 + 7200, -15050)
    op(conn, w["card"], "other", T0 + 30, -15000)
    op(conn, w["eur"], "euro", T0 + 30, -15050)
    receipt = receipts.add_photo(conn, b"photo")
    read_all(conn)
    found = stored(conn, receipt)
    assert found.status == "read" and found.missing == 0
    assert receipts.matches(conn, found) == [near]
    assert conn.execute("SELECT photo FROM receipt").fetchone()[0] is None

    assert receipts.save(conn, receipt, found.items, txn_id=near) == near
    assert receipts.unsaved(conn) == []
    # It is taken now.
    again = receipts.add_photo(conn, b"the same one")
    read_all(conn)
    assert receipts.current_id(conn, again) == receipt
    assert receipts.unsaved(conn) == []


def test_without_a_time_payments_of_the_day_are_offered(
    conn: sqlite3.Connection, w: dict[str, int], reader: list[str]
) -> None:
    reader[0] = TEXT.replace(STAMP, PRINTED.strftime("%d.%m.%Y"))
    ids = {op(conn, w["card"], f"p{n}", T0 + n * 3600, -15050) for n in (0, 2)}
    op(conn, w["card"], "old", T0 - 3 * 86400, -15050)
    receipt = receipts.add_photo(conn, b"photo")
    read_all(conn)
    assert set(receipts.matches(conn, stored(conn, receipt))) == ids


def test_items_must_add_up_unless_the_owner_insists(
    conn: sqlite3.Connection, w: dict[str, int]
) -> None:
    paid = op(conn, w["card"], "p", T0, -15050)
    receipt = receipts.add_photo(conn, b"photo", txn_id=paid)
    with pytest.raises(receipts.MismatchError) as exc:
        receipts.save(conn, receipt, [Item("Ліхтар", 5000)])
    assert exc.value.missing == 10050
    receipts.save(conn, receipt, [Item("Ліхтар", 5000)], anyway=True)
    assert logic.bought(conn, paid) == ("Ліхтар",)


def test_income_has_no_receipt(conn: sqlite3.Connection, w: dict[str, int]) -> None:
    with pytest.raises(LedgerError):
        receipts.add_photo(conn, b"photo", txn_id=op(conn, w["card"], "in", T0, 15050))


def test_paid_in_cash(conn: sqlite3.Connection, w: dict[str, int], reader: list[str]) -> None:
    wallet.open_wallet(conn, 100000, now=T0 - 86400)
    receipt = receipts.add_photo(conn, b"photo")
    read_all(conn)
    paid = receipts.save(conn, receipt, stored(conn, receipt).items)
    view = logic.load_txn(conn, paid)
    assert view is not None
    assert (view.amount, view.description) == (-15050, "ВИГАДАНИЙ МАГАЗИН")
    assert view.time == T0 - PRINTED.second
    found = wallet.wallet(conn)
    assert found is not None and found.balance == 100000 - 15050


def test_cash_from_before_the_wallet_leaves_nothing(
    conn: sqlite3.Connection, w: dict[str, int], reader: list[str]
) -> None:
    wallet.open_wallet(conn, 100000, now=T0 + 600)
    receipt = receipts.add_photo(conn, b"photo")
    read_all(conn)
    with pytest.raises(wallet.BeforeWalletError):
        receipts.save(conn, receipt, stored(conn, receipt).items)
    assert stored(conn, receipt).status == "read"


def test_a_scanned_code_and_then_a_photo(
    conn: sqlite3.Connection, w: dict[str, int], reader: list[str]
) -> None:
    paid = op(conn, w["card"], "p", T0, -15050)
    receipt = receipts.add_qr(conn, QR)
    assert receipts.add_qr(conn, QR) == receipt
    assert receipts.matches(conn, stored(conn, receipt)) == [paid]
    reader[0] = TEXT.replace("150,50", "159,59").replace(STAMP, "")
    assert receipts.add_photo(conn, b"photo", receipt_id=receipt) == receipt
    read_all(conn)
    found = stored(conn, receipt)
    # The code is exact, whatever the photo says.
    assert (found.total, found.exact_time, found.missing) == (15050, True, 0)
    assert found.printed_at == T0 - PRINTED.second


def test_a_code_of_another_payment_is_refused(conn: sqlite3.Connection, w: dict[str, int]) -> None:
    with pytest.raises(LedgerError):
        receipts.add_qr(conn, QR, txn_id=op(conn, w["card"], "p", T0, -100))


def test_a_photo_that_cannot_be_read(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    receipt = receipts.add_photo(conn, b"not a photo at all")
    read_all(conn)
    assert stored(conn, receipt).status == "failed"
    monkeypatch.setattr(ocr, "open_photo", lambda _: 1 / 0)  # an unforeseen one too
    receipts.add_photo(conn, b"x", receipt_id=receipt)
    read_all(conn)
    assert stored(conn, receipt).status == "failed"


def test_deleted_while_being_read(
    conn: sqlite3.Connection, reader: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    receipt = receipts.add_photo(conn, b"photo")
    real = asyncio.to_thread

    async def meanwhile(*args: Any, **kwargs: Any) -> Any:
        receipts.delete(conn, receipt)
        return await real(*args, **kwargs)

    monkeypatch.setattr(asyncio, "to_thread", meanwhile)
    read_all(conn)
    assert conn.execute("SELECT count(*) FROM receipt_item").fetchone()[0] == 0


def test_items_are_searched_shown_and_told_to_the_model(
    conn: sqlite3.Connection, w: dict[str, int]
) -> None:
    paid = op(conn, w["card"], "p", T0, -15050, description="Магазин")
    before = question(conn, paid).digest("m")
    receipt = receipts.add_photo(conn, b"photo", txn_id=paid)
    receipts.save(conn, receipt, [Item("Ліхтар <синій>", 15050)])
    assert "Магазин" in logic.find_report(conn, "ліхтар")
    view = logic.load_txn(conn, paid)
    assert view is not None
    assert "🧾 Ліхтар &lt;синій&gt;" in logic.render(view)
    assert question(conn, paid).digest("m") != before


# --- the API -------------------------------------------------------------------


def test_photo_from_the_app(conn: sqlite3.Connection, w: dict[str, int], reader: list[str]) -> None:
    paid = op(conn, w["card"], "p", T0, -15050)
    changed: list[int] = []

    async def scenario(client: TestClient) -> None:
        big = b"x" * 200_000  # more than the webhook's bodies may be
        sent = await client.post("/api/receipts/photo", data=big, headers=AUTH)
        assert sent.status == 200, await sent.text()
        receipt = (await sent.json())["receipt"]
        assert (await get(client, f"/api/receipts/{receipt}"))["receipt"]["status"] == "queued"
        conn.execute("UPDATE receipt SET created_at = ?", (NOW,))
        while await receipts.read_next(conn) is not None:
            pass
        data = await get(client, f"/api/receipts/{receipt}")
        assert [p["id"] for p in data["payments"]] == [paid] and data["cash"] is False
        assert len((await get(client, "/api/receipts"))["items"]) == 1

        items = [{"name": "Ліхтар", "amount": "160,50"}, {"name": "Знижка", "amount": "-20"}]
        path = f"/api/receipts/{receipt}"
        refused = await post(client, path, {"items": items, "txn": paid}, 400)
        assert refused["missing"] == 1000
        items[1]["amount"] = "−10"
        await post(client, path, {"items": items, "txn": paid})
        found = await get(client, f"/api/txns/{paid}")
        assert found["receipt"]["status"] == "saved"
        assert [i["amount"] for i in found["receipt"]["items"]] == [16050, -1000]
        assert found["txn"]["bought"] == ["Ліхтар", "Знижка"]
        assert (await get(client, "/api/txns?q=ліхтар"))["total"] == 1
        await post(client, path, {"delete": True})
        assert (await get(client, f"/api/txns/{paid}"))["receipt"] is None

    run(conn, scenario, changed=changed)
    assert changed == [paid, paid]  # saved, then deleted


def test_app_refuses_what_makes_no_sense(
    conn: sqlite3.Connection, w: dict[str, int], reader: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    income = op(conn, w["card"], "in", T0, 100)
    other = op(conn, w["card"], "p", T0, -100)

    async def scenario(client: TestClient) -> None:
        async def photo(query: str = "", data: bytes = b"x", **kw: Any) -> int:
            path = "/api/receipts/photo" + query
            return (await client.post(path, data=data, headers=AUTH, **kw)).status

        assert (await client.post("/api/receipts/photo", data=b"x")).status == 401
        assert await photo(data=b"") == 400
        assert await photo(f"?txn={income}") == 400
        assert await photo("?txn=x") == 400
        assert await photo("?receipt=99") == 400
        monkeypatch.setattr(receipts, "MAX_PHOTO", 10)
        assert await photo(data=b"x" * 11) == 413
        monkeypatch.setattr(ocr, "available", lambda: False)
        assert await photo() == 503
        await post(client, "/api/receipts/qr", {"text": "hello"}, 400)
        await post(client, "/api/receipts/qr", {"text": QR, "txn": other}, 400)
        receipt = (await post(client, "/api/receipts/qr", {"text": QR}))["receipt"]
        path = f"/api/receipts/{receipt}"
        for body in (
            {},
            {"items": []},
            {"items": [{"name": "", "amount": "1"}]},
            {"items": [{"name": "a", "amount": "?"}]},
            {"items": [{"name": "a", "amount": "150,50"}]},  # cash, but there is no wallet
            {"items": [{"name": "a", "amount": "1"}], "txn": 999},
        ):
            await post(client, path, body, 400)
        await get(client, "/api/receipts/99", 404)

    run(conn, scenario)


# --- the bot ---------------------------------------------------------------------


class PhotoBot(FakeBot):
    async def download(self, *_: Any, destination: Any = None, **__: Any) -> Any:
        destination.write(b"photo")
        return destination


def photo_update(reply_to: int | None = None) -> Update:
    message = update(1, text="x", reply_to=reply_to).model_dump(mode="json", exclude_none=True)
    del message["message"]["text"]
    size = {"file_id": "f", "file_unique_id": "u", "width": 900, "height": 1200}
    message["message"]["photo"] = [size]
    return Update.model_validate(message)


def test_photo_sent_to_the_bot(
    conn: sqlite3.Connection, w: dict[str, int], reader: list[str]
) -> None:
    paid = op(conn, w["card"], "p", T0, -15050, description="Магазин")
    bot = PhotoBot()
    queued: list[int] = []
    ctx = BotContext(
        conn, OWNER, app_url="https://k.example/app/", on_receipt=lambda: queued.append(1)
    )

    async def go() -> None:
        await build_dispatcher(ctx).feed_update(bot, photo_update())
        conn.execute("UPDATE receipt SET created_at = ?", (NOW,))
        receipt = await receipts.read_next(conn)
        assert receipt is not None
        await receipt_read(bot, ctx, receipt)

    asyncio.run(go())
    assert queued == [1]
    said = bot.calls[-1][1]
    assert "Батарейки сольові — 100,50 ₴" in said and "Цей платіж?" in said
    receipt = receipts.unsaved(conn)[0]
    answered = run_updates(conn, OWNER, update(2, data=f"r:{receipt.id}:{paid}"))
    assert any("Додано до платежу" in text for _, text in answered.calls)
    assert logic.bought(conn, paid) == ("Ліхтар кишеньковий синій 1ШТ", "Батарейки сольові")
    # The same button once more changes nothing.
    run_updates(conn, OWNER, update(3, data=f"r:{receipt.id}:{paid}"))
    assert stored(conn, receipt.id).status == "saved"


def test_photo_in_reply_to_a_payment_and_from_a_stranger(
    conn: sqlite3.Connection, w: dict[str, int], reader: list[str]
) -> None:
    paid = op(conn, w["card"], "p", T0, -15050)
    logic.remember_message(conn, OWNER, 77, paid)
    asyncio.run(build_dispatcher(BotContext(conn, 5)).feed_update(PhotoBot(), photo_update()))
    assert receipts.unsaved(conn) == []
    dispatcher = build_dispatcher(BotContext(conn, OWNER))
    asyncio.run(dispatcher.feed_update(PhotoBot(), photo_update(reply_to=77)))
    assert [r.txn_id for r in receipts.unsaved(conn)] == [paid]


class FileBot(FakeBot):
    file: str | bytes = CLASSIC

    async def download(self, *_: Any, destination: Any = None, **__: Any) -> Any:
        data = self.file
        destination.write(data if isinstance(data, bytes) else data.encode("cp1251"))
        return destination


def file_update(reply_to: int | None = None) -> Update:
    message = update(1, text="x", reply_to=reply_to).model_dump(mode="json", exclude_none=True)
    del message["message"]["text"]
    message["message"]["document"] = {
        "file_id": "f",
        "file_unique_id": "u",
        "file_name": "check.XML",
        "mime_type": "application/octet-stream",
    }
    return Update.model_validate(message)


def send_file(
    conn: sqlite3.Connection, text: str | bytes = CLASSIC, reply_to: int | None = None
) -> str:
    bot = FileBot()
    bot.file = text
    dispatcher = build_dispatcher(BotContext(conn, OWNER))
    asyncio.run(dispatcher.feed_update(bot, file_update(reply_to)))
    return str(bot.calls[-1][1])


def test_xml_sent_to_the_bot(conn: sqlite3.Connection, w: dict[str, int]) -> None:
    paid = op(conn, w["card"], "p", T0, -15050, description="Магазин")
    said = send_file(conn)
    assert "Ліхтар кишеньковий LED mini — 50,00 ₴" in said and "Цей платіж?" in said
    (receipt,) = receipts.unsaved(conn)
    assert receipt.items == BOUGHT and receipt.txn_id is None
    run_updates(conn, OWNER, update(2, data=f"r:{receipt.id}:{paid}"))
    assert stored(conn, receipt.id).status == "saved"
    assert "Додано до платежу" in send_file(conn)  # once more: nothing to confirm again
    assert receipts.unsaved(conn) == []
    assert "не схоже" in send_file(conn, "<RQ/>")


def der(tag: int, *parts: bytes) -> bytes:
    value = b"".join(parts)
    size = len(value).to_bytes(3)
    return bytes([tag]) + (bytes([len(value)]) if len(value) < 128 else b"\x83" + size) + value


def signature(data: bytes | None) -> bytes:
    """A file with an invented signature; without the data, only the signature."""
    of_data = bytes.fromhex("2a864886f70d010701")
    what = der(0x30, der(6, of_data), *([] if data is None else [der(0xA0, der(4, data))]))
    rest = der(0xA0, der(0x30, b"")), der(0x31, der(0x30, b""))
    body = der(0x30, der(2, b"\1"), der(0x31, b""), what, *rest)
    return der(0x30, der(6, bytes.fromhex("2a864886f70d010702")), der(0xA0, body))


def test_a_signed_file_has_the_receipt_inside() -> None:
    plain = SOFTWARE.encode("cp1251")
    found = receipt_xml.parse(plain)
    assert found is not None
    once = signature(plain)
    assert receipt_xml.parse(once) == receipt_xml.parse(signature(once)) == found
    assert receipt_xml.parse(signature(None)) is None
    assert receipt_xml.parse(signature(CLASSIC.replace("<RQ", "<!DOCTYPE RQ><RQ").encode())) is None
    # Damaged anywhere, it is refused or read, but nothing is raised.
    for at in range(len(once)):
        assert receipt_xml.parse(once[:at]) is None
        receipt_xml.parse(once[:at] + bytes([once[at] ^ 0xFF]) + once[at + 1 :])


def test_a_signed_file_sent_to_the_bot(conn: sqlite3.Connection, w: dict[str, int]) -> None:
    op(conn, w["card"], "p", T0, -15050, description="Магазин")
    assert "Цей платіж?" in send_file(conn, signature(CLASSIC.encode("cp1251")))
    send_file(conn)  # the same receipt, without the signature
    (receipt,) = receipts.unsaved(conn)
    assert receipt.items == BOUGHT
    assert "чека в ньому немає" in send_file(conn, signature(None))
    assert "не схоже" in send_file(conn, signature(b"<RQ/>"))
    assert len(receipts.unsaved(conn)) == 1


def test_xml_replaces_what_was_read_from_the_photo(
    conn: sqlite3.Connection, w: dict[str, int], reader: list[str]
) -> None:
    paid = op(conn, w["card"], "p", T0, -15050)
    receipt_id = receipts.add_photo(conn, b"photo")
    read_all(conn)
    receipts.save(conn, receipt_id, stored(conn, receipt_id).items, txn_id=paid)
    send_file(conn)
    after = stored(conn, receipt_id)
    assert (after.status, after.txn_id, after.items) == ("saved", paid, BOUGHT)
    assert after.shop == "Магазин Колосок"  # as the bank calls it
    assert conn.execute("SELECT count(*) FROM receipt").fetchone()[0] == 1


def test_xml_in_reply_to_a_payment(conn: sqlite3.Connection, w: dict[str, int]) -> None:
    paid = op(conn, w["card"], "p", T0 - 5 * 86400, -15050)
    other = op(conn, w["card"], "o", T0, -100)
    income = op(conn, w["card"], "i", T0, 15050)
    for message_id, txn_id in ((77, paid), (78, other), (79, income)):
        logic.remember_message(conn, OWNER, message_id, txn_id)
    assert "іншу суму" in send_file(conn, reply_to=78)
    assert "не витрата" in send_file(conn, reply_to=79)
    assert receipts.unsaved(conn) == []
    send_file(conn, reply_to=77)
    assert [r.txn_id for r in receipts.unsaved(conn)] == [paid]


# --- names -------------------------------------------------------------------------


def test_a_receipt_is_called_as_its_payment(
    conn: sqlite3.Connection, w: dict[str, int], reader: list[str]
) -> None:
    receipt_id = receipts.add_photo(conn, b"photo")
    read_all(conn)
    assert receipts.name(conn, stored(conn, receipt_id)) == "ВИГАДАНИЙ МАГАЗИН"
    paid = op(conn, w["card"], "p", T0, -15050, description="VYHADANYI 12")
    receipt = stored(conn, receipt_id)
    assert receipts.name(conn, receipt) == "VYHADANYI 12"
    assert "VYHADANYI 12" in logic.render_receipt(conn, receipt)
    receipts.rename(conn, receipt_id, " Мій  магазин ")  # before the payment is confirmed
    assert receipts.name(conn, stored(conn, receipt_id)) == "Мій магазин"
    receipts.save(conn, receipt_id, receipt.items, txn_id=paid)
    view = logic.load_txn(conn, paid)
    assert view is not None and (view.description, view.original) == ("Мій магазин", "VYHADANYI 12")
    assert stored(conn, receipt_id).shop == "Мій магазин"
    receipts.rename(conn, receipt_id, "")  # now the payment is renamed
    assert stored(conn, receipt_id).shop == "VYHADANYI 12"


def test_a_name_given_to_a_cash_purchase(
    conn: sqlite3.Connection, w: dict[str, int], reader: list[str]
) -> None:
    wallet.open_wallet(conn, 100_000, now=T0 - 86400)
    receipt_id = receipts.add_photo(conn, b"photo")
    read_all(conn)
    receipts.rename(conn, receipt_id, "Ринок")
    paid = receipts.save(conn, receipt_id, stored(conn, receipt_id).items)
    view = logic.load_txn(conn, paid)
    assert view is not None and view.description == "Ринок"


# --- the real thing ----------------------------------------------------------------


@pytest.mark.parametrize("engine", ["paddle", "tesseract"])
def test_a_drawn_receipt_is_read(engine: str, monkeypatch: pytest.MonkeyPatch) -> None:
    here = {"paddle": paddle.available(), "tesseract": shutil.which("tesseract") is not None}
    if not here[engine]:
        pytest.skip(f"{engine} is not installed")
    monkeypatch.setattr(paddle, "available", lambda: engine == "paddle")
    monkeypatch.setattr(ocr, "_look", lambda: engine == "tesseract")
    paper = Image.new("RGB", (900, 1100), "white")
    font = ImageFont.load_default(34)
    ImageDraw.Draw(paper).multiline_text((60, 60), TEXT, fill="black", font=font, spacing=18)
    photo = io.BytesIO()
    paper.save(photo, "JPEG")
    ((found, _),) = reading.read_photo(photo.getvalue(), now=NOW, total=15050)
    assert json.dumps([i.amount for i in found.items]) == "[5000, 10050]"


# --- PDF -----------------------------------------------------------------------------

PDF_TEXT = f"""
             ТОВ "ПРИКЛАД-МАРКЕТ"
                 м. Вигадане
               ЄДРПОУ: 00000000
Касир: каса 1
----------------------------------------
4800000000017
Ліхтар кишеньковий синій
1.000 X 50.00               50.00 А
4800000000024
Батарейки сольові
2.000 X 50.25              100.50 А
----------------------------------------
С У М А                   150.50 грн
ПДВ А=20.00%                   25.08
БЕЗГОТІВКОВА              150.50 грн
         {PRINTED.strftime("%d-%m-%Y %H:%M:%S")}
"""
GOODS = [
    ("Ліхтар кишеньковий синій", 5000, "1.000 × 50.00"),
    ("Батарейки сольові", 10050, "2.000 × 50.25"),
]
needs_poppler = pytest.mark.skipif(not pdf.available(), reason="poppler-utils is not installed")


def text_pdf(text: str) -> bytes:
    """A page with this text: a one-byte font and what its codes mean."""
    codes = "".join(
        f"<{code:02x}> <{ord(char):04x}>\n"
        for code in range(32, 256)
        if (char := bytes([code]).decode("cp1251", "ignore"))
    )
    ranges = [codes.splitlines()[i : i + 100] for i in range(0, 300, 100)]
    cmap = "/CIDInit /ProcSet findresource begin 12 dict begin begincmap\n"
    cmap += "/CMapName /X def 1 begincodespacerange <00> <ff> endcodespacerange\n"
    for part in filter(None, ranges):
        cmap += f"{len(part)} beginbfchar\n" + "\n".join(part) + "\nendbfchar\n"
    cmap += "endcmap end end"
    shown = " ".join(f"<{line.encode('cp1251').hex()}> Tj T*" for line in text.splitlines())
    page = f"BT /F 10 Tf 12 TL 20 480 Td {shown} ET"
    objects = [
        "<< /Type /Catalog /Pages 2 0 R >>",
        "<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        "<< /Type /Page /Parent 2 0 R /MediaBox [0 0 700 500] /Contents 4 0 R"
        " /Resources << /Font << /F 5 0 R >> >> >>",
        f"<< /Length {len(page)} >>\nstream\n{page}\nendstream",
        # Without widths poppler takes a doubled letter for one printed twice in place.
        "<< /Type /Font /Subtype /Type1 /BaseFont /Courier /ToUnicode 6 0 R"
        f" /FirstChar 32 /LastChar 255 /Widths [{'600 ' * 224}] >>",
        f"<< /Length {len(cmap)} >>\nstream\n{cmap}\nendstream",
    ]
    out = "%PDF-1.4\n"
    offsets = []
    for number, body in enumerate(objects, 1):
        offsets.append(len(out))
        out += f"{number} 0 obj\n{body}\nendobj\n"
    table = "".join(f"{offset:010} 00000 n \n" for offset in offsets)
    size = len(objects) + 1
    return (
        f"{out}xref\n0 {size}\n0000000000 65535 f \n{table}"
        f"trailer << /Size {size} /Root 1 0 R >>\nstartxref\n{len(out)}\n%%EOF"
    ).encode("ascii")


def scan_pdf(*pages: Image.Image) -> bytes:
    file = io.BytesIO()
    pages[0].save(file, "PDF", save_all=True, append_images=pages[1:])
    return file.getvalue()


def test_a_date_with_dashes_and_a_spaced_total() -> None:
    found = read([PDF_TEXT], now=NOW)
    assert (found.total, found.shop) == (15050, "ПРИКЛАД-МАРКЕТ")
    assert (found.printed_at, found.exact_time) == (T0 // 60 * 60, True)
    assert [(i.name, i.amount, i.quantity) for i in found.items] == GOODS


@needs_poppler
def test_pdf_is_read_without_tesseract(
    conn: sqlite3.Connection, w: dict[str, int], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ocr, "available", lambda: False)
    paid = op(conn, w["card"], "p", T0, -15050)
    receipt = receipts.add_photo(conn, text_pdf(PDF_TEXT))
    read_all(conn)
    found = stored(conn, receipt)
    assert found.status == "read" and found.ready and found.exact_time
    assert [(i.name, i.amount, i.quantity) for i in found.items] == GOODS
    assert receipts.matches(conn, found) == [paid]
    assert conn.execute("SELECT photo FROM receipt").fetchone()[0] is None


@needs_poppler
def test_pdf_of_pictures_is_read_as_a_photo(monkeypatch: pytest.MonkeyPatch) -> None:
    code = zxingcpp.create_barcode(QR, zxingcpp.BarcodeFormat.QRCode)
    drawn = Image.fromarray(zxingcpp.write_barcode_to_image(code, scale=6))
    last = Image.new("L", (900, 900), "white")
    last.paste(drawn, (100, 100))
    file = scan_pdf(last)
    monkeypatch.setattr(ocr, "look", lambda image: (image, []))
    monkeypatch.setattr(ocr, "texts", lambda _: iter([TEXT]))
    ((found, read_code),) = reading.read_photo(file, now=NOW, total=None)
    assert read_code == QR and found.adds_up and len(found.items) == 2
    assert len(reading.read_photo(scan_pdf(last, last), now=NOW, total=None)) == 2
    monkeypatch.setattr(ocr, "texts", lambda _: iter(()))  # the code alone, then
    blank = Image.new("L", (900, 1200), "white")
    ((found, _),) = reading.read_photo(scan_pdf(blank, last), now=NOW, total=None)
    assert found.total == 15050 and found.items == ()


@needs_poppler
def test_a_broken_pdf(conn: sqlite3.Connection) -> None:
    receipt = receipts.add_photo(conn, b"%PDF-1.4 and nothing more")
    read_all(conn)
    found = stored(conn, receipt)
    assert found.status == "failed" and found.error == receipts.UNREADABLE_PDF


def test_pdf_sent_to_the_bot_and_from_the_app(
    conn: sqlite3.Connection, w: dict[str, int], monkeypatch: pytest.MonkeyPatch
) -> None:
    paid = op(conn, w["card"], "p", T0, -15050)
    logic.remember_message(conn, OWNER, 77, paid)
    monkeypatch.setattr(ocr, "available", lambda: False)
    message = file_update(reply_to=77).model_dump(mode="json", exclude_none=True)
    message["message"]["document"]["file_name"] = "check.PDF"

    def send() -> str:
        bot = PhotoBot()
        dispatcher = build_dispatcher(BotContext(conn, OWNER))
        asyncio.run(dispatcher.feed_update(bot, Update.model_validate(message)))
        return str(bot.calls[-1][1])

    async def scenario(client: TestClient) -> None:
        async def photo() -> int:
            sent = await client.post("/api/receipts/photo", data=b"%PDF-1.7", headers=AUTH)
            return sent.status

        assert await photo() == 200
        monkeypatch.setattr(pdf, "available", lambda: False)
        assert await photo() == 503

    monkeypatch.setattr(pdf, "available", lambda: False)
    assert "poppler-utils" in send() and receipts.unsaved(conn) == []
    monkeypatch.setattr(pdf, "available", lambda: True)
    assert "Читаю чек" in send()
    assert [r.txn_id for r in receipts.unsaved(conn)] == [paid]
    run(conn, scenario)


# --- PaddleOCR -------------------------------------------------------------------------


def box(left: int, y: int, text: str, *, tilt: float = 0.0) -> paddle.Box:
    right = left + 12 * len(text)
    return paddle.Box(left, right, y, y + tilt * (right - left), 30, text)


def test_prices_go_to_their_lines_on_tilted_paper() -> None:
    boxes = [
        box(900, 122, "50.00 A", tilt=0.03),  # a line of 40 goes down by 24 on the way there
        box(100, 98, "Ліхтар кишеньковий", tilt=0.03),
        box(100, 138, "з ручкою", tilt=0.03),
        box(900, 202, "-5.40 A", tilt=0.03),
        box(100, 178, "Знижка: вигадана", tilt=0.03),
        box(100, 300, "88.55"),
    ]
    assert paddle.lines(boxes).splitlines() == [
        "Ліхтар кишеньковий    50.00 А",
        "з ручкою",
        "Знижка: вигадана    -5.40 А",
        "88.55",
    ]


def test_look_alike_letters_and_stray_capitals() -> None:
    mixed = "CYMA \u041aapTk\u043e\u044e B\u0430kel \u043eПЛ\u0430Т\u0430 eSIM PLUS"
    assert paddle.lines([box(0, 0, mixed)]) == "СУМА Карткою Bakel оплата eSIM PLUS"


def test_a_name_that_begins_in_the_middle_goes_on_above() -> None:
    text = TEXT.replace("Батарейки", "Набір «Приклад»\nкоробка велика, Батарейки")
    names = [i.name for i in read([text], now=NOW).items]
    assert any("Приклад" in n and "Батарейки" in n for n in names)


def test_tesseract_when_paddle_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    def fail(*_: Any) -> bytes:
        raise ocr.OcrError("no memory")

    photo = io.BytesIO()
    Image.new("L", (100, 100), "white").save(photo, "PNG")
    monkeypatch.setattr(paddle, "available", lambda: True)
    monkeypatch.setattr(ocr, "_program", fail)
    monkeypatch.setattr(ocr, "_tesseract", lambda *_: TEXT)
    monkeypatch.setattr(ocr, "_look", lambda: True)
    ((found, _),) = reading.read_photo(photo.getvalue(), now=NOW, total=None)
    assert found.adds_up


# --- several receipts on a scan -----------------------------------------------------------


def paper(left: int, top: int, total: str, *, shift: int = 40) -> list[paddle.Box]:
    """A receipt some 500 wide: names on the left, prices on the right, a line across."""
    rows = ["Крамниця вигадана на вулиці Першій, 10", "Штрихкод 482000", "Лампа біла", "СУМА"]
    rows += ["Безготівкова", "ТЕРМІНАЛ", "Дякуємо"]
    boxes = [box(left, top + i * shift, text) for i, text in enumerate(rows)]
    return [*boxes, box(left + 380, top + 80, total), box(left + 380, top + 120, total)]


def side(boxes: list[paddle.Box]) -> list[paddle.Box]:
    """The same lines on a paper turned by a quarter."""
    return [
        paddle.Box(b.top + 900, b.bottom + 900, b.left, b.left, b.right - b.left, b.text)
        for b in boxes
    ]


def has_total(boxes: Any) -> bool:
    return "СУМА    " in paddle.lines(boxes)


def test_receipts_on_a_scan_are_told_apart() -> None:
    first, second = paper(50, 60, "10,00 А"), paper(620, 20, "20,00 А")
    below = paper(80, 700, "30,00 А")
    far = [box(640, 440, "Дякуємо за покупку")]  # under a gap, but there is no total in it
    found = pile.parts([*below, *far, *second, *first], has_total)
    assert [set(p.boxes) for p in found] == [{*second, *far}, set(first), set(below)]
    # Under its QR code a receipt goes on, further from itself than from the one beside it.
    foot = [box(700, 560, "ФН ПРРО 4000000001")]
    long = [*first, *(box(50, 340 + n * 40, "Повертайтеся") for n in range(8))]
    found = pile.parts([*long, *second, *foot], has_total)
    assert [set(p.boxes) for p in found] == [{*second, *foot}, set(long)]
    turned = pile.parts([*first, *side(paper(50, 60, "40,00 А"))], has_total)
    assert sorted(p.sideways for p in turned) == [False, True]
    assert pile.parts([], has_total) == []
    assert len(pile.parts(first, has_total)) == 1


@pytest.fixture
def scan(monkeypatch: pytest.MonkeyPatch) -> list[list[paddle.Box]]:
    """A scan of the receipts in the list, each seen whole once it is cut out."""
    papers = [paper(50, 60, "10,00 А"), paper(620, 60, "20,00 А")]
    monkeypatch.setattr(ocr, "available", lambda: True)
    monkeypatch.setattr(ocr, "open_photo", lambda _: "scan")
    monkeypatch.setattr(ocr, "cut_out", lambda _, part: list(part.boxes))
    monkeypatch.setattr(ocr, "qr_codes", lambda _: [])
    monkeypatch.setattr(ocr, "texts", lambda _: iter(()))
    monkeypatch.setattr(ocr, "look", lambda i: (i, list(chain(*papers)) if i == "scan" else i))
    return papers


def test_each_receipt_of_a_scan_is_on_its_own(
    conn: sqlite3.Connection, w: dict[str, int], scan: list[list[paddle.Box]]
) -> None:
    bot = PhotoBot()
    ctx = BotContext(conn, OWNER, app_url="https://k.example/app/")

    async def go() -> None:
        await build_dispatcher(ctx).feed_update(bot, photo_update())
        ids = await receipts.read_next(conn)
        assert ids is not None and len(ids) == 2
        await receipt_read(bot, ctx, ids)

    asyncio.run(go())
    assert ["10,00 ₴" in said for _, said in bot.calls[-2:]] == [True, False]
    assert "20,00 ₴" in bot.calls[-1][1]
    found = receipts.unsaved(conn)
    assert sorted(r.total or 0 for r in found) == [1000, 2000]
    assert all(r.ready and r.message_id is not None for r in found)


def test_a_scan_added_to_a_payment(
    conn: sqlite3.Connection, w: dict[str, int], scan: list[list[paddle.Box]]
) -> None:
    paid = op(conn, w["card"], "p", T0, -2000)
    mine = receipts.add_photo(conn, b"scan", txn_id=paid)
    read_all(conn)
    assert [i.amount for i in stored(conn, mine).items] == [2000]
    (other,) = (r for r in receipts.unsaved(conn) if r.id != mine)
    assert other.total == 1000 and other.txn_id is None
    none = receipts.add_photo(conn, b"scan", txn_id=op(conn, w["card"], "q", T0, -7777))
    read_all(conn)
    found = stored(conn, none)
    assert found.status == "failed" and found.error == receipts.NOT_AMONG
    assert len(receipts.unsaved(conn)) == 5


def test_the_same_receipt_once_more(
    conn: sqlite3.Connection, w: dict[str, int], reader: list[str]
) -> None:
    paid = op(conn, w["card"], "p", T0, -15050)
    bot = PhotoBot()
    ctx = BotContext(conn, OWNER)

    def send() -> str:
        async def go() -> None:
            await build_dispatcher(ctx).feed_update(bot, photo_update())
            conn.execute("UPDATE receipt SET created_at = ?", (NOW,))
            read_now = await receipts.read_next(conn)
            assert read_now is not None
            await receipt_read(bot, ctx, read_now)

        asyncio.run(go())
        return str(bot.calls[-1][1])

    assert "Цей платіж?" in send()
    assert "Цей платіж?" in send()  # not saved yet: the later reading stays
    (receipt,) = receipts.unsaved(conn)
    receipts.save(conn, receipt.id, receipt.items, txn_id=paid)
    assert "уже є" in send()
    assert receipts.unsaved(conn) == []
    app = receipts.add_photo(conn, b"photo")  # the app has its page open
    read_all(conn)
    assert receipts.load(conn, app) is None and receipts.current_id(conn, app) == receipt.id
    # In reply to the payment it takes the place of the saved one.
    assert receipts.add_photo(conn, b"photo", txn_id=paid) == receipt.id
    read_all(conn)
    assert stored(conn, receipt.id).status == "read"


def test_the_same_scan_once_more(
    conn: sqlite3.Connection, w: dict[str, int], scan: list[list[paddle.Box]]
) -> None:
    scan[0].append(box(50, 400, STAMP))
    scan[1].append(box(620, 400, STAMP))
    for _ in range(2):
        receipts.add_photo(conn, b"scan")
        read_all(conn)
    assert sorted(r.total or 0 for r in receipts.unsaved(conn)) == [1000, 2000]


def test_the_slip_of_a_receipt_is_left_out() -> None:
    bought = (Receipt(1000, T0, True, "Крамниця", (Item("Лампа", 1000),)), None)
    slip = (Receipt(1000, T0 + 60, True, "Банк"), None)
    other = (Receipt(4000, T0 + 60, True, "Банк"), None)
    assert reading._without_slips([slip, bought, other]) == [bought, other]


def test_a_huge_scan_is_opened_smaller(monkeypatch: pytest.MonkeyPatch) -> None:
    file = io.BytesIO()
    Image.new("L", (900, 1200), "white").save(file, "PNG")
    monkeypatch.setattr(ocr, "MAX_PIXELS", 1_000_000)
    monkeypatch.setattr(ocr, "SCAN_SIDE", 400)
    assert ocr.open_photo(file.getvalue()).size == (300, 400)
    monkeypatch.setattr(ocr, "HUGE_PIXELS", 1_000_000)
    with pytest.raises(ocr.TooLargeError):
        ocr.open_photo(file.getvalue())


@pytest.mark.parametrize("kind", ["JPEG", "PNG", "WEBP", "AVIF", "HEIF"])
def test_kinds_of_pictures(kind: str) -> None:
    file = io.BytesIO()
    Image.new("RGB", (300, 400), "white").save(file, kind)
    assert ocr.open_photo(file.getvalue()).size == (300, 400)


def test_avif_of_an_unknown_type_sent_to_the_bot(
    conn: sqlite3.Connection, w: dict[str, int], reader: list[str]
) -> None:
    message = file_update().model_dump(mode="json", exclude_none=True)
    message["message"]["document"]["file_name"] = "IMG_1.AVIF"
    dispatcher = build_dispatcher(BotContext(conn, OWNER))
    asyncio.run(dispatcher.feed_update(PhotoBot(), Update.model_validate(message)))
    assert [r.status for r in receipts.unsaved(conn)] == ["queued"]


# --- statements of payment services ----------------------------------------------------------


def operation(purpose: str, paid: str, code: str = "100001") -> str:
    return f"""
Дата та час здійснення операції (дата валютування): {PRINTED:%d.%m.%Y, %H:%M}
Ідентифікатор еквайра:                              Платник:
Ідентифікатор платіжного термінала: Базар.example
                                                    ПІБ: Вигаданий Отримувач
Код авторизації: {code}

Призначення платіжної операції:
{purpose}

Сума та валюта платіжної операції:                  {paid} грн
Сума комісійної винагороди еквайра:                 0,00 грн
Всього сплачено:                                    {paid} грн (словами)
"""


SLIP = (
    "                    КВИТАНЦІЯ\n"
    + operation("Переказ коштів за вигаданий товар за угодою №1234567", "1 100,00")
    + operation('За послугу "Комісія Базару", ідентифікатор угоди: №1234567', "30,00")
)


def test_operations_of_one_charge_are_one_receipt() -> None:
    (found,) = payment_slip.parse(SLIP, now=NOW)
    assert (found.total, found.shop, found.exact_time) == (113000, "Базар.example", True)
    assert found.printed_at == T0 // 60 * 60
    assert [(i.name, i.amount) for i in found.items] == [
        ("Переказ коштів за вигаданий товар", 110000),
        ("Комісія Базару", 3000),
    ]
    apart = payment_slip.parse(SLIP + operation("Доставка", "50,00", "200002"), now=NOW)
    assert [r.total for r in apart] == [113000, 5000]


def test_an_older_statement() -> None:
    first = f"""Дата та час здійснення операції (дата валютування): {PRINTED:%d.%m.%Y, %H:%M}
Ідентифікатор платіжного пристрою: Базар.example           Отримувач:
Код авторизації: 100001
Всього сплачено:                                           70,00 грн (словами)
Призначення платіжної операції: переказ коштів

"""
    fee = 'Переказ коштів за послугу "Комісія Базару", ідентифікатор угоди 1234567'
    (found,) = payment_slip.parse(first + operation(fee, "5,00"), now=NOW)
    assert (found.total, found.shop) == (7500, "Базар.example")
    assert [(i.name, i.amount) for i in found.items] == [
        ("Переказ коштів", 7000),
        ("Комісія Базару", 500),
    ]


def test_other_texts_are_not_statements() -> None:
    assert payment_slip.parse(TEXT, now=NOW) == []
    assert payment_slip.parse(SLIP.replace("Всього сплачено", "?", 1), now=NOW) == []


@needs_poppler
def test_a_statement_sent_as_pdf(conn: sqlite3.Connection, w: dict[str, int]) -> None:
    paid = op(conn, w["card"], "p", T0, -113000)
    receipt = receipts.add_photo(conn, text_pdf(SLIP))
    read_all(conn)
    found = stored(conn, receipt)
    assert found.ready and receipts.matches(conn, found) == [paid]


NOVAPAY = f"""Дата здійснення операції/Trans date.:        Квитанція / RECEIPT
{datetime.fromtimestamp(T0 + 14000, LOCAL_TZ):%d.%m.%Y, %H:%M:%S}
                              ПІБ/Назва          ТОВАРИСТВО "ВИГАДАНА КРАМНИЦЯ"
ТОВ "НоваПей"                 Номер ЕН/товарного      20400000000001
                                          Сума переказу: 1 292,00 грн./Transfer Amount/UAH
                                          Сума комісії: 8,00 грн./Fee amount/UAH
                                          Загальна сума: 1 300,00 грн./Total amount/UAH
                              Дата і час отримання    {PRINTED:%d.%m.%Y, %H:%M:%S}
                              платіжної інструкції:
                                          Загальна сплачена сума: 1 300,00 грн.
"""


def test_a_payment_at_the_post_office() -> None:
    (found,) = payment_slip.parse(NOVAPAY, now=NOW)
    assert (found.total, found.shop) == (130000, "ВИГАДАНА КРАМНИЦЯ")
    assert found.printed_at == T0 // 60 * 60  # when it was paid, not when printed
    assert [(i.name, i.amount) for i in found.items] == [
        ("Оплата за ЕН/замовлення 20400000000001", 129200),
        ("Комісія за переказ", 800),
    ]
    person = NOVAPAY.replace('ТОВАРИСТВО "ВИГАДАНА КРАМНИЦЯ"', "Вигаданий Отримувач")
    assert payment_slip.parse(person, now=NOW)[0].shop == "НоваПей"
    assert payment_slip.parse(NOVAPAY.replace("1 292", "1 291"), now=NOW) == []


# --- links to receipts -----------------------------------------------------------------------


def test_what_is_a_link() -> None:
    assert receipt_link.is_link(" https://pay.example/receipt?id=1~2&x=1.0\n")
    for text in ("https://a.example 50", "http://a.example/", "скільки?", "", None):
        assert not receipt_link.is_link(text)


@pytest.mark.parametrize(
    "url",
    [
        "http://pay.example/r.pdf",
        "https://192.168.1.10/r.pdf",
        "https://[::1]/r.pdf",
        "https://2130706433/",
        "https://0x7f.0x0.0x0.0x1/",
        "https://localhost/r.pdf",
        "https://pay.example:8480/",
        "https://me@pay.example/",
    ],
)
def test_links_not_to_follow(url: str) -> None:
    with pytest.raises(receipt_link.LinkError):
        asyncio.run(receipt_link.fetch(url, limit=100))


def test_names_of_the_local_network_are_not_followed() -> None:
    async def go() -> None:
        with pytest.raises(OSError, match="public"):
            await receipt_link.PublicOnly().resolve("localhost", 443)

    asyncio.run(go())
    addresses = ("127.0.0.1", "10.0.0.1", "169.254.1.1", "fe80::1%eth0", "::1", "?")
    assert not any(map(receipt_link._is_public, addresses))
    assert receipt_link._is_public("8.8.8.8")


def test_what_a_link_gives(monkeypatch: pytest.MonkeyPatch) -> None:
    async def pdf_file(_: web.Request) -> web.Response:
        return web.Response(body=b"%PDF-1.4 x")

    async def page(_: web.Request) -> web.Response:
        return web.Response(text="<html>", content_type="text/html")

    async def moved(request: web.Request) -> web.Response:
        raise web.HTTPFound(request.query["to"])

    async def go() -> None:
        app = web.Application()
        app.add_routes([web.get("/pdf", pdf_file), web.get("/page", page), web.get("/to", moved)])
        async with TestServer(app) as server:
            home = str(server.make_url("/"))
            monkeypatch.setattr(receipt_link, "_allowed", lambda url: url.startswith(home))
            assert await receipt_link.fetch(f"{home}pdf", limit=100) == b"%PDF-1.4 x"
            assert await receipt_link.fetch(f"{home}to?to=/pdf", limit=100) == b"%PDF-1.4 x"
            for path in ("page", "none", "to?to=https://other.example/"):
                with pytest.raises(receipt_link.LinkError):
                    await receipt_link.fetch(home + path, limit=100)
            with pytest.raises(receipt_link.LinkError):
                await receipt_link.fetch(f"{home}pdf", limit=5)

    asyncio.run(go())


@needs_poppler
@pytest.mark.parametrize("reply", [False, True])
def test_a_link_sent_to_the_bot(
    conn: sqlite3.Connection, w: dict[str, int], monkeypatch: pytest.MonkeyPatch, reply: bool
) -> None:
    async def fetch(url: str, *, limit: int) -> bytes:
        if "none" in url:
            raise receipt_link.LinkError("not a PDF or a picture")
        return text_pdf(SLIP)

    monkeypatch.setattr(receipt_link, "fetch", fetch)
    bot = FakeBot()
    dispatcher = build_dispatcher(BotContext(conn, OWNER))
    for path in ("none", "receipt?id=1"):
        sent = update(1, text=f"https://pay.example/{path}", reply_to=5 if reply else None)
        asyncio.run(dispatcher.feed_update(bot, sent))
        assert len(receipts.unsaved(conn)) == (path != "none")
    read_all(conn)
    assert [r.total for r in receipts.unsaved(conn)] == [113000]


# --- the bot's messages follow the app -------------------------------------------------------


class ChatBot(FakeBot):
    """Remembers what each message says now; old messages cannot be deleted."""

    def __init__(self, too_old: bool = False) -> None:
        super().__init__()
        self.says: dict[int, str] = {}
        self.too_old = too_old

    async def __call__(self, method: Any, request_timeout: int | None = None) -> Any:
        name = type(method).__name__
        if name == "DeleteMessage" and self.too_old:
            raise TelegramBadRequest(method, "message can't be deleted")
        if name == "EditMessageText":
            self.says[method.message_id] = method.text
        return await super().__call__(method, request_timeout)


def told_of(conn: sqlite3.Connection, message_id: int) -> int:
    row = conn.execute(
        "INSERT INTO receipt (status, total, printed_at, exact_time, shop, message_id)"
        " VALUES ('read', 15050, ?, 1, 'Крамниця', ?) RETURNING id",
        (T0, message_id),
    ).fetchone()
    return int(row[0])


def in_the_app(conn: sqlite3.Connection, bot: FakeBot, path: str, body: Any) -> None:
    async def go() -> None:
        ctx = BotContext(conn, OWNER)
        app = web.Application()
        listeners = {
            "on_allocated": app_listener(bot, ctx),
            "on_receipt_changed": receipt_listener(bot, ctx),
        }
        add_routes(app, WebApp(conn, TOKEN, OWNER, clock=lambda: NOW, **listeners))
        async with TestClient(TestServer(app)) as client:
            await post(client, path, body)
            for _ in range(10):
                await asyncio.sleep(0)

    asyncio.run(go())


def test_a_receipt_changed_in_the_app(conn: sqlite3.Connection, w: dict[str, int]) -> None:
    paid = op(conn, w["card"], "p", T0, -15050, description="Магазин")
    bot = ChatBot()
    receipt = told_of(conn, 700)
    in_the_app(conn, bot, f"/api/receipts/{receipt}/name", {"name": "Подарунки"})
    assert "Подарунки" in bot.says[700]
    items = [{"name": "Ліхтар", "amount": "150,50"}]
    in_the_app(conn, bot, f"/api/receipts/{receipt}", {"items": items, "txn": paid})
    assert "Ліхтар" in bot.says[700] and "Додано до платежу" in bot.says[700]
    items[0]["name"] = "Лампа"
    in_the_app(conn, bot, f"/api/receipts/{receipt}", {"items": items, "txn": paid})
    assert "Лампа" in bot.says[700] and bot.deleted == []


@pytest.mark.parametrize("too_old", [False, True])
def test_a_receipt_deleted_in_the_app(
    conn: sqlite3.Connection, w: dict[str, int], too_old: bool
) -> None:
    bot = ChatBot(too_old)
    in_the_app(conn, bot, f"/api/receipts/{told_of(conn, 700)}", {"delete": True})
    assert bot.deleted == ([] if too_old else [700])
    assert bot.says == ({700: "🗑 Чек видалено"} if too_old else {})


def test_a_receipt_read_anew_has_one_message(
    conn: sqlite3.Connection, w: dict[str, int], reader: list[str]
) -> None:
    bot = ChatBot()
    for message in (700, 701):
        receipts.add_photo(conn, b"photo", message_id=message)
        conn.execute("UPDATE receipt SET created_at = ?", (NOW,))
        read = asyncio.run(receipts.read_next(conn))
        assert read is not None
        asyncio.run(receipt_read(bot, BotContext(conn, OWNER), read))
    assert bot.deleted == [700] and [r.message_id for r in receipts.unsaved(conn)] == [701]


def test_the_message_about_an_xml_is_remembered(
    conn: sqlite3.Connection, w: dict[str, int]
) -> None:
    send_file(conn)
    assert receipts.unsaved(conn)[0].message_id is not None


def test_the_year_is_shown_unless_it_is_this_month(monkeypatch: pytest.MonkeyPatch) -> None:
    def at(*when: int) -> int:
        return int(datetime(*when, tzinfo=LOCAL_TZ).timestamp())

    monkeypatch.setattr(logic.time, "time", lambda: at(2030, 1, 15, 12))
    assert logic.moment(at(2030, 1, 2, 9, 5)) == "02.01, 09:05"
    assert logic.moment(at(2029, 12, 31, 23, 59)) == "31.12.2029, 23:59"
    assert logic.moment(at(2029, 1, 15, 12)) == "15.01.2029, 12:00"


# --- one receipt that comes several times -----------------------------------------


def look_alike(minutes: int = 0, code: str = "") -> str:
    """A code of a receipt of the same sum; without arguments, of the very same one."""
    at_ = datetime.fromtimestamp(T0 + minutes * 60, LOCAL_TZ)
    return QR.replace(f"{PRINTED:%H:%M:%S}", f"{at_:%H:%M:%S}").replace("&date", f"{code}&date")


def test_a_photo_and_then_its_code(
    conn: sqlite3.Connection, w: dict[str, int], reader: list[str]
) -> None:
    receipt = receipts.add_photo(conn, b"photo")
    read_all(conn)
    assert receipts.add_qr(conn, QR) == receipt
    (found,) = receipts.unsaved(conn)
    assert found.qr == QR and len(found.items) == 2


def test_a_photo_does_not_spoil_an_xml(
    conn: sqlite3.Connection, w: dict[str, int], reader: list[str]
) -> None:
    exact = Receipt(15050, T0, True, "Крамниця", (Item("Точна назва", 15050),))
    receipt = receipts.add_xml(conn, exact)
    receipts.add_qr(conn, QR)
    sent = receipts.add_photo(conn, b"photo")
    read_all(conn)
    assert receipts.current_id(conn, sent) == stored(conn, receipts.current_id(conn, receipt)).id
    (found,) = receipts.unsaved(conn)
    assert (found.items, found.qr, found.source) == (exact.items, QR, "xml")
    # Added to it by hand, it is not even read.
    reader[0] = TEXT.replace("Ліхтар", "Лихтар")
    receipts.add_photo(conn, b"photo", receipt_id=found.id)
    read_all(conn)
    assert stored(conn, found.id).items == exact.items
    assert stored(conn, found.id).status == "read"


def test_a_worse_photo_leaves_what_was_checked(
    conn: sqlite3.Connection, w: dict[str, int], reader: list[str]
) -> None:
    paid = op(conn, w["card"], "p", T0, -15050)
    receipt = receipts.add_photo(conn, b"photo", txn_id=paid)
    read_all(conn)
    mine = [Item("Ліхтар", 5000), Item("Батарейки", 10050)]
    receipts.save(conn, receipt, mine)
    reader[0] = TEXT.replace("50,00 A", "90,00 A")
    receipts.add_photo(conn, b"another", txn_id=paid)
    read_all(conn)
    found = stored(conn, receipt)
    assert (found.status, list(found.items), found.error) == ("saved", mine, receipts.KEPT)


def test_the_owner_is_asked_about_look_alikes(
    conn: sqlite3.Connection, w: dict[str, int], reader: list[str]
) -> None:
    receipt = receipts.add_photo(conn, b"photo")
    read_all(conn)
    other = receipts.add_qr(conn, look_alike(minutes=5))
    assert other != receipt
    assert [r.id for r in receipts.similar(conn, stored(conn, receipt))] == [other]
    assert "Схожий чек" in logic.render_receipt(conn, stored(conn, receipt))

    async def check(client: Any) -> None:
        page = await get(client, f"/api/receipts/{other}")
        assert [r["id"] for r in page["similar"]] == [receipt]
        url = f"/api/receipts/{other}/same"
        await post(client, url, {"with": receipt}, status=400)
        await post(client, url, {"with": other, "same": True}, status=400)
        assert await post(client, url, {"with": receipt, "same": False}) == {"receipt": other}
        assert (await get(client, f"/api/receipts/{receipt}"))["similar"] == []
        kept = (await post(client, url, {"with": receipt, "same": True}))["receipt"]
        gone = receipt if kept == other else other
        assert (await get(client, f"/api/receipts/{gone}"))["receipt"]["id"] == kept

    run(conn, check)
    (found,) = receipts.unsaved(conn)
    assert found.qr is not None and len(found.items) == 2
    # Different codes are different receipts, however alike.
    receipts.add_qr(conn, look_alike(minutes=5, code="9"))
    assert len(receipts.unsaved(conn)) == 2
    assert receipts.similar(conn, stored(conn, found.id)) == []


def test_what_changed_meanwhile_is_not_saved_over(
    conn: sqlite3.Connection, w: dict[str, int], reader: list[str]
) -> None:
    paid = op(conn, w["card"], "p", T0, -15050)
    receipt = receipts.add_photo(conn, b"photo")
    read_all(conn)

    async def check(client: Any) -> None:
        url = f"/api/receipts/{receipt}"
        seen = (await get(client, url))["receipt"]
        body = {
            "items": [{"name": "Старе", "amount": "150,50"}],
            "txn": paid,
            "version": seen["version"],
        }
        exact = Receipt(15050, T0, True, "Крамниця", (Item("Точна назва", 15050),))
        assert receipts.add_xml(conn, exact) == receipt
        assert "оновився" in (await post(client, url, body, status=409))["error"]
        now = (await get(client, url))["receipt"]
        assert (now["status"], now["items"][0]["name"]) == ("read", "Точна назва")
        await post(client, url, {**body, "version": now["version"]})

    run(conn, check)
    assert stored(conn, receipt).status == "saved"


def test_scanning_tells_whether_it_is_here(conn: sqlite3.Connection, w: dict[str, int]) -> None:
    paid = op(conn, w["card"], "p", T0, -15050)

    async def check(client: Any) -> None:
        first = await post(client, "/api/receipts/qr", {"text": QR})
        assert (first["known"], first["status"]) == (False, "read")
        receipts.save(conn, first["receipt"], [Item("Лампа", 15050)], txn_id=paid)
        again = await post(client, "/api/receipts/qr", {"text": QR})
        assert again == {"receipt": first["receipt"], "known": True, "status": "saved"}

    run(conn, check)
    (found,) = conn.execute("SELECT status FROM receipt").fetchall()
    assert found[0] == "saved"


def test_an_xml_of_another_number_is_another_receipt(
    conn: sqlite3.Connection, w: dict[str, int]
) -> None:
    exact = Receipt(15050, T0, True, "Крамниця", (Item("Лампа", 15050),), fiscal="4000000001/7")
    first = receipts.add_xml(conn, exact)
    assert receipts.add_xml(conn, exact) == first
    assert receipts.add_xml(conn, dataclasses.replace(exact, fiscal="4000000001/8")) != first
    # The minute may be told differently, the numbers are the same.
    late = dataclasses.replace(exact, printed_at=T0 + 3600)
    assert receipts.add_xml(conn, late) == first


def test_the_file_has_the_numbers() -> None:
    text = CLASSIC.replace('<E N="7"', '<E N="7" NO="0077"')
    found = receipt_xml.parse(text.encode("cp1251"))
    assert found is not None and found.fiscal == "4000000001/77"


def test_links_are_offered_until_the_code_is_known(
    conn: sqlite3.Connection, w: dict[str, int], reader: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    printed = TEXT + "ЧЕК № A1JkqBBBeeB\nФН ПРРО 4000000001\n"
    monkeypatch.setattr(ocr, "look", lambda image: (image, [box(0, 0, "...")]))
    monkeypatch.setattr(paddle, "lines", lambda _: printed)
    monkeypatch.setattr(qr_check, "look", lambda _: [])
    receipt = receipts.add_photo(conn, b"photo")
    read_all(conn)
    assert len(stored(conn, receipt).links) == 3
    assert receipts.add_qr(conn, QR) == receipt
    found = stored(conn, receipt)
    assert found.links == () and found.fiscal == "4000000001/1234567"


def test_a_code_confirmed_by_the_text_is_as_good(
    conn: sqlite3.Connection, w: dict[str, int], reader: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    printed = TEXT + "ЧЕК № A1JkqBBBeeB\nФН ПРРО 4000000001\n"
    monkeypatch.setattr(ocr, "look", lambda image: (image, [box(0, 0, "...")]))
    monkeypatch.setattr(paddle, "lines", lambda _: printed)
    monkeypatch.setattr(fiscal, "confirmed", lambda *_: QR)
    receipt = receipts.add_photo(conn, b"photo")
    read_all(conn)
    found = stored(conn, receipt)
    assert (found.qr, found.total, found.missing, found.links) == (QR, 15050, 0, ())


def test_receipts_of_two_payments_are_not_merged(
    conn: sqlite3.Connection, w: dict[str, int]
) -> None:
    ids = [
        receipts.add_qr(
            conn, look_alike(code=str(n)), txn_id=op(conn, w["card"], f"p{n}", T0, -15050)
        )
        for n in (1, 2)
    ]
    assert len(set(ids)) == 2
    with pytest.raises(LedgerError):
        receipts.merge(conn, *ids)


def test_a_code_for_a_receipt_that_was_not_read(
    conn: sqlite3.Connection, w: dict[str, int], reader: list[str]
) -> None:
    reader[0] = "..."
    receipt = receipts.add_photo(conn, b"photo")
    read_all(conn)
    assert stored(conn, receipt).status == "failed"
    assert receipts.add_qr(conn, QR, receipt_id=receipt) == receipt
    found = stored(conn, receipt)
    assert (found.status, found.total, found.error) == ("read", 15050, None)


def test_the_number_of_a_merged_receipt_may_be_taken(
    conn: sqlite3.Connection, w: dict[str, int], reader: list[str]
) -> None:
    kept = receipts.add_xml(conn, Receipt(15050, T0, True, None, (Item("Лампа", 15050),)))
    receipts.save(conn, kept, [Item("Лампа", 15050)], txn_id=op(conn, w["card"], "p", T0, -15050))
    gone = receipts.add_photo(conn, b"photo")
    read_all(conn)
    assert receipts.current_id(conn, gone) == kept
    assert receipts.add_photo(conn, b"other") == gone  # SQLite gives the number again
    assert receipts.current_id(conn, gone) == gone


# --- nothing a photo does stops the service ---------------------------------------


@pytest.mark.parametrize("keep", [False, True])
def test_the_same_receipt_twice_on_one_photo(
    conn: sqlite3.Connection, w: dict[str, int], monkeypatch: pytest.MonkeyPatch, keep: bool
) -> None:
    if keep:
        receipt_files.choose(conn, receipt_files.KEEP, True)
    one = Receipt(15050, T0, True, "Крамниця", (Item("Лампа", 15050),))
    monkeypatch.setattr(reading, "read_apart", lambda *_, **__: [(one, None), (one, None)])
    for n in range(2):
        receipts.add_photo(conn, b"photo %d" % n, message_id=n + 1)
        read_all(conn)
        (found,) = receipts.unsaved(conn)
        assert found.items == one.items
        assert len(receipt_files.of_receipt(conn, found.id)) == (n + 1 if keep else 0)


def test_a_photo_that_stops_the_service_is_given_up(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    def stopped(*_: Any, **__: Any) -> None:
        raise asyncio.CancelledError

    monkeypatch.setattr(reading, "read_apart", stopped)
    receipt = receipts.add_photo(conn, b"photo")
    for _ in range(receipts.MAX_ATTEMPTS):
        with pytest.raises(asyncio.CancelledError):
            read_all(conn)
        assert stored(conn, receipt).status == "queued"
    read_all(conn)
    found = stored(conn, receipt)
    assert (found.status, found.error) == ("failed", receipts.TIRESOME)


def test_the_queue_survives_a_failure(
    conn: sqlite3.Connection, reader: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(receipts, "RETRY", 0)
    receipts.add_photo(conn, b"one")
    told: list[int] = []

    async def go() -> None:
        done = asyncio.Event()

        async def on_read(read_: list[receipts.Told]) -> None:
            told.append(read_[0].id)
            if len(told) == 1:
                receipts.add_photo(conn, b"two")
                raise RuntimeError("no way to tell")
            done.set()

        loop = asyncio.create_task(receipts.receipt_loop(conn, asyncio.Event(), on_read))
        await asyncio.wait_for(done.wait(), 5)
        loop.cancel()

    asyncio.run(go())
    assert len(told) == 2


@pytest.mark.apart
def test_reading_in_a_process_of_its_own(monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(ocr.OcrError, match="not a photo"):
        reading.read_apart(b"not a photo", now=NOW, total=None)
    monkeypatch.setattr(reading, "TIMEOUT", 0.01)
    with pytest.raises(ocr.OcrError, match="too long"):
        reading.read_apart(b"not a photo", now=NOW, total=None)


@pytest.mark.apart
@pytest.mark.skipif(not ocr.available(), reason="no recognizer")
def test_what_was_read_comes_back_whole() -> None:
    code = zxingcpp.create_barcode(QR, zxingcpp.BarcodeFormat.QRCode)
    picture = Image.fromarray(zxingcpp.write_barcode_to_image(code, scale=6)).convert("L")
    page = Image.new("L", (900, 1200), "white")
    page.paste(picture, (100, 100))
    file = io.BytesIO()
    page.save(file, "PNG")
    ((found, read_code),) = reading.read_apart(file.getvalue(), now=NOW, total=None)
    assert read_code == QR and (found.total, found.exact_time) == (15050, True)


def test_a_qoi_picture() -> None:
    # Pillow reads the format; a 2 x 1 picture: one white pixel, repeated.
    data = b"qoif" + (2).to_bytes(4) + (1).to_bytes(4) + bytes([3, 0])
    data += bytes([0xFE, 255, 255, 255, 0xC0]) + bytes(7) + b"\x01"
    assert ocr.open_photo(data).size == (2, 1)
    assert receipt_files.kind_of(data) == "qoi"


# --- mistakes of reading ----------------------------------------------------------


def test_the_heading_is_not_goods() -> None:
    text = """ТОВ "ВИГАДАНА КРАМНИЦЯ"
161
Містечко, вул. Перша,    24,00
ПН 000000000000
Оператор 1
Лампа вигадана    24,00 А
Стілець вигаданий    30,00 А
СУМА    54,00 ГРН
"""
    found = read([text], now=NOW)
    assert [(i.name, i.amount) for i in found.items] == [
        ("Лампа вигадана", 2400),
        ("Стілець вигаданий", 3000),
    ]


def test_a_misread_price_is_told_by_the_quantity() -> None:
    text = """Крамниця вигадана
Лампа вигадана    24,00 А
2 х 24.,00
Стілець вигаданий    46,00
СУМА    72,00 ГРН
"""
    assert [i.amount for i in read([text], now=NOW).items] == [2400, 4800]


def test_a_name_under_the_price() -> None:
    text = """Крамниця вигадана
Чек № 1
1.000 х 29.00    29.00 А
Лампа вигадана
1.000 х 34.00    34.00 А
5.5х5.5см 00-1111
СУМА    63,00 ГРН
"""
    found = read([text], now=NOW)
    assert [i.amount for i in found.items] == [2900, 3400]
    assert found.items[0].name == "Лампа вигадана"
    assert found.items[1].name == "5.5х5.5см 00-1111"


def test_the_better_reader_gives_the_names() -> None:
    better = "Крамниця вигадана\nЧек № 1\nЛампа    24,00 А\nСтілець    38,00 А\nСУМА    54,00"
    worse = "KPAMH\nЧек № 1\n/lamna ab    24,00 А\nCtineub    30,00 А\nСУМА    54,00"
    found = read([better, worse], now=NOW, first_best=True)
    assert [(i.name, i.amount) for i in found.items] == [("Лампа", 2400), ("Ctineub", 3000)]
    # If no reading adds up, words are better than noise.
    found = read([better, worse.replace("30,00", "31,00")], now=NOW, first_best=True)
    assert [i.name for i in found.items] == ["Лампа", "Стілець"]


def test_digits_taken_for_letters() -> None:
    seen = [
        box(50, 100, "На6ір 6атарейок"),
        box(50, 140, "4ЕК № 6"),
        box(50, 180, "ЛАМПА LED6 х6шт"),
    ]
    assert paddle.lines(seen).splitlines() == ["Набір батарейок", "ЧЕК № 6", "ЛАМПА LED6 х6шт"]


def test_a_misread_comma_and_bar_code() -> None:
    text = (
        'ТОВ "Крамниця"\n1×    17,00\nШ трижкод 4820000000001\nЛампа біла мала\n17;00А\n'
        "1×    12,00\nШтриход 4820000000002\nСвічка синя велика\n12,00А\nСУМА    29,00 грн\n"
    )
    found = read([text], now=NOW)
    assert found.adds_up
    assert [i.name for i in found.items] == ["Лампа біла мала", "Свічка синя велика"]
