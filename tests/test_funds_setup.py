"""Jar funds, automatic allocation of own transfers and opening balances."""

from __future__ import annotations

import sqlite3

import pytest

from kalyta.ledger import (
    FundKind,
    LedgerError,
    create_fund,
    create_person,
    ensure_self_person,
    fund_balance,
    personal_fund,
    set_account_fund,
)
from kalyta.mono import StatementItem
from kalyta.mono.models import MonoAccount, MonoJar
from kalyta.sync import (
    link_accounts,
    refresh_opening_balance,
    snapshot_opening_balances,
    upsert_statement_item,
)
from kalyta.transfers import process_own_transfers
from tests.mono_fakes import account, item, jar

T0 = 1_900_000_000


@pytest.fixture
def setup(conn: sqlite3.Connection) -> dict[str, int]:
    linked = link_accounts(
        conn,
        [
            MonoAccount.from_json(account("card")),
            MonoJar.from_json(jar("j-save", "Відпустка")),
            MonoJar.from_json(jar("j-subs", "Підписки")),
            MonoJar.from_json(jar("j-class", "Клас")),
        ],
    )
    names = ["card", "save", "subs", "class"]
    ids = {k: link.local_id for k, link in zip(names, linked, strict=True)}
    me = ensure_self_person(conn, "Я")
    personal = personal_fund(conn)
    set_account_fund(conn, ids["card"], personal)
    savings = create_fund(conn, "Відпустка", me, FundKind.SAVINGS)
    subs = create_fund(conn, "Підписки", me, FundKind.TARGET)
    klass = create_fund(conn, "Клас", create_person(conn, "Клас"), FundKind.EXTERNAL)
    set_account_fund(conn, ids["save"], savings)
    set_account_fund(conn, ids["subs"], subs)
    set_account_fund(conn, ids["class"], klass)
    ids.update(personal=personal, savings_fund=savings, subs_fund=subs, class_fund=klass)
    return ids


def op(
    conn: sqlite3.Connection, account_id: int, op_id: str, t: int, amount: int, balance: int = 0
) -> int:
    upsert_statement_item(
        conn, account_id, StatementItem.from_json(item(op_id, t, amount, balance=balance))
    )
    return conn.execute("SELECT id FROM txn WHERE external_id = ?", (op_id,)).fetchone()[0]


def alloc(conn: sqlite3.Connection, txn_id: int) -> list[tuple[int, int]]:
    return [
        (r[0], r[1])
        for r in conn.execute("SELECT amount, fund_id FROM allocation WHERE txn_id = ?", (txn_id,))
    ]


def test_round_up_into_savings_moves_money_between_funds(
    conn: sqlite3.Connection, setup: dict[str, int]
) -> None:
    c = op(conn, setup["card"], "c1", T0, -440)
    j = op(conn, setup["save"], "j1", T0 + 2, 440)
    assert process_own_transfers(conn) == (1, 1)
    assert alloc(conn, c) == [(-440, setup["personal"])]
    assert alloc(conn, j) == [(440, setup["savings_fund"])]
    assert fund_balance(conn, setup["savings_fund"]) == 440
    assert fund_balance(conn, setup["personal"]) == -440


def test_withdrawal_from_target_jar_stays_in_fund(
    conn: sqlite3.Connection, setup: dict[str, int]
) -> None:
    j = op(conn, setup["subs"], "j1", T0, -20_000)
    c = op(conn, setup["card"], "c1", T0 + 1, 20_000)
    process_own_transfers(conn)
    assert alloc(conn, j) == [(-20_000, setup["subs_fund"])]
    assert alloc(conn, c) == [(20_000, setup["subs_fund"])]
    assert fund_balance(conn, setup["subs_fund"]) == 0  # moved, not spent


def test_savings_withdrawal_and_external_deposit_wait_for_the_owner(
    conn: sqlite3.Connection, setup: dict[str, int]
) -> None:
    op(conn, setup["save"], "j1", T0, -5_000)
    op(conn, setup["card"], "c1", T0 + 1, 5_000)
    op(conn, setup["card"], "c2", T0 + 500, -3_000)
    op(conn, setup["class"], "j2", T0 + 501, 3_000)
    assert process_own_transfers(conn) == (2, 0)
    assert conn.execute("SELECT count(*) FROM allocation").fetchone()[0] == 0


def test_existing_allocations_are_never_overwritten(
    conn: sqlite3.Connection, setup: dict[str, int]
) -> None:
    from kalyta.ledger import AllocationPart, set_allocations

    c = op(conn, setup["card"], "c1", T0, -440)
    set_allocations(conn, c, [AllocationPart(-440, setup["subs_fund"])])  # owner's choice
    op(conn, setup["save"], "j1", T0 + 1, 440)
    assert process_own_transfers(conn) == (1, 0)
    assert alloc(conn, c) == [(-440, setup["subs_fund"])]


def test_foreign_currency_account_cannot_get_a_fund(conn: sqlite3.Connection) -> None:
    eur = link_accounts(conn, [MonoAccount.from_json(account("eur", currency=978))])[0].local_id
    ensure_self_person(conn, "Я")
    with pytest.raises(LedgerError, match="978"):
        set_account_fund(conn, eur, personal_fund(conn))


def test_opening_balance_from_statement_with_same_second_groups(
    conn: sqlite3.Connection, setup: dict[str, int]
) -> None:
    card = setup["card"]
    # opening 1000.00; a purchase and its round-up booked in the same second
    op(conn, card, "a", T0, -15_600, balance=84_400)
    op(conn, card, "b", T0 + 50, -44_000, balance=40_400)
    op(conn, card, "c", T0 + 50, -400, balance=40_000)  # same second: order unknown
    op(conn, card, "d", T0 + 90, 5_000, balance=45_000)
    assert refresh_opening_balance(conn, card) == 0
    row = conn.execute(
        "SELECT at, amount, source FROM opening_balance WHERE account_id = ?", (card,)
    )
    assert tuple(row.fetchone()) == (T0 - 1, 100_000, "statement")
    assert fund_balance(conn, setup["personal"]) == 100_000  # opening counts toward the home fund


def test_balance_gap_is_reported(conn: sqlite3.Connection, setup: dict[str, int]) -> None:
    card = setup["card"]
    op(conn, card, "a", T0, -1_000, balance=9_000)
    op(conn, card, "b", T0 + 10, -1_000, balance=8_000)
    # an operation of -500 is missing here
    op(conn, card, "c", T0 + 30, -1_000, balance=6_500)
    op(conn, card, "d", T0 + 40, -1_000, balance=5_500)
    op(conn, card, "e", T0 + 50, -1_000, balance=4_500)
    assert refresh_opening_balance(conn, card) == 2  # majority says opening = 10_000


def test_snapshot_for_accounts_without_operations(
    conn: sqlite3.Connection, setup: dict[str, int]
) -> None:
    linked = link_accounts(conn, [MonoJar.from_json(jar("j-class", "Клас"))])
    snapshot_opening_balances(conn, linked, now=T0)
    assert fund_balance(conn, setup["class_fund"]) == 50_000  # jar() balance

    # the first real operation replaces the snapshot with the statement-derived value
    op(conn, setup["class"], "j1", T0 + 100, 1_000, balance=51_000)
    refresh_opening_balance(conn, setup["class"])
    snapshot_opening_balances(conn, linked, now=T0 + 200)  # must not override it
    row = conn.execute(
        "SELECT amount, source FROM opening_balance WHERE account_id = ?", (setup["class"],)
    ).fetchone()
    assert tuple(row) == (50_000, "statement")
