"""The cash wallet: entries, withdrawals and deposits, counting, and its API and bot side."""

from __future__ import annotations

import sqlite3
from datetime import datetime

import pytest
from aiohttp.test_utils import TestClient

from kalyta import db, deduction, wallet
from kalyta.bot import logic
from kalyta.bot.app import keyboard
from kalyta.bot.parse import ParseError, parse_allocation
from kalyta.ledger import (
    AllocationState,
    LedgerError,
    allocation_status,
    fund_balance,
)
from kalyta.sync import cancel_vanished_holds
from kalyta.transfers import process_own_transfers
from tests.bot_helpers import T0, allocations, op, run_updates, update
from tests.test_webapp import NOW, get, post, run

ATM = 6011


def balance(conn: sqlite3.Connection) -> int:
    found = wallet.wallet(conn)
    assert found is not None
    return found.balance


def month_sums(conn: sqlite3.Connection) -> tuple[int, int]:
    today = datetime.fromtimestamp(T0, logic.LOCAL_TZ)
    totals = logic.month_totals(conn, today.year, today.month)
    return sum(c.total for c in totals.expense), sum(c.total for c in totals.income)


def test_withdrawal_is_a_transfer_and_cash_spending_is_spending(
    conn: sqlite3.Connection, w: dict[str, int]
) -> None:
    deduction.enable(conn, "Десятина", 1_000, since=T0 - 100)
    before = fund_balance(conn, w["personal"])
    wallet.open_wallet(conn, 35_000, now=T0)
    assert fund_balance(conn, w["personal"]) == before + 35_000
    taken = op(conn, w["card"], "a1", T0 + 10, -100_000, mcc=ATM)
    wallet.link(conn, taken)
    assert balance(conn) == 135_000
    assert fund_balance(conn, w["personal"]) == before + 35_000  # moved, not spent
    assert month_sums(conn) == (0, 0)

    coffee = wallet.add_entry(conn, -12_000, "кава", time=T0 + 20)
    assert coffee in logic.todo(conn, now=T0 + 30)[0]
    logic.allocate_text(conn, coffee, parse_allocation("я #кафе"))
    earned = wallet.add_entry(conn, 50_000, "ремонт", time=T0 + 21)
    logic.allocate_text(conn, earned, parse_allocation("я #робота"))
    assert (balance(conn), month_sums(conn)) == (173_000, (12_000, 50_000))
    # Earned cash counts when it comes; putting it on the card does not count again.
    put = op(conn, w["card"], "a2", T0 + 40, 50_000, mcc=4829)
    wallet.link(conn, put)
    status = deduction.status(conn)
    assert status is not None and status.income == 50_000 and status.uncategorized == 0
    assert (balance(conn), month_sums(conn)) == (123_000, (12_000, 50_000))
    assert fund_balance(conn, w["personal"]) == before + 35_000 - 12_000 + 50_000
    assert logic.todo(conn, now=T0 + 50) == ([], 0)


def test_taking_back(conn: sqlite3.Connection, w: dict[str, int]) -> None:
    wallet.open_wallet(conn, 0, now=T0)
    taken = op(conn, w["card"], "a1", T0 + 10, -100_000, mcc=ATM)
    for side in (0, 1):  # from the card's side, then from the wallet's
        cash = wallet.link(conn, taken)
        with pytest.raises(LedgerError):
            wallet.link(conn, taken)
        assert wallet.remove(conn, (taken, cash)[side]) == taken
        assert balance(conn) == 0
        assert allocation_status(conn, taken).state is AllocationState.UNALLOCATED
    entry = wallet.add_entry(conn, -500, "", time=T0 + 11)
    with pytest.raises(LedgerError):
        wallet.close_wallet(conn)
    assert wallet.remove(conn, entry) is None
    with pytest.raises(LedgerError):
        wallet.remove(conn, taken)  # an ordinary bank operation is never deleted
    wallet.close_wallet(conn)
    assert wallet.wallet(conn) is None
    wallet.open_wallet(conn, 100, now=T0)  # and again


