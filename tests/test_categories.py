"""Categories, learned rules, cancelled holds, the optional deduction, and reports."""

from __future__ import annotations

import asyncio
import sqlite3
from pathlib import Path

import pytest

from kalyta import categories as cat
from kalyta import cli, deduction
from kalyta.bot import logic
from kalyta.bot.app import BotContext, build_dispatcher
from kalyta.bot.parse import ParseError, parse_allocation
from kalyta.categories import find_category, suggest_category
from kalyta.ledger import AllocationState, LedgerError, allocation_status, create_person
from kalyta.sync import cancel_vanished_holds
from kalyta.transfers import process_own_transfers
from tests.bot_helpers import OWNER, T0, FakeBot, op, update


def category_of(conn: sqlite3.Connection, txn_id: int) -> list[str | None]:
    return [
        r[0]
        for r in conn.execute(
            "SELECT c.name FROM allocation al LEFT JOIN category c ON c.id = al.category_id"
            " WHERE al.txn_id = ? ORDER BY al.id",
            (txn_id,),
        )
    ]


def parts_of(conn: sqlite3.Connection, txn_id: int) -> int:
    return int(
        conn.execute("SELECT count(*) FROM allocation WHERE txn_id = ?", (txn_id,)).fetchone()[0]
    )


# --- suggestion and learning -------------------------------------------------


def test_mcc_suggests_and_one_tap_applies(conn: sqlite3.Connection, w: dict[str, int]) -> None:
    t = op(conn, w["card"], "c1", T0, -11_350, mcc=5411, description="Магазин Колосок")
    view = logic.load_txn(conn, t)
    assert view is not None
    assert "🏷 Продукти" in logic.render(view)
    logic.allocate_whole(conn, t, w["personal"])
    assert category_of(conn, t) == ["Продукти"]
    view = logic.load_txn(conn, t)
    assert view is not None
    assert "Особисті 113,50 ₴ · Продукти" in logic.render(view)


def test_hashtags_and_their_errors(conn: sqlite3.Connection, w: dict[str, int]) -> None:
    t = op(conn, w["card"], "c1", T0, -20_000, mcc=5411)
    logic.allocate_text(conn, t, parse_allocation("тітка 150 хліб #продукти, я #каф"))
    assert category_of(conn, t) == ["Продукти", "Кафе"]  # prefix match

    other = op(conn, w["card"], "c2", T0 + 1, -1_000)
    with pytest.raises(logic.UnknownNameError) as unknown:
        logic.allocate_text(conn, other, parse_allocation("я #кава_вдома"))
    assert unknown.value.kind == "category"
    with pytest.raises(ParseError, match="категорія доходів"):
        logic.allocate_text(conn, other, parse_allocation("я #робота"))
    assert allocation_status(conn, other).state is AllocationState.UNALLOCATED


def test_tag_only_reply_recategorizes_and_is_learned(
    conn: sqlite3.Connection, w: dict[str, int]
) -> None:
    first = op(conn, w["card"], "c1", T0, -5_000, mcc=5411, description="Кав'ярня Ранок")
    logic.allocate_text(conn, first, parse_allocation("тітка 20, я"))
    assert category_of(conn, first) == ["Продукти", "Продукти"]  # from the MCC
    logic.allocate_text(conn, first, parse_allocation("#кафе"))
    assert category_of(conn, first) == ["Кафе", "Кафе"]  # split kept, category changed
    assert parts_of(conn, first) == 2

    again = op(conn, w["card"], "c2", T0 + 99, -4_000, mcc=5411, description="Кав'ярня  Ранок")
    assert suggest_category(conn, again) == find_category(conn, "Кафе").id  # beats the MCC


def test_jar_income_is_learned_per_jar_and_own_transfers_have_none(
    conn: sqlite3.Connection, w: dict[str, int]
) -> None:
    gift = op(conn, w["save"], "j1", T0, 5_000, mcc=4829, description="Від: Глядач Перший")
    logic.allocate_text(conn, gift, parse_allocation("особисті #донати"))
    newcomer = op(conn, w["save"], "j2", T0 + 50, 2_000, mcc=4829, description="Від: Хтось Новий")
    assert suggest_category(conn, newcomer) == find_category(conn, "Донати").id

    out = op(conn, w["card"], "c1", T0 + 100, -1_000, mcc=4829)
    op(conn, w["save"], "j3", T0 + 101, 1_000, mcc=4829)
    process_own_transfers(conn)
    assert suggest_category(conn, out) is None


# --- cancelled holds ---------------------------------------------------------


