"""Look at the Mini App in a real (headless) browser, on made-up data.

Starts the monobank stand-in (fake_mono.py), sets up a fresh database through
Kalyta's own CLI (accounts, setup, jar, import), serves the Mini App with
launch data signed for a test owner, then walks through every screen on a
phone-sized viewport in a light and a dark Telegram theme. Screenshots go
to dev/out/; browser errors and failed requests are reported and fail the run.

    uv run --group ui playwright install chromium-headless-shell   # once
    uv run --group ui python dev/ui_check.py
"""

from __future__ import annotations

import asyncio
import io
import json
import os
import socket
import sqlite3
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from datetime import date, timedelta
from pathlib import Path
from urllib.parse import quote, urlencode

import httpx
from aiohttp import web
from fake_mono import TOKEN, FakeMono
from PIL import Image
from playwright.sync_api import Page, sync_playwright

from kalyta.local_model import LocalModel

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "dev" / "out"
BOT_TOKEN = "123456:" + "U" * 35  # never sent anywhere: only signs the launch data
OWNER = 1_000_001
THEMES = {
    "light": {
        "bg_color": "#ffffff",
        "secondary_bg_color": "#efeff4",
        "section_bg_color": "#ffffff",
        "text_color": "#000000",
        "hint_color": "#8e8e93",
        "link_color": "#007aff",
        "button_color": "#007aff",
        "button_text_color": "#ffffff",
        "destructive_text_color": "#ff3b30",
    },
    "dark": {
        "bg_color": "#000000",
        "secondary_bg_color": "#1c1c1d",
        "section_bg_color": "#2c2c2e",
        "text_color": "#ffffff",
        "hint_color": "#98989e",
        "link_color": "#3e88f7",
        "button_color": "#3e88f7",
        "button_text_color": "#ffffff",
        "destructive_text_color": "#eb5545",
    },
}


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class Servers:
    """The monobank stand-in and Kalyta's web app, on one loop in a thread."""

    def __init__(self) -> None:
        self.loop = asyncio.new_event_loop()
        self.runners: list[web.AppRunner] = []
        threading.Thread(target=self.loop.run_forever, daemon=True).start()

    def start(self, app: web.Application, port: int) -> None:
        async def go() -> None:
            runner = web.AppRunner(app, access_log=None)
            await runner.setup()
            await web.TCPSite(runner, "127.0.0.1", port).start()
            self.runners.append(runner)

        asyncio.run_coroutine_threadsafe(go(), self.loop).result()

    def call[T](self, fn: Callable[[], T]) -> T:
        """Run ``fn`` on the servers' thread (where the app's database connection lives)."""

        async def go() -> T:
            return fn()

        return asyncio.run_coroutine_threadsafe(go(), self.loop).result()

    def stop(self) -> None:
        async def go() -> None:
            for runner in self.runners:
                await runner.cleanup()

        asyncio.run_coroutine_threadsafe(go(), self.loop).result()
        self.loop.call_soon_threadsafe(self.loop.stop)


def prepare_database(mono_port: int, name: str) -> Path:
    from kalyta import cli

    db = OUT / f"ui-{name}.db"
    for leftover in OUT.glob(f"ui-{name}.db*"):
        leftover.unlink()
    mono_url = f"http://127.0.0.1:{mono_port}"  # the stand-in started by main()
    os.environ["KALYTA_DB"] = str(db)
    os.environ["MONO_TOKEN"] = TOKEN  # the stand-in's made-up token
    os.environ["KALYTA_MONO_API"] = mono_url
    since = (date.today() - timedelta(days=60)).isoformat()
    steps = [
        ["migrate"],
        ["accounts"],
        ["setup", "--me", "Тест"],
        ["jar", "2", "--kind", "savings", "--emergency"],
        ["jar", "3", "--kind", "target"],
        *(["import", "--account", str(n), "--since", since] for n in (1, 2, 3)),
    ]
    for step in steps:
        if cli.main(step) != 0:
            raise SystemExit(f"kalyta {' '.join(step)} failed")
    return db