def test_only_what_came_after_opening(conn: sqlite3.Connection, w: dict[str, int]) -> None:
    before = op(conn, w["card"], "a0", T0 - 10, -100_000, mcc=ATM)
    assert wallet.role(conn, before) == (None, False)  # no wallet yet
    wallet.open_wallet(conn, 100_000, now=T0)
    with pytest.raises(LedgerError):
        wallet.link(conn, before)  # already in the counted sum
    with pytest.raises(wallet.BeforeWalletError):
        wallet.add_entry(conn, -100, "x", time=T0 - 1)
    for account in ("save", "eur"):
        other = op(conn, w[account], f"o-{account}", T0 + 10, -100, mcc=ATM)
        assert wallet.role(conn, other)[0] is None


def test_the_wallet_follows_the_bank(conn: sqlite3.Connection, w: dict[str, int]) -> None:
    wallet.open_wallet(conn, 0, now=T0)
    taken = op(conn, w["card"], "a1", T0 + 10, -100_000, mcc=ATM, hold=True)
    cash = wallet.link(conn, taken)
    op(conn, w["card"], "a1", T0 + 10, -101_000, mcc=ATM, hold=True)
    process_own_transfers(conn)
    assert balance(conn) == 101_000
    assert [a[0] for a in allocations(conn, taken) + allocations(conn, cash)] == [-101_000, 101_000]
    cancel_vanished_holds(conn, w["card"], set(), T0, T0 + 100)
    process_own_transfers(conn)
    assert balance(conn) == 0
    assert allocation_status(conn, taken).state is AllocationState.CANCELLED


def test_an_entry_is_not_taken_for_the_card_side_of_a_jar(
    conn: sqlite3.Connection, w: dict[str, int]
) -> None:
    wallet.open_wallet(conn, 10_000, now=T0)
    wallet.add_entry(conn, -700, "ринок", time=T0 + 10)
    op(conn, w["save"], "j1", T0 + 11, 700)
    assert process_own_transfers(conn) == (0, 0)


def test_wallet_in_the_app(conn: sqlite3.Connection, w: dict[str, int]) -> None:
    async def scenario(client: TestClient) -> None:
        assert (await get(client, "/api/wallet")) == {"on": False}
        assert (await get(client, "/api/overview"))["cash"] is None
        await post(client, "/api/wallet", {"spent": "5"}, status=400)
        await post(client, "/api/wallet", {"open": "багато"}, status=400)
        assert await post(client, "/api/wallet", {"open": "1 350,50"}) == {"txn": None}
        await post(client, "/api/wallet", {"open": "1"}, status=400)
        assert (await get(client, "/api/overview"))["cash"] == 135_050

        today = datetime.fromtimestamp(NOW, logic.LOCAL_TZ).strftime("%Y-%m-%d")
        body = {"spent": "50,50", "what": " кава  з собою ", "date": today}
        entry = (await post(client, "/api/wallet", body))["txn"]
        data = await get(client, f"/api/txns/{entry}")
        assert data["cash"]["role"] == "entry"
        assert (data["txn"]["description"], data["txn"]["amount"]) == ("кава з собою", -5_050)
        for wrong in ({"spent": "0"}, {"spent": "-5"}, {**body, "date": "2029-01-01"}):
            await post(client, "/api/wallet", wrong, status=400)

        assert await post(client, "/api/wallet", {"count": "1300"}) == {"txn": None}
        found = (await post(client, "/api/wallet", {"count": "1250"}))["txn"]
        assert (await get(client, f"/api/txns/{found}"))["txn"]["amount"] == -5_000
        assert (await get(client, "/api/wallet"))["balance"] == 125_000

        card = op(conn, w["card"], "a1", NOW + 5, -20_000, mcc=ATM)
        assert (await get(client, f"/api/txns/{card}"))["cash"] == {
            "role": "can_link",
            "sure": True,
        }
        assert await post(client, f"/api/txns/{card}/cash", {"on": True}) == {"txn": card}
        shown = await get(client, "/api/wallet")
        assert (shown["balance"], shown["total"]) == (145_000, 3)
        cash = shown["items"][0]["id"]
        # The list of operations has the withdrawal once; its other half leads there.
        listed = [t["id"] for t in (await get(client, "/api/txns"))["items"]]
        assert card in listed and cash not in listed
        assert (await get(client, f"/api/txns/{cash}/around"))["focus"] == card
        assert (await get(client, f"/api/txns/{cash}"))["cash"]["role"] == "linked"
        await post(client, f"/api/txns/{card}/cash", {"on": True}, status=400)
        assert await post(client, f"/api/txns/{cash}/cash", {"on": False}) == {"txn": card}
        assert await post(client, f"/api/txns/{found}/cash", {"on": False}) == {"txn": None}
        await get(client, f"/api/txns/{found}", status=404)
        await post(client, "/api/wallet", {"close": True}, status=400)
        assert (await get(client, "/api/wallet"))["balance"] == 130_000

    run(conn, scenario)