def test_vanished_hold_is_cancelled_and_comes_back_if_seen_again(
    conn: sqlite3.Connection, w: dict[str, int]
) -> None:
    kept = op(conn, w["card"], "c1", T0, -1_000, hold=True)
    gone = op(conn, w["card"], "c2", T0 + 10, -96_000, hold=True, description="Магазин Ламп")
    logic.allocate_whole(conn, gone, w["personal"])
    logic.mark_notified(conn, gone, at=T0)

    assert cancel_vanished_holds(conn, w["card"], {"c1"}, T0, T0 + 100) == 1
    assert allocation_status(conn, gone).state is AllocationState.CANCELLED
    assert parts_of(conn, gone) == 0
    assert gone not in logic.todo(conn)[0] and kept in logic.todo(conn)[0]
    assert gone in logic.due_notifications(conn, now=T0 + 10**6)  # told again, as cancelled
    view = logic.load_txn(conn, gone)
    assert view is not None
    assert "❌" in logic.render(view)
    with pytest.raises(LedgerError):
        logic.allocate_whole(conn, gone, w["personal"])

    op(conn, w["card"], "c2", T0 + 10, -96_000, hold=False, description="Магазин Ламп")
    assert allocation_status(conn, gone).state is AllocationState.UNALLOCATED


def test_holds_outside_the_window_or_settled_stay(
    conn: sqlite3.Connection, w: dict[str, int]
) -> None:
    early = op(conn, w["card"], "c1", T0 - 500, -1_000, hold=True)
    settled = op(conn, w["card"], "c2", T0 + 5, -1_000, hold=False)
    assert cancel_vanished_holds(conn, w["card"], set(), T0, T0 + 100) == 0
    for t in (early, settled):
        assert allocation_status(conn, t).state is AllocationState.UNALLOCATED


# --- deduction ---------------------------------------------------------------


def test_deduction_counts_only_my_counted_income(
    conn: sqlite3.Connection, w: dict[str, int]
) -> None:
    assert deduction.status(conn) is None  # off by default
    deduction.enable(conn, "Десятина", deduction.parse_percent("10"), since=T0)

    work = op(conn, w["card"], "c1", T0, 100_000, mcc=4829, description="ТОВ Синтетика")
    logic.allocate_text(conn, work, parse_allocation("особисті #робота"))
    exchange = op(conn, w["card"], "c2", T0 + 1, 30_000, mcc=4829, description="Термінал")
    logic.allocate_text(conn, exchange, parse_allocation("особисті #обмін"))
    create_person(conn, "Мама")
    held = op(conn, w["card"], "c3", T0 + 2, 20_000, mcc=4829, description="Від: Мама")
    logic.allocate_text(conn, held, parse_allocation("мама #подаровані"))  # her money
    loose = op(conn, w["card"], "c4", T0 + 3, 5_000, mcc=4829, description="Від: Хтось")
    logic.allocate_whole(conn, loose, w["personal"])
    paid = op(conn, w["card"], "c5", T0 + 4, -3_000, mcc=4829, description="Фонд Синтетичний")
    logic.allocate_text(conn, paid, parse_allocation("я #десятина"))

    st = deduction.status(conn)
    assert st is not None
    assert (st.income, st.accrued, st.paid, st.due, st.uncategorized) == (
        100_000,
        10_000,
        3_000,
        7_000,
        1,
    )
    report = logic.deduction_report(conn)
    assert "До сплати: 70,00 ₴" in report and "без категорії: 1" in report

    deduction.disable(conn)
    assert deduction.status(conn) is None
    assert "вимкнене" in logic.deduction_report(conn)


@pytest.mark.parametrize("bad", ["0", "abc", "101", "1,234"])
def test_deduction_percent_is_checked(bad: str) -> None:
    with pytest.raises(LedgerError):
        deduction.parse_percent(bad)


# --- reports -----------------------------------------------------------------


def test_month_find_and_history(conn: sqlite3.Connection, w: dict[str, int]) -> None:
    start, _ = logic.month_bounds(2030, 3)
    shop = op(conn, w["card"], "c1", start + 3600, -11_350, mcc=5411, description="Магазин Колосок")
    logic.allocate_text(conn, shop, parse_allocation("тітка 13,50 лампочка, я"))
    pay = op(conn, w["card"], "c2", start + 7200, 50_000, mcc=4829, description="ТОВ Синтетика")
    logic.allocate_text(conn, pay, parse_allocation("особисті #робота"))
    op(conn, w["card"], "c3", start - 10, -999)  # previous month

    report = logic.month_report(conn, 2030, 3)
    assert "Березень 2030" in report
    assert "Витрати: 100,00 ₴" in report and "Продукти: 100,00 ₴" in report
    assert "Доходи: 500,00 ₴" in report and "Робота: 500,00 ₴" in report
    assert "з чужих грошей і розрахунків: 13,50 ₴" in report

    assert "Магазин Колосок" in logic.find_report(conn, "ЛАМПОЧ")
    assert "Нічого не знайшов" in logic.find_report(conn, "телескоп")

    history = logic.settlement_history(conn, w["aunt"])
    assert "−13,50 ₴ Магазин Колосок (лампочка) → −13,50 ₴" in history
    assert "винні вам" in history


