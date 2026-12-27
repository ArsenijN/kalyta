"""Card <-> jar pairing on synthetic operations."""

from __future__ import annotations

import sqlite3

import pytest

from kalyta.mono import StatementItem
from kalyta.mono.models import MonoAccount, MonoJar
from kalyta.sync import link_accounts, upsert_statement_item
from kalyta.transfers import MATCH_WINDOW, automatic_top_ups, link_own_transfers
from tests.mono_fakes import account, item, jar

T0 = 1_900_000_000


@pytest.fixture
def ids(conn: sqlite3.Connection) -> dict[str, int]:
    linked = link_accounts(
        conn,
        [
            MonoAccount.from_json(account("card")),
            MonoJar.from_json(jar("jar-a", "Відпустка")),
            MonoJar.from_json(jar("jar-b", "Ремонт")),
        ],
    )
    return {"card": linked[0].local_id, "a": linked[1].local_id, "b": linked[2].local_id}


def op(
    conn: sqlite3.Connection, account_id: int, op_id: str, time: int, amount: int, **extra: str
) -> int:
    data = item(op_id, time, amount, **extra)
    upsert_statement_item(conn, account_id, StatementItem.from_json(data))
    return conn.execute("SELECT id FROM txn WHERE external_id = ?", (op_id,)).fetchone()[0]


def links(conn: sqlite3.Connection) -> set[tuple[int, int]]:
    return {(r[0], r[1]) for r in conn.execute("SELECT out_txn_id, in_txn_id FROM txn_link")}


def test_round_up_pairs_with_small_offset(conn: sqlite3.Connection, ids: dict[str, int]) -> None:
    card = op(conn, ids["card"], "c1", T0, -440)
    into = op(conn, ids["a"], "j1", T0 + 2, 440)
    purchase = op(conn, ids["card"], "c0", T0 - 2, -44_000)  # the purchase itself stays out
    assert link_own_transfers(conn) == 1
    assert links(conn) == {(card, into)}
    assert link_own_transfers(conn) == 0  # idempotent
    assert purchase not in {x for pair in links(conn) for x in pair}


def test_withdrawal_from_jar_links_the_other_way(
    conn: sqlite3.Connection, ids: dict[str, int]
) -> None:
    out_of_jar = op(conn, ids["a"], "j1", T0, -50_000)
    onto_card = op(conn, ids["card"], "c1", T0 + 1, 50_000)
    link_own_transfers(conn)
    assert links(conn) == {(out_of_jar, onto_card)}


def test_nearest_partner_wins(conn: sqlite3.Connection, ids: dict[str, int]) -> None:
    near = op(conn, ids["card"], "c1", T0 + 3, -500)
    op(conn, ids["card"], "c2", T0 + 40, -500)
    into = op(conn, ids["a"], "j1", T0, 500)
    link_own_transfers(conn)
    assert links(conn) == {(near, into)}


def test_ambiguous_pairs_are_left_alone(conn: sqlite3.Connection, ids: dict[str, int]) -> None:
    # same amount into two jars at the same moment: which card line is which is unknowable
    op(conn, ids["card"], "c1", T0, -1_000)
    op(conn, ids["card"], "c2", T0, -1_000)
    op(conn, ids["a"], "ja", T0 + 1, 1_000)
    op(conn, ids["b"], "jb", T0 + 1, 1_000)
    assert link_own_transfers(conn) == 0


def test_each_jar_operation_takes_its_own_nearest(
    conn: sqlite3.Connection, ids: dict[str, int]
) -> None:
    c1 = op(conn, ids["card"], "c1", T0, -700)
    c2 = op(conn, ids["card"], "c2", T0 + 10, -700)
    j1 = op(conn, ids["a"], "j1", T0 + 1, 700)  # nearest to c1 only
    j2 = op(conn, ids["b"], "j2", T0 + 6, 700)  # nearer to c2 (4 s) than to c1 (6 s)
    assert link_own_transfers(conn) == 2
    assert links(conn) == {(c1, j1), (c2, j2)}


def test_outside_window_or_not_mirrored_is_not_linked(
    conn: sqlite3.Connection, ids: dict[str, int]
) -> None:
    op(conn, ids["card"], "c1", T0, -300)
    op(conn, ids["a"], "j1", T0 + MATCH_WINDOW + 1, 300)
    op(conn, ids["card"], "c2", T0 + 1000, -300)
    op(conn, ids["a"], "j2", T0 + 1000, -300)  # same sign: not a mirror
    assert link_own_transfers(conn) == 0


def test_card_to_card_is_not_treated_as_jar_transfer(conn: sqlite3.Connection) -> None:
    a, b = (
        x.local_id
        for x in link_accounts(
            conn, [MonoAccount.from_json(account("c-a")), MonoAccount.from_json(account("c-b"))]
        )
    )
    op(conn, a, "x1", T0, -100)
    op(conn, b, "x2", T0, 100)
    assert link_own_transfers(conn) == 0


def test_a_transaction_cannot_sit_in_two_links(
    conn: sqlite3.Connection, ids: dict[str, int]
) -> None:
    c1 = op(conn, ids["card"], "c1", T0, -100)
    j1 = op(conn, ids["a"], "j1", T0, 100)
    j2 = op(conn, ids["a"], "j2", T0 + 500, -100)
    conn.execute("INSERT INTO txn_link (out_txn_id, in_txn_id) VALUES (?, ?)", (c1, j1))
    with pytest.raises(sqlite3.IntegrityError, match="already linked"):
        conn.execute("INSERT INTO txn_link (out_txn_id, in_txn_id) VALUES (?, ?)", (j2, c1))


def test_automatic_top_ups_belong_to_their_payment(
    conn: sqlite3.Connection, ids: dict[str, int]
) -> None:
    shop = op(conn, ids["card"], "p1", T0, -22_707)
    other = op(conn, ids["card"], "p2", T0 + 3, -1_111)
    share = op(conn, ids["card"], "c1", T0 + 2, -227)
    op(conn, ids["a"], "j1", T0 + 4, 227, description="1%")
    rest = op(conn, ids["card"], "c2", T0 + 3, -293)
    op(conn, ids["b"], "j2", T0 + 5, 293, description="До 10₴")
    op(conn, ids["card"], "c3", T0 + 4, -50_000)  # by hand: stays on its own
    op(conn, ids["a"], "j3", T0 + 6, 50_000, description="Поповнення")
    assert link_own_transfers(conn) == 3
    assert automatic_top_ups(conn) == {share: shop, rest: shop}
    assert other not in automatic_top_ups(conn).values()