def test_an_entry_of_an_earlier_day(conn: sqlite3.Connection, w: dict[str, int]) -> None:
    wallet.open_wallet(conn, 10_000, now=T0)  # 17 March, evening
    now = T0 + 3 * 86_400
    opened = datetime.fromtimestamp(T0, logic.LOCAL_TZ).date()

    def time_of(txn_id: int) -> int:
        return conn.execute("SELECT time FROM txn WHERE id = ?", (txn_id,)).fetchone()[0]

    same = logic.cash_entry_on(conn, -100, "a", opened, now=now)
    assert time_of(same) == T0
    later = logic.cash_entry_on(conn, -100, "b", opened.replace(day=opened.day + 1), now=now)
    assert datetime.fromtimestamp(time_of(later), logic.LOCAL_TZ).hour == 12
    with pytest.raises(ParseError, match="початковій"):
        logic.cash_entry_on(conn, -100, "c", opened.replace(day=opened.day - 1), now=now)


def test_wallet_in_the_bot(conn: sqlite3.Connection, w: dict[str, int]) -> None:
    bot = run_updates(conn, 100_000_001, update(1, text="/cash 120 кава"))
    assert "вимкнений" in bot.calls[-1][1]
    wallet.open_wallet(conn, 100_000, now=T0 - 10**9)  # entries are written at the real time
    bot = run_updates(
        conn,
        100_000_001,
        update(1, text="/cash 120 кава"),
        update(2, text="/cash +500 за роботу"),
        update(3, text="/cash кава"),
        update(4, text="/cash"),
    )
    texts = [text for _, text in bot.calls]
    assert "кава" in texts[0] and "за роботу" in texts[1] and "Формат" in texts[2]
    assert "1 380,00" in texts[3]

    card = op(conn, w["card"], "a1", T0, -20_000, mcc=ATM)
    shop = op(conn, w["card"], "a2", T0, -20_000)
    assert keyboard(conn, card).inline_keyboard[0][0].callback_data == f"w:{card}"
    assert keyboard(conn, shop).inline_keyboard[0][0].callback_data != f"w:{shop}"
    run_updates(conn, 100_000_001, update(5, data=f"w:{card}"))
    assert balance(conn) == 158_000


def test_migration_keeps_opening_balances(db_path: object) -> None:
    conn = db.connect(db_path)  # type: ignore[arg-type]
    try:
        bundled = db.bundled_migrations()
        db.migrate(conn, bundled[:12])
        conn.execute("INSERT INTO person (name, is_self) VALUES ('Я', 1)")
        conn.execute("INSERT INTO fund (name, owner_id, kind) VALUES ('Особисті', 1, 'personal')")
        conn.execute(
            "INSERT INTO account (kind, external_id, name, fund_id) VALUES ('bank', 'x', 'К', 1)"
        )
        conn.execute("INSERT INTO opening_balance VALUES (1, 5, 700, 'statement', 6)")
        db.migrate(conn)
        rows = [tuple(r) for r in conn.execute("SELECT * FROM opening_balance")]
        assert rows == [(1, 5, 700, "statement", 6)]
        assert fund_balance(conn, 1) == 700
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
    finally:
        conn.close()