@pytest.mark.parametrize(
    ("text", "expected"),
    [("", (2030, 3)), ("2029-12", (2029, 12)), ("12.2029", (2029, 12)), ("2", (2030, 2)),
     ("11", (2029, 11))],
)  # fmt: skip
def test_parse_month(text: str, expected: tuple[int, int]) -> None:
    now, _ = logic.month_bounds(2030, 3)
    assert logic.parse_month(text, now=now + 100) == expected


# --- through aiogram and the CLI ---------------------------------------------


def test_unknown_hashtag_offers_a_new_category(conn: sqlite3.Connection, w: dict[str, int]) -> None:
    shop = op(conn, w["card"], "c0", T0 - 5, -500, description="Магазин Колосок")
    logic.allocate_whole(conn, shop, w["personal"])
    t = op(conn, w["card"], "c1", T0, -1_000)
    logic.remember_message(conn, OWNER, 700, t)
    bot = FakeBot()
    ctx = BotContext(conn, OWNER)

    async def go() -> None:
        dp = build_dispatcher(ctx)
        await dp.feed_update(bot, update(1, text="я #кава_вдома", reply_to=700))
        (key,) = ctx.pending
        await dp.feed_update(bot, update(2, data=f"p:{key}", message_id=950))
        for n, command in enumerate(("/month", "/find колосок", "/categories", "/tithe"), 3):
            await dp.feed_update(bot, update(n, text=command))

    asyncio.run(go())
    assert category_of(conn, t) == ["Кава вдома"]
    texts = [text for _, text in bot.calls]
    assert any("Немає категорії" in t for t in texts)
    assert any("Магазин Колосок" in t and "Знайдено" in t for t in texts)  # /find
    assert any("#Кава_вдома" in t for t in texts)  # /categories
    assert any("вимкнене" in t for t in texts)  # /tithe while off


def test_cli_deduction_and_categories(
    db_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("KALYTA_DB", str(db_path))
    assert cli.main(["migrate"]) == 0
    conn = sqlite3.connect(db_path)
    conn.execute("INSERT INTO person (name, is_self) VALUES ('Я', 1)")
    conn.commit()
    conn.close()
    assert cli.main(["deduction", "on", "--name", "Пожертви", "--percent", "2,5"]) == 0
    assert "Пожертви 2.5%" in capsys.readouterr().out
    assert cli.main(["categories", "Кешбек", "--counted"]) == 0
    assert cli.main(["categories", "Кафе", "--rename", "Кафе й ресторани"]) == 0
    assert cli.main(["categories"]) == 0
    listing = capsys.readouterr().out
    assert "Кафе й ресторани" in listing and "Пожертви" in listing
    with pytest.raises(SystemExit):
        cli.main(["categories", "Кафе", "--counted"])  # an expense cannot count
    assert cli.main(["deduction", "off"]) == 0


def test_rename_merge_delete(conn: sqlite3.Connection, w: dict[str, int]) -> None:
    def named(name: str) -> int:
        return next(c.id for c in cat.categories(conn) if c.name == name)

    txn = op(conn, w["card"], "r1", T0, -10_000, description="Крамниця")
    logic.allocate_text(conn, txn, parse_allocation("я #кафе"))
    cafe, food, work = named("Кафе"), named("Продукти"), named("Робота")
    with pytest.raises(cat.CategoryExistsError):
        cat.rename_category(conn, cafe, "продукти")
    cat.rename_category(conn, cafe, "кафе")  # only the case
    for bad in (cafe, work):
        with pytest.raises(LedgerError):
            cat.merge_category(conn, cafe, bad)
    cat.merge_category(conn, cafe, food)
    assert cat.usage(conn) == {food: 1} and cat.get_category(conn, cafe) is None
    again = op(conn, w["card"], "r2", T0 + 1, -10_000, description="Крамниця")
    assert cat.suggest_category(conn, again) == food  # what was learned moved along
    cat.delete_category(conn, food)
    assert cat.usage(conn) == {}
    assert allocation_status(conn, txn).state is AllocationState.BALANCED

    own = deduction.enable(conn, "Десятина", 1_000, since=T0)
    for gone in (
        lambda: cat.delete_category(conn, own),
        lambda: cat.merge_category(conn, own, named("Дім")),
    ):
        with pytest.raises(LedgerError):
            gone()
    cat.rename_category(conn, own, "Внесок")
    cfg = deduction.config(conn)
    assert cfg is not None and cfg.name == "Внесок"