def decide_some(db: Path) -> None:
    """A few decisions, so that every screen has something to show."""
    from kalyta import db as kdb
    from kalyta.bot import logic
    from kalyta.bot.parse import parse_allocation
    from kalyta.ledger import add_manual_transaction, create_person, personal_fund

    conn = kdb.connect(db)
    try:
        create_person(conn, "Олена")
        card = conn.execute("SELECT id FROM account WHERE is_jar = 0").fetchone()[0]
        comment = "Благодійність 200,50₴ + Цдака 100₴"
        add_manual_transaction(
            conn,
            card,
            time=int(time.time()) - 60,
            amount=-30_050,
            description="Фонд «Приклад»",
            comment=comment,
        )
        ids, _ = logic.todo(conn, limit=500, now=int(time.time()))
        for txn_id in ids[: len(ids) // 2]:
            view = logic.load_txn(conn, txn_id)
            assert view is not None
            if view.amount == 2_500_000:
                logic.allocate_text(conn, txn_id, parse_allocation("я #робота"))
            elif view.description.startswith("Від: Олена"):
                logic.allocate_text(conn, txn_id, parse_allocation("олена"))
            elif view.amount < -20_000 and txn_id % 3 == 0:
                logic.allocate_text(conn, txn_id, parse_allocation("олена 100 за квитки; я"))
            else:
                logic.allocate_whole(conn, txn_id, personal_fund(conn))
    finally:
        conn.close()


def app_url(port: int, theme: dict[str, str]) -> str:
    from kalyta.webapp.auth import sign

    fields = {
        "auth_date": str(int(time.time())),
        "query_id": "AAuicheck",
        "user": json.dumps({"id": OWNER, "first_name": "Тест"}),
    }
    init_data = urlencode({**fields, "hash": sign(fields, BOT_TOKEN)})
    return (
        f"http://127.0.0.1:{port}/app/#tgWebAppData={quote(init_data, safe='')}"
        f"&tgWebAppThemeParams={quote(json.dumps(theme), safe='')}"
    )


def swipe(page: Page, start: tuple[int, int], end: tuple[int, int]) -> None:
    """One finger from start to end, as real touch input."""
    cdp = page.context.new_cdp_session(page)
    for kind, at in (("touchStart", start), ("touchMove", end), ("touchEnd", None)):
        points = [{"x": at[0], "y": at[1]}] if at else []
        cdp.send("Input.dispatchTouchEvent", {"type": kind, "touchPoints": points})
    cdp.detach()


def walk(page: Page, name: str) -> None:
    """Every screen once; one allocation through the UI."""

    def shot(label: str) -> None:
        page.wait_for_timeout(250)
        page.screenshot(path=OUT / f"{name}-{label}.png", full_page=True)

    def tab(label: str) -> None:
        page.locator("#tabs button", has_text=label).click()
        page.wait_for_selector(
            "#view:not(.busy) .list, #view:not(.busy) .empty, #view:not(.busy) .card", timeout=5000
        )

    page.wait_for_selector("#view:not(.busy) .list, #view:not(.busy) .empty", timeout=10_000)
    shot("1-todo")
    page.locator("#view:not(.busy) .list .row").first.click()
    page.wait_for_selector("#view:not(.busy) .hero")
    page.get_by_text("Залишок після").wait_for()
    shot("2-txn")
    page.get_by_placeholder("Коментар (").fill("чернетка")
    page.get_by_role("button", name="Зберегти коментар").click()
    page.wait_for_selector("#toast:not([hidden]):has-text('Коментар збережено')")
    shot("2b-note-kept")
    page.locator("#view:not(.busy) .back").click()
    page.locator("#view:not(.busy) .list .row", has_text="чернетка").first.click()
    page.wait_for_selector("#view:not(.busy) .hero")
    note = page.get_by_placeholder("Коментар (")
    assert note.input_value() == "чернетка"
    note.fill("2 кави, булочка")
    page.locator("#view:not(.busy) .chips .chip", has_text="Особисті").first.click()
    page.wait_for_selector("#toast:not([hidden]):has-text('озподілено')")
    shot("3-after-allocation")
    page.locator("#view:not(.busy) .back").click()
    tab("Огляд")
    shot("4-overview")
    person = page.locator("#view:not(.busy) button.row", has_text="Олена")
    if person.count():
        person.first.click()
        page.wait_for_selector("#view:not(.busy) .hero")
        shot("5-person")
        page.locator("#view:not(.busy) .list button.row").first.click()
        page.get_by_role("button", name="Перейти до виписки").wait_for()
        page.locator("#view:not(.busy) .back").click()
        page.wait_for_selector("#view:not(.busy) .hero .desc:has-text('👤 Олена')")
        page.locator("#view:not(.busy) .back").click()
    page.locator("#view:not(.busy) button.row", has_text="Особисті").first.click()
    page.wait_for_selector("#view:not(.busy) .hero")
    page.evaluate("window.scrollTo(0, 600)")
    page.wait_for_selector("#view:not(.busy) .navbar .title.shown:has-text('Особисті')")
    page.wait_for_timeout(250)
    page.screenshot(path=OUT / f"{name}-11-fund-scrolled.png")
    page.evaluate("window.scrollTo(0, 0)")
    page.screenshot(path=OUT / f"{name}-11-fund.png")
    # Only a mostly horizontal swipe from the left edge goes back.
    for start, end in (((200, 300), (380, 300)), ((5, 300), (90, 500)), ((5, 300), (40, 300))):
        swipe(page, start, end)
        assert page.locator("#view:not(.busy) .navbar").count(), (start, end)
    swipe(page, (5, 300), (200, 320))
    page.wait_for_selector("#view:not(.busy) button.row:has-text('Імпортувати старіші')")
    page.locator("#view:not(.busy) button.row", has_text="Імпортувати старіші").click()
    page.wait_for_selector("#view:not(.busy) input[type=checkbox]")
    page.locator("#view:not(.busy) input[type=date]").fill(
        (date.today() - timedelta(days=400)).isoformat()
    )
    shot("12-import")
    page.get_by_role("button", name="Імпортувати").click()
    page.get_by_role("button", name="Зупинити").wait_for()
    shot("13-import-running")
    page.locator("#view:not(.busy) .back").click()
    page.locator("#view:not(.busy) button.row", has_text="Імпорт триває").click()
    page.get_by_role("button", name="Зупинити").click()
    page.wait_for_selector("#view:not(.busy) input[type=checkbox]")
    page.locator("#view:not(.busy) .back").click()
    page.locator("#view:not(.busy) button.row", has_text="Відрахування").or_(
        page.locator("#view:not(.busy) button.row", has_text="Десятина")
    ).first.click()
    page.wait_for_selector("#view:not(.busy) .hero")
    if page.get_by_text("Рахувати доходи з").is_visible():
        page.locator("#view:not(.busy) input[type=date]").fill(
            (date.today() - timedelta(days=60)).isoformat()
        )
        page.locator("#view:not(.busy) .form select").select_option("payment")
        shot("8a-deduction-form")
        page.get_by_role("button", name="Зберегти").click()
    page.wait_for_selector("#view:not(.busy) .chip.on:has-text('Після сплати')")
    assert page.locator("#view:not(.busy) .chip", has_text="Після сплати").count() == 1
    page.get_by_role("button", name="Увесь час").click()
    page.wait_for_selector("#view:not(.busy) .chip.on:has-text('Увесь час')")
    page.get_by_text("Які доходи враховуються").click()
    exchange = page.locator("#view:not(.busy) details label", has_text="Обмін готівки").locator(
        "input"
    )
    before = exchange.is_checked()
    exchange.click()
    page.wait_for_function(
        """was => [...document.querySelectorAll('#view:not(.busy) details[open] label')]
          .some((l) => l.textContent.includes('Обмін готівки')
            && !l.querySelector('input').disabled && l.querySelector('input').checked !== was)""",
        arg=before,
    )
    shot("8-deduction")
    # A list left open is open on return, also by Telegram's own arrow (as iOS calls it).
    page.get_by_text("Надходження, що не враховані").click()
    skipped = page.locator(
        "#view:not(.busy) details[open]", has_text="Надходження, що не враховані"
    )
    skipped.locator("button.row").first.click()
    page.wait_for_selector("#view:not(.busy) .navbar + div .hero .amount")
    page.get_by_role("button", name="Перейти до виписки").wait_for()
    page.evaluate("window.TelegramGameProxy.receiveEvent('back_button_pressed', null)")
    skipped.locator("button.row").first.wait_for()
    # An income -> its place in the statement -> back the same way.
    page.locator("#view:not(.busy) button.row", has_text="ТОВ «Приклад»").first.click()
    page.get_by_role("button", name="Перейти до виписки").click()
    row = page.locator("#view:not(.busy) .row.focus")
    row.wait_for()
    page.wait_for_timeout(250)
    assert page.evaluate(
        """() => { const r = document.querySelector('.row.focus').getBoundingClientRect();
          return r.top > 0 && r.bottom < innerHeight; }"""
    ), "the operation is not on screen"
    page.screenshot(path=OUT / f"{name}-18-statement.png")
    page.locator("#view:not(.busy) .row:not(.focus)").first.click()
    page.wait_for_selector("#view:not(.busy) .hero .amount")
    page.locator("#view:not(.busy) .back").click()
    row.wait_for()
    newer = page.get_by_role("button", name="Новіші")
    if newer.count():
        newer.click()
        row.wait_for()
    page.locator("#view:not(.busy) .back").click()
    page.get_by_role("button", name="Перейти до виписки").wait_for()
    page.locator("#view:not(.busy) .back").click()
    page.wait_for_selector("#view:not(.busy) .navbar .title:text-is('Десятина, 10%')")
    page.locator("#view:not(.busy) .back").click()
    tab("Операції")
    page.locator("#view:not(.busy) .marks", has_text="✂️ 2").first.wait_for()
    page.locator("#view:not(.busy) .marks", has_text="📝").first.wait_for()
    page.screenshot(path=OUT / f"{name}-6-marks.png")
    shot("6-operations")
    with_top_ups = page.locator("#view:not(.busy) button.row", has_text="2 кави, булочка").first
    with_top_ups.click()
    page.wait_for_selector("#view:not(.busy) .hero")
    shot("9-decided")
    page.locator("#view:not(.busy) .back").click()
    page.get_by_role("button", name="Нерозподілені").click()
    page.wait_for_selector("#view:not(.busy) .chip.on:has-text('Нерозподілені')")
    shot("10-open")
    tab("Місяць")
    shot("7-month")
    page.locator("#view:not(.busy) button.bar.expense").first.click()
    page.wait_for_selector("#view:not(.busy) .hero")
    shot("14-category")
    page.locator("#view:not(.busy) .list .row").first.click()
    page.wait_for_selector("#view:not(.busy) .chip.tag.on")
    page.locator("#view:not(.busy) .back").click()
    page.wait_for_selector("#view:not(.busy) .hero")
    page.locator("#view:not(.busy) .back").click()
    # A payment whose comment spells out its parts.
    tab("Операції")
    page.get_by_role("button", name="Усі", exact=True).click()
    page.wait_for_selector("#view:not(.busy) .chip.on:has-text('Усі')")
    page.locator("#view:not(.busy) button.row", has_text="Фонд «Приклад»").first.click()
    page.wait_for_selector("#view:not(.busy) .hero")
    shot("15-proposal")
    page.get_by_role("button", name="💬").click()
    page.locator("#view:not(.busy) .list button.row", has_text="Цдака").click()
    page.wait_for_selector("#view:not(.busy) .list button.row.picked:has-text('Цдака')")
    shot("16-split-parts")
    page.locator("#view:not(.busy) details summary").click()
    text = page.locator("#view:not(.busy) textarea").input_value()
    assert text == "я 200,50 #Благодійність\nя 100 Цдака", text
    page.locator("#view:not(.busy) textarea").fill("я 50%; Олена 40%")
    page.get_by_role("button", name="Розподілити", exact=True).click()
    page.wait_for_selector("#view:not(.busy) .error:has-text('Куди записати решту')")
    assert "null" not in page.locator("#view:not(.busy) .error").inner_text()
    page.screenshot(path=OUT / f"{name}-17-error.png")
    page.locator("#view:not(.busy) textarea").fill("я 50%; Олена 50%")
    page.get_by_role("button", name="Розподілити", exact=True).click()
    page.locator("#view:not(.busy) .list button.row", has_text="👤 Олена").wait_for()
    # The keyboard's "done" key saves the comment and closes the keyboard.
    page.get_by_placeholder("Коментар (").fill("разом")
    page.get_by_placeholder("Коментар (").press("Enter")
    assert page.evaluate("document.activeElement === document.body"), "the field kept the focus"
    page.wait_for_selector("#toast:not([hidden]):has-text('Коментар збережено')")
    page.locator("#view:not(.busy) .list button.row.picked", has_text="разом").wait_for()
    # Correct the current split: drop one part, say who takes the rest.
    page.locator("#view:not(.busy) details summary").click()
    page.locator("#view:not(.busy) textarea").fill("Олена 100 разом")
    page.get_by_role("button", name="Розподілити", exact=True).click()
    page.locator("#view:not(.busy) .error .chip", has_text="Особисті").click()
    page.locator("#view:not(.busy) .list button.row", has_text="200,50").wait_for()


def forget_overpayment(page: Page, name: str) -> None:
    """Overpay the deduction, forget that (asked twice), then take it back."""

    def percent(value: str) -> None:
        page.locator("#view:not(.busy) details summary", has_text="Змінити відсоток").click()
        page.locator("#view:not(.busy) .form input[inputmode=decimal]").fill(value)
        page.get_by_role("button", name="Зберегти").click()
        page.wait_for_selector(f"#view:not(.busy) .hero .desc:has-text(', {value}%')")

    page.locator("#view:not(.busy) .back").click()
    page.locator("#tabs button", has_text="Операції").click()
    page.locator("#view:not(.busy) button.row", has_text="2 кави, булочка").first.click()
    page.locator("#view:not(.busy) .chip.tag", has_text="Десятина").click()
    page.wait_for_selector("#view:not(.busy) .chip.tag.on:has-text('Десятина')")
    page.locator("#view:not(.busy) .back").click()
    page.locator("#tabs button", has_text="Огляд").click()
    page.locator("#view:not(.busy) button.row", has_text="Десятина").click()
    page.wait_for_selector("#view:not(.busy) .hero")
    percent("0.01")
    page.locator("#view:not(.busy) details summary", has_text="Переплата").click()
    page.get_by_role("button", name="Скинути переплату").click()
    page.screenshot(path=OUT / f"{name}-19-overpaid.png")
    page.get_by_role("button", name="Точно скинути").click()
    page.wait_for_selector("#view:not(.busy) summary:has-text('Переплату скинуто станом на')")
    page.wait_for_selector("#view:not(.busy) .hero .amount:not(:has-text('наперед'))")
    page.screenshot(path=OUT / f"{name}-20-forgotten.png")
    page.get_by_role("button", name="Скасувати скидання").click()
    page.get_by_role("button", name="Точно повернути").click()
    page.wait_for_selector("#view:not(.busy) .hero .amount:has-text('наперед')")
    percent("10")


def hide_old(page: Page, name: str) -> None:
    """Old undecided operations: hide (asked twice), then show again."""
    page.locator("#view:not(.busy) .back").click()
    page.locator("#tabs button", has_text="Розподіл").click()
    page.locator("#view:not(.busy) details summary", has_text="Приховати старі").click()
    page.get_by_role("button", name="Приховати", exact=True).click()
    page.screenshot(path=OUT / f"{name}-21-hide-old.png", full_page=True)
    page.get_by_role("button", name="Точно приховати").click()
    page.wait_for_selector("#view:not(.busy) summary:has-text('приховано')")
    assert not page.get_by_text("без розподілу").count()
    page.get_by_role("button", name="Показувати знову").click()
    page.get_by_role("button", name="Точно показувати").click()
    page.get_by_text("без розподілу").wait_for()


def edit_category(page: Page, name: str) -> None:
    """Rename a category there and back."""
    page.locator("#tabs button", has_text="Огляд").click()
    page.locator("#view:not(.busy) button.row", has_text="перейменувати").click()
    page.wait_for_selector(".enter")
    width = page.evaluate("[document.documentElement.scrollWidth, innerWidth]")
    assert width[0] <= width[1], f"the page is wider than the screen: {width}"
    page.wait_for_selector("#view:not(.busy) .hero .desc:has-text('Категорії')")
    page.screenshot(path=OUT / f"{name}-22-categories.png")
    for old, new in (("Розваги", "Дозвілля"), ("Дозвілля", "Розваги")):
        page.locator("#view:not(.busy) button.row", has_text=old).click()
        page.get_by_label("Назва", exact=True).fill(new)
        page.screenshot(path=OUT / f"{name}-23-category.png", full_page=True)
        page.get_by_role("button", name="Перейменувати").click()
        page.get_by_role("button", name=f"Точно «{new}»?").click()
        page.locator("#view:not(.busy) button.row", has_text=new).wait_for()


def ask_model(page: Page, name: str) -> None:
    """The stand-in model suggests; the owner agrees."""
    page.locator("#view:not(.busy) .back").click()
    page.locator("#tabs button", has_text="Розподіл").click()
    page.locator("#view:not(.busy) .list .row", has_text="Продуктовий").first.click()
    page.get_by_role("button", name="Підказати").click()
    page.get_by_text("🤖 «Особисті» · #").wait_for()  # a category the rules know stands
    page.screenshot(path=OUT / f"{name}-24-model.png")
    page.get_by_role("button", name="Так і записати").click()
    page.wait_for_selector("#toast:not([hidden]):has-text('озподілено')")


def stand_in_reader(conn: sqlite3.Connection) -> int:
    """Every photo "says" what this payment was for, with one price misread."""
    from datetime import datetime

    from kalyta import ocr, reading
    from kalyta.receipt_text import LOCAL_TZ

    paid = conn.execute(
        "SELECT id, time, -amount AS paid FROM txn WHERE amount < -10000 AND id NOT IN"
        " (SELECT out_txn_id FROM txn_link) ORDER BY time LIMIT 1"
    ).fetchone()
    rest = paid["paid"] - 2550
    text = (
        'ТОВ "ВИГАДАНА КРАМНИЦЯ"\nАРТ № 1001 Батарейки сольові\nсині 4ШТ   25,50 A\n'
        f"Ліхтар кишеньковий     {(rest + 1000) / 100:.2f} A\n"
        f"СУМА   {paid['paid'] / 100:.2f} ГРН\n"
        f"{datetime.fromtimestamp(paid['time'], LOCAL_TZ):%d.%m.%Y %H-%M-%S}\n"
    )
    reading.read_apart = reading.read_photo  # these replace the reader of this process
    ocr.available = lambda: True
    ocr.look = lambda image: (image, [])
    ocr.qr_codes = lambda _: []
    ocr.texts = lambda _: iter([text])
    return rest


def receipt(page: Page, name: str, rest: int) -> None:
    """Photograph a receipt, correct a price, save it to the payment it was found for."""
    photo = io.BytesIO()
    Image.effect_noise((3000, 4000), 60).save(photo, "JPEG", quality=95)  # must be shrunk
    page.locator("#tabs button", has_text="Огляд").click()
    page.locator("#view:not(.busy) button.row", has_text="Чеки").click()
    page.wait_for_selector("#view:not(.busy) .hero .desc:has-text('Чеки')")
    page.locator("label.row", has_text="Зберігати файли чеків").locator("input").check()
    page.locator("#view:not(.busy) label.row:not(.off)", has_text="Видаляти з чату").wait_for()
    page.screenshot(path=OUT / f"{name}-30-receipts.png", full_page=True)
    page.locator("input[type=file]").set_input_files(
        {"name": "r.jpg", "mimeType": "image/jpeg", "buffer": photo.getvalue()}
    )
    page.get_by_text("зайві 10,00").wait_for(timeout=15000)
    page.screenshot(path=OUT / f"{name}-31-receipt.png", full_page=True)
    page.get_by_role("button", name="Зберегти").click()
    page.get_by_role("button", name="Не сходиться. Зберегти так?").wait_for()
    page.get_by_label("Ціна").nth(1).fill(f"{rest // 100},{rest % 100:02d}")
    page.get_by_label("Вказати кількість").first.click()
    page.get_by_label("Ціна за одиницю").fill("12,75")
    page.get_by_role("button", name="Зберегти", exact=True).click()
    page.get_by_text("Скільки: «").wait_for()
    page.get_by_label("Кількість чи вага").fill("3")
    page.get_by_label("Готово").click()
    page.get_by_label("Змінити кількість: 3 × 12,75").click()
    page.screenshot(path=OUT / f"{name}-31-quantity.png", full_page=True)
    page.get_by_label("Кількість чи вага").fill("2")  # and saved without "done"
    page.locator(".form .item").nth(1).get_by_label("Вище").click()
    assert "Ліхтар" in page.get_by_label("Назва", exact=True).first.input_value()
    page.screenshot(path=OUT / f"{name}-31-moved.png", full_page=True)
    page.get_by_role("button", name="Зберегти", exact=True).click()
    page.wait_for_selector("#toast:not([hidden]):has-text('Чек збережено')")
    page.locator("#view:not(.busy) .list .row", has_text="Ліхтар кишеньковий").wait_for()
    goods = page.locator("#view:not(.busy) .list .row", has_text="Батарейки")
    assert "2 × 12,75" in goods.inner_text()
    order = page.locator("#view").inner_text()
    assert order.index("Ліхтар кишеньковий") < order.index("Батарейки"), "the order is lost"
    page.screenshot(path=OUT / f"{name}-32-receipt-saved.png", full_page=True)
    bank = page.locator("#view .hero .desc").inner_text()
    page.get_by_label("Змінити назву").click()
    page.screenshot(path=OUT / f"{name}-32-rename.png")
    page.get_by_label("Нова назва").fill("Моя крамниця")
    page.get_by_label("Нова назва").press("Enter")
    page.get_by_text(f"Початкова назва: {bank}").wait_for()
    page.wait_for_timeout(300)
    page.screenshot(path=OUT / f"{name}-32-renamed.png")
    assert not page.locator(".navbar .title.shown").count(), "the heading is in the bar too"
    page.get_by_role("button", name="Змінити чек").click()
    page.wait_for_selector("#view:not(.busy) .hero .desc:has-text('🧾 Моя крамниця')")
    page.get_by_label("Змінити назву").click()
    page.get_by_role("button", name=f"Повернути «{bank}»").click()
    page.wait_for_selector(f"#view:not(.busy) .hero .desc:has-text('🧾 {bank}')")
    page.locator("#view:not(.busy) .back").click()
    page.wait_for_selector(f"#view:not(.busy) .hero .desc:text-is('{bank}')")
    page.get_by_role("button", name="Змінити чек").click()
    page.get_by_role("button", name="➖ Знижка").click()
    page.get_by_label("Ціна").nth(2).fill("5")
    page.get_by_text("бракує 5,00").wait_for()
    page.locator("#view:not(.busy) .back").click()
    page.locator("#view:not(.busy) .back").click()
    page.locator("#view:not(.busy) .back").click()
    page.locator("#tabs button", has_text="Операції").click()
    page.locator("#view:not(.busy) input[type=search]").fill("ліхтар")
    page.locator("#view:not(.busy) input[type=search]").press("Enter")
    page.locator("#view:not(.busy) .list .row", has_text="🧾").wait_for()
    page.screenshot(path=OUT / f"{name}-33-receipt-found.png")
    files_of_receipts(page, name)


def look_alike(conn: sqlite3.Connection, n: int) -> None:
    """A photo with no time on it, the code of the same receipt, then its XML."""
    from kalyta import receipts
    from kalyta.fiscal import links, printed
    from kalyta.receipt_text import Item, Receipt

    now = int(time.time()) // 60 * 60
    if n == 0:
        text = "ЧЕК № C1JkqAAAeeA\nФН ПРРО 4000000001\n01.02.2026 13:34:11"
        told = printed(text, 7700)
        assert told is not None
        conn.execute(
            "INSERT INTO receipt (status, total, shop, links) VALUES ('read', 7700, 'Крамниця', ?)",
            (json.dumps(links(told)),),
        )
    elif n == 1:
        receipts.add_qr(
            conn,
            "https://cabinet.tax.gov.ua/cashregs/check?id=1&fn=4000000001&sm=77.0"
            f"&date={time.strftime('%Y%m%d&time=%H%M', time.localtime(now))}",
        )
    else:
        exact = Receipt(7700, now, True, "Крамниця", (Item("Точна назва", 7700),))
        receipts.add_xml(conn, exact)


def same_receipts(page: Page, name: str, add: Callable[[int], None]) -> None:
    """The list and the open receipt follow what comes; look-alikes are asked about."""
    page.locator("#tabs button", has_text="Огляд").click()
    page.locator("#view:not(.busy) button.row", has_text="Чеки").click()
    page.wait_for_selector("#view:not(.busy) .hero .desc:has-text('Чеки')")
    add(0)
    page.locator("#view:not(.busy) .list .row", has_text="77,00").click(timeout=8000)
    page.locator("button.chip", has_text="№ C1lkq").wait_for()
    assert page.locator("button.chip", has_text="№ C").count() == 3
    assert page.get_by_role("button", name="🔳 QR-код").count()
    page.wait_for_timeout(500)  # the screen has moved in
    page.screenshot(path=OUT / f"{name}-42-links.png", full_page=True)
    page.locator("#view:not(.busy) .back").click()
    add(1)
    page.locator("#view:not(.busy) .list .row", has_text="77,00").nth(1).wait_for(timeout=8000)
    page.locator("#view:not(.busy) .list .row", has_text="77,00").first.click()
    page.get_by_text("Схоже на інший чек").wait_for()
    page.wait_for_timeout(500)  # the screen has moved in
    page.screenshot(path=OUT / f"{name}-43-similar.png", full_page=True)
    page.get_by_label("Назва", exact=True).fill("Щось вписане")
    add(2)
    page.get_by_role("button", name="Показати нове замість вписаного").wait_for(timeout=8000)
    assert page.get_by_label("Назва", exact=True).input_value() == "Щось вписане"
    page.get_by_role("button", name="Показати нове замість вписаного").click()
    page.locator("#view:not(.busy) .similar").wait_for()
    assert page.get_by_label("Назва", exact=True).input_value() == "Точна назва"
    page.get_by_role("button", name="Так, об\u2019єднати").click()
    page.wait_for_selector("#toast:not([hidden]):has-text('один чек')")
    page.locator("#view:not(.busy) .hero").wait_for()
    page.wait_for_timeout(300)
    assert not page.locator(".similar").count()
    assert page.get_by_label("Назва", exact=True).input_value() == "Точна назва"
    page.get_by_role("button", name="Видалити чек").click()
    page.get_by_role("button", name="Точно видалити?").click()
    page.wait_for_selector("#view:not(.busy) .hero .desc:has-text('Чеки')")
    page.locator("#view:not(.busy) .back").click()


def what_is_new(page: Page, name: str) -> None:
    page.locator("#tabs button", has_text="Огляд").click()
    page.locator("#view:not(.busy) button.row", has_text="Що нового").click()
    page.locator("#view:not(.busy) .changes li").first.wait_for()
    page.wait_for_timeout(500)
    page.screenshot(path=OUT / f"{name}-44-changes.png", full_page=True)
    page.locator("#view:not(.busy) .back").click()


def files_of_receipts(page: Page, name: str) -> None:
    """Find the saved receipt, look at its photo, delete the receipt and take it back."""
    page.locator("#tabs button", has_text="Огляд").click()
    page.locator("#view:not(.busy) button.row", has_text="Чеки").click()
    page.locator("#view:not(.busy) button.row", has_text="Усі чеки").click()
    page.get_by_placeholder("Магазин чи товар").fill("ліхтар")
    page.get_by_placeholder("Магазин чи товар").press("Enter")
    page.locator("#view:not(.busy) button.row", has_text="📎").wait_for()
    page.screenshot(path=OUT / f"{name}-39-archive.png")
    page.locator("#view:not(.busy) button.row", has_text="📎").click()
    page.locator("#view:not(.busy) button.chip", has_text="📷 Фото ·").click()
    page.locator(".picture img").wait_for()
    page.wait_for_timeout(500)  # decoded and drawn
    drawn = page.locator(".picture img").bounding_box()
    assert drawn is not None and drawn["height"] > 200, "the photo is not shown"
    page.screenshot(path=OUT / f"{name}-39-file.png")
    page.locator("#view:not(.busy) .back").click()
    page.locator("#view:not(.busy) button.chip", has_text="Прибрати чек").click()
    page.get_by_role("button", name="Точно видалити?").click()
    page.wait_for_selector("#toast:not([hidden]):has-text('файл у кошику')")
    page.locator("#view:not(.busy) .back").click()
    page.locator("#view:not(.busy) button.row", has_text="Кошик").click()
    page.locator("#view:not(.busy) button.row", has_text="чек видалено").wait_for()
    page.screenshot(path=OUT / f"{name}-39-trash.png")
    page.locator("#view:not(.busy) button.row", has_text="чек видалено").click()
    page.get_by_role("button", name="Відновити").click()
    page.wait_for_selector("#toast:not([hidden]):has-text('Відновлено')")
    page.locator("#view:not(.busy) button.chip", has_text="📷 Фото ·").wait_for()
    for _ in range(3):
        page.locator("#view:not(.busy) .back").click()
    page.locator("#tabs button", has_text="Операції").click()


def question(page: Page, name: str) -> None:
    page.locator("#tabs button", has_text="Огляд").click()
    asked = page.locator("#view:not(.busy)").get_by_label("Спитай Калиту")
    asked.wait_for()
    page.wait_for_timeout(300)  # the screen has slid in
    page.screenshot(path=OUT / f"{name}-34-overview-ask.png")
    asked.fill("найбільші витрати за весь час")
    asked.press("Enter")
    answers = page.locator("#view:not(.busy) .bubble:not(.mine)")
    answers.filter(has_text="Найбільші витрати").wait_for()
    page.wait_for_timeout(300)
    page.screenshot(path=OUT / f"{name}-35-answer.png")
    answers.locator("button.row").first.click()
    page.locator("#view:not(.busy) h2", has_text="Чек").wait_for()
    page.locator("#view:not(.busy) .back").click()
    asked = page.locator("#view:not(.busy)").get_by_label("Спитай Калиту")
    asked.fill("чи вистачить мені на єдинорога?")  # only the model could tell
    asked.press("Enter")
    page.get_by_text("Можна вийти").wait_for()
    page.screenshot(path=OUT / f"{name}-36-thinking.png")
    page.locator("#view:not(.busy) .back").click()  # leave it to think
    page.get_by_role("button", name="До розмови").click()
    page.wait_for_selector("#view:not(.busy) .turn")
    page.locator(".thinking").wait_for(state="detached")
    assert page.locator(".turn").count() == 2
    asked = page.locator("#view:not(.busy)").get_by_label("Спитай Калиту")
    asked.fill("хто мені винен?")
    asked.press("Enter")
    answers.filter(has_text="Хто кому винен").wait_for()
    page.wait_for_timeout(300)
    page.screenshot(path=OUT / f"{name}-37-chat.png")
    page.get_by_role("button", name="Почати спочатку").click()
    page.locator(".chip", has_text="Хто мені винен?").wait_for()
    page.screenshot(path=OUT / f"{name}-38-chat-empty.png")


def cash_wallet(page: Page, name: str, withdraw: Callable[[], None]) -> None:
    """Open the wallet, spend cash, count it, take a withdrawal in and back."""
    page.locator("#view:not(.busy) .back").click()  # the next one to allocate is open
    page.locator("#tabs button", has_text="Огляд").click()
    page.locator("#view:not(.busy) button.row", has_text="Гаманець").click()
    page.wait_for_selector("#view:not(.busy) .hero .desc:has-text('Гаманець')")
    page.screenshot(path=OUT / f"{name}-25-wallet-off.png")
    page.get_by_label("Скільки готівки зараз").fill("1000")
    page.get_by_role("button", name="Почати").click()
    page.get_by_text("Стільки має бути готівкою").wait_for()
    page.get_by_label("Сума", exact=True).fill("120,50")
    page.get_by_label("На що чи від кого").fill("ринок")
    page.get_by_role("button", name="Записати").click()
    page.wait_for_selector("#view:not(.busy) .hero .desc:has-text('ринок')")
    page.locator("#view:not(.busy) .chips .chip", has_text="Особисті").first.click()
    page.wait_for_selector("#toast:not([hidden]):has-text('Збережено')")
    page.locator("#view:not(.busy) h2", has_text="Розподіл").wait_for()
    page.screenshot(path=OUT / f"{name}-26-cash-entry.png", full_page=True)
    page.locator("#view:not(.busy) .back").click()
    page.locator("#view:not(.busy) button.row", has_text="ринок").first.wait_for()
    page.locator("#view:not(.busy) details summary", has_text="Звірити").click()
    page.screenshot(path=OUT / f"{name}-27-wallet.png", full_page=True)
    page.get_by_label("Перерахували готівку").fill("800")
    page.get_by_role("button", name="Звірити", exact=True).click()
    page.wait_for_selector("#view:not(.busy) .hero .desc:has-text('Звірка готівки')")
    page.get_by_role("button", name="Видалити запис").click()
    page.get_by_role("button", name="Точно видалити?").click()
    page.get_by_text("Стільки має бути готівкою").wait_for()
    withdraw()
    page.locator("#view:not(.busy) .back").click()
    page.locator("#tabs button", has_text="Операції").click()
    page.locator("#view:not(.busy) button.row", has_text="Банкомат").first.click()
    page.get_by_role("button", name="Це зняття готівки").click()
    page.screenshot(path=OUT / f"{name}-28-withdrawal.png", full_page=True)
    page.get_by_role("button", name="Точно перенести").click()
    page.get_by_text("Переказ між своїми рахунками: Гаманець").wait_for()
    page.screenshot(path=OUT / f"{name}-29-linked.png", full_page=True)
    page.get_by_role("button", name="Це не готівка").click()
    page.get_by_role("button", name="Точно скасувати?").click()
    page.get_by_role("button", name="Це зняття готівки").wait_for()
    width = page.evaluate("[document.documentElement.scrollWidth, innerWidth]")
    assert width[0] <= width[1], f"the page is wider than the screen: {width}"
    page.locator("#view:not(.busy) .back").click()


def add_withdrawal(conn: sqlite3.Connection) -> None:
    from kalyta.ledger import add_manual_transaction

    card = conn.execute("SELECT id FROM account WHERE kind = 'bank' AND is_jar = 0").fetchone()[0]
    txn = add_manual_transaction(
        conn, card, time=int(time.time()), amount=-50_000, description="Банкомат"
    )
    conn.execute("UPDATE txn SET mcc = 6011 WHERE id = ?", (txn,))


def stand_in_model() -> LocalModel:
    """Always the same answer, in place of LM Studio."""
    content = json.dumps({"fund": "Особисті", "category": "Дім"})
    answer = {"choices": [{"message": {"content": content}}]}

    async def reply(request: httpx.Request) -> httpx.Response:
        if "єдинорога" in json.loads(request.content)["messages"][0]["content"]:
            await asyncio.sleep(3)  # as while it is being loaded
        return httpx.Response(200, json=answer)

    transport = httpx.MockTransport(reply)
    return LocalModel("http://model.test", transport=transport)


def main() -> int:
    """Each theme in its own process and on its own database, side by side."""
    OUT.mkdir(parents=True, exist_ok=True)
    if len(sys.argv) > 1:
        return check(sys.argv[1])
    runs = [subprocess.Popen([sys.executable, __file__, name]) for name in THEMES]
    return max([run.wait() for run in runs])


async def ignore(_: int) -> None:
    """Nobody to tell that a receipt was read: the app asks by itself."""


def check(name: str) -> int:
    servers = Servers()
    mono_port, app_port = free_port(), free_port()
    servers.start(FakeMono(seed=7, days=50).app(), mono_port)
    db = prepare_database(mono_port, name)
    decide_some(db)

    from kalyta import db as kdb
    from kalyta.receipts import receipt_loop
    from kalyta.webapp.api import WebApp, add_routes

    conn = servers.call(lambda: kdb.connect(db))
    app = web.Application()
    wake = asyncio.Event()
    model = stand_in_model()
    add_routes(
        app,
        WebApp(conn, BOT_TOKEN, OWNER, start_import=lambda: None, llm=model, on_receipt=wake.set),
    )
    rest = servers.call(lambda: stand_in_reader(conn))
    queue = asyncio.run_coroutine_threadsafe(receipt_loop(conn, wake, ignore), servers.loop)
    servers.start(app, app_port)

    problems: list[str] = []
    try:
        with sync_playwright() as p:
            browser = p.chromium.launch()
            for theme in (THEMES[name],):
                context = browser.new_context(
                    viewport={"width": 390, "height": 844},
                    device_scale_factor=2,
                    is_mobile=True,
                    has_touch=True,
                    color_scheme="dark" if name == "dark" else "light",
                    locale="uk-UA",
                    timezone_id="Europe/Kyiv",
                )
                page = context.new_page()
                page.set_default_timeout(5000)
                page.on("pageerror", lambda e, n=name: problems.append(f"{n}: page error: {e}"))
                page.on(
                    "console",
                    lambda m, n=name: (
                        problems.append(f"{n}: console {m.type}: {m.text}")
                        if m.type in ("error", "warning") and "status of 400" not in m.text
                        else None
                    ),
                )
                page.on(
                    "response",
                    lambda r, n=name: (
                        problems.append(f"{n}: HTTP {r.status} {r.url}")
                        if r.status > 400  # 400 is a mistake in the form, explained on screen
                        else None
                    ),
                )
                page.goto(app_url(app_port, theme))
                try:
                    walk(page, name)
                    forget_overpayment(page, name)
                    hide_old(page, name)
                    edit_category(page, name)
                    ask_model(page, name)
                    cash_wallet(page, name, lambda: servers.call(lambda: add_withdrawal(conn)))
                    receipt(page, name, rest)
                    same_receipts(page, name, lambda n: servers.call(lambda: look_alike(conn, n)))
                    what_is_new(page, name)
                    question(page, name)
                except Exception as exc:
                    page.screenshot(path=OUT / f"{name}-failed.png", full_page=True)
                    problems.append(f"{name}: {type(exc).__name__}: {exc}")
                context.close()
            browser.close()
    finally:
        queue.cancel()
        servers.call(conn.close)
        servers.stop()

    print(f"screenshots: {OUT}")
    for problem in problems:
        print("PROBLEM", problem)
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
