"""Ledger tests on synthetic data (invented people, funds, merchants, amounts)."""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass

import pytest

from kalyta.ledger import (
    AccountKind,
    AllocationPart,
    AllocationState,
    FundKind,
    LedgerError,
    add_manual_transaction,
    allocation_status,
    close_fund,
    create_account,
    create_category,
    create_fund,
    create_person,
    create_purchase,
    fund_balance,
    set_allocations,
    transfer_between_funds,
)

T0 = 1_900_000_000  # arbitrary point in time


@dataclass
class World:
    me: int
    sister: int
    neighbour: int
    card: int
    pocket: int
    bike: int
    personal: int


@pytest.fixture
def world(conn: sqlite3.Connection) -> World:
    me = create_person(conn, "Я", is_self=True)
    sister = create_person(conn, "Оксана")
    neighbour = create_person(conn, "Сусід Петро")
    card = create_account(conn, "Картка", AccountKind.BANK, external_id="acc-synthetic-1")
    return World(
        me=me,
        sister=sister,
        neighbour=neighbour,
        card=card,
        pocket=create_fund(conn, "Кишенькові", me, FundKind.ALLOWANCE),
        bike=create_fund(conn, "Ремонт велосипеда", sister, FundKind.TARGET),
        personal=create_fund(conn, "Особисті", me, FundKind.PERSONAL),
    )


def txn(conn: sqlite3.Connection, w: World, amount: int, description: str = "") -> int:
    return add_manual_transaction(conn, w.card, time=T0, amount=amount, description=description)


def allocations(conn: sqlite3.Connection, txn_id: int) -> list[tuple[int, int]]:
    rows = conn.execute(
        "SELECT amount, fund_id FROM allocation WHERE txn_id = ? ORDER BY id", (txn_id,)
    )
    return [(r["amount"], r["fund_id"]) for r in rows]


# --- sum invariant ---------------------------------------------------------


def test_balanced_split_is_stored(conn: sqlite3.Connection, world: World) -> None:
    income = txn(conn, world, 300_000, "Переказ від Оксани")
    set_allocations(
        conn,
        income,
        [AllocationPart(200_000, world.bike), AllocationPart(100_000, world.pocket)],
    )
    status = allocation_status(conn, income)
    assert status.state is AllocationState.BALANCED
    assert status.remaining == 0


def test_unbalanced_split_is_rejected_and_keeps_previous(
    conn: sqlite3.Connection, world: World
) -> None:
    spend = txn(conn, world, -15_000, "Кав'ярня Зерно")
    set_allocations(conn, spend, [AllocationPart(-15_000, world.pocket)])

    with pytest.raises(LedgerError, match="difference"):
        set_allocations(
            conn,
            spend,
            [AllocationPart(-10_000, world.pocket), AllocationPart(-4_000, world.personal)],
        )
    assert allocations(conn, spend) == [(-15_000, world.pocket)]


def test_sign_mismatch_is_rejected(conn: sqlite3.Connection, world: World) -> None:
    spend = txn(conn, world, -10_000)
    with pytest.raises(LedgerError, match="sign"):
        set_allocations(
            conn,
            spend,
            [AllocationPart(-20_000, world.pocket), AllocationPart(10_000, world.personal)],
        )


@pytest.mark.parametrize("bad", [0, 10.5, True, "100"])
def test_non_integer_or_zero_parts_are_rejected(
    conn: sqlite3.Connection, world: World, bad: object
) -> None:
    spend = txn(conn, world, -10_000)
    with pytest.raises(LedgerError):
        set_allocations(conn, spend, [AllocationPart(bad, world.pocket)])  # type: ignore[arg-type]


def test_zero_amount_transaction_cannot_be_allocated(
    conn: sqlite3.Connection, world: World
) -> None:
    zero = txn(conn, world, 0)
    with pytest.raises(LedgerError, match="zero-amount"):
        set_allocations(conn, zero, [AllocationPart(-1, world.pocket)])


def test_database_trigger_guards_sign_even_without_ledger(
    conn: sqlite3.Connection, world: World
) -> None:
    spend = txn(conn, world, -10_000)
    zero = txn(conn, world, 0)
    for txn_id, amount in [(spend, 10_000), (zero, -500), (zero, 500)]:
        with pytest.raises(sqlite3.IntegrityError, match="sign"):
            conn.execute(
                "INSERT INTO allocation (txn_id, amount, fund_id) VALUES (?, ?, ?)",
                (txn_id, amount, world.pocket),
            )


def test_empty_parts_clear_allocation(conn: sqlite3.Connection, world: World) -> None:
    spend = txn(conn, world, -5_000)
    set_allocations(conn, spend, [AllocationPart(-5_000, world.pocket)])
    set_allocations(conn, spend, [])
    assert allocation_status(conn, spend).state is AllocationState.UNALLOCATED


def test_amount_change_after_allocation_is_reported_unbalanced(
    conn: sqlite3.Connection, world: World
) -> None:
    # hold operation: the bank adjusted the amount later
    spend = txn(conn, world, -12_000)
    set_allocations(conn, spend, [AllocationPart(-12_000, world.pocket)])
    conn.execute("UPDATE txn SET amount = ? WHERE id = ?", (-12_350, spend))
    status = allocation_status(conn, spend)
    assert status.state is AllocationState.UNBALANCED
    assert status.remaining == -350


def test_foreign_currency_account_cannot_be_allocated_yet(
    conn: sqlite3.Connection, world: World
) -> None:
    eur = create_account(conn, "Картка EUR", AccountKind.BANK, currency_code=978)
    spend = add_manual_transaction(conn, eur, time=T0, amount=-2_500)
    with pytest.raises(LedgerError, match="cannot be allocated yet"):
        set_allocations(conn, spend, [AllocationPart(-2_500, world.pocket)])
    set_allocations(conn, spend, [])  # clearing is always allowed


def test_unknown_transaction_or_fund(conn: sqlite3.Connection, world: World) -> None:
    with pytest.raises(LedgerError, match="does not exist"):
        set_allocations(conn, 9999, [AllocationPart(-1, world.pocket)])
    spend = txn(conn, world, -100)
    with pytest.raises(LedgerError, match="does not exist"):
        set_allocations(conn, spend, [AllocationPart(-100, 9999)])


# --- funds ------------------------------------------------------------------


def test_target_fund_overspend_and_cover(conn: sqlite3.Connection, world: World) -> None:
    """A target fund overspent on delivery; the deficit is covered from pocket money."""
    income = txn(conn, world, 300_000, "Переказ від Оксани")
    set_allocations(
        conn,
        income,
        [AllocationPart(250_000, world.bike), AllocationPart(50_000, world.pocket)],
    )

    trip = create_purchase(conn, "Запчастини для велосипеда")
    parts_shop = txn(conn, world, -240_000, "Велодрім")
    set_allocations(
        conn, parts_shop, [AllocationPart(-240_000, world.bike, world.sister, purchase_id=trip)]
    )
    # one delivery payment for two parcels: one for the bike, one mine
    delivery = txn(conn, world, -30_000, "Служба доставки")
    set_allocations(
        conn,
        delivery,
        [
            AllocationPart(-18_000, world.bike, world.sister, purchase_id=trip),
            AllocationPart(-12_000, world.pocket, world.me, note="моя посилка"),
        ],
    )

    assert fund_balance(conn, world.bike) == -8_000
    transfer_between_funds(conn, world.pocket, world.bike, 8_000, time=T0, note="покрити мінус")
    assert fund_balance(conn, world.bike) == 0
    assert fund_balance(conn, world.pocket) == 50_000 - 12_000 - 8_000

    close_fund(conn, world.bike, at=T0)
    with pytest.raises(LedgerError, match="closed"):
        set_allocations(conn, delivery, [AllocationPart(-30_000, world.bike)])


def test_fund_with_balance_cannot_close(conn: sqlite3.Connection, world: World) -> None:
    income = txn(conn, world, 1_000)
    set_allocations(conn, income, [AllocationPart(1_000, world.bike)])
    with pytest.raises(LedgerError, match="non-zero"):
        close_fund(conn, world.bike, at=T0)


def test_open_fund_names_are_unique_but_reusable_after_close(
    conn: sqlite3.Connection, world: World
) -> None:
    with pytest.raises(LedgerError, match="already exists"):
        create_fund(conn, "  Ремонт велосипеда ", world.sister, FundKind.TARGET)
    close_fund(conn, world.bike, at=T0)
    create_fund(conn, "Ремонт велосипеда", world.sister, FundKind.TARGET)


@pytest.mark.parametrize("amount", [0, -100])
def test_transfer_amount_must_be_positive(
    conn: sqlite3.Connection, world: World, amount: int
) -> None:
    with pytest.raises(LedgerError, match="positive"):
        transfer_between_funds(conn, world.pocket, world.bike, amount, time=T0)


def test_transfer_to_self_is_rejected(conn: sqlite3.Connection, world: World) -> None:
    with pytest.raises(LedgerError, match="itself"):
        transfer_between_funds(conn, world.pocket, world.pocket, 100, time=T0)


# --- reference data and idempotency --------------------------------------------


def test_only_one_self_person(conn: sqlite3.Connection, world: World) -> None:
    with pytest.raises(sqlite3.IntegrityError):
        create_person(conn, "Ще один я", is_self=True)


def test_blank_names_are_rejected(conn: sqlite3.Connection) -> None:
    with pytest.raises(LedgerError):
        create_category(conn, "   ")


def test_bank_operation_id_is_unique(conn: sqlite3.Connection, world: World) -> None:
    insert = (
        "INSERT INTO txn (account_id, source, external_id, time, amount)"
        " VALUES (?, 'mono', 'op-synthetic-1', ?, -100)"
    )
    conn.execute(insert, (world.card, T0))
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(insert, (world.card, T0))


def test_manual_transaction_cannot_carry_bank_id(conn: sqlite3.Connection, world: World) -> None:
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            "INSERT INTO txn (account_id, source, external_id, time, amount)"
            " VALUES (?, 'manual', 'x', ?, -100)",
            (world.card, T0),
        )
