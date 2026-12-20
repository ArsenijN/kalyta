from __future__ import annotations

import asyncio
import json
import sqlite3

import httpx
import pytest

from kalyta.ledger import (
    AllocationPart,
    AllocationState,
    FundKind,
    allocation_status,
    create_fund,
    create_person,
    set_allocations,
)
from kalyta.mono import StatementItem
from kalyta.mono.models import MonoAccount, MonoJar
from kalyta.sync import (
    SyncError,
    UpsertResult,
    ensure_webhook,
    import_history,
    link_accounts,
    upsert_statement_item,
)
from tests.mono_fakes import account, item, jar, json_response, make_client

T0 = 1_900_000_000


@pytest.fixture
def card(conn: sqlite3.Connection) -> int:
    return link_accounts(conn, [MonoAccount.from_json(account())])[0].local_id


def txn_id(conn: sqlite3.Connection, op_id: str) -> int:
    return conn.execute("SELECT id FROM txn WHERE external_id = ?", (op_id,)).fetchone()[0]


def test_link_accounts_is_idempotent_and_keeps_names(conn: sqlite3.Connection) -> None:
    remote = [MonoAccount.from_json(account("a1")), MonoAccount.from_json(account("a2"))]
    first = link_accounts(conn, remote)
    assert [a.created for a in first] == [True, True]
    # same type/currency/last digits: names get disambiguated
    names = [r[0] for r in conn.execute("SELECT name FROM account ORDER BY id")]
    assert names == ["black UAH *0042", "black UAH *0042 (2)"]

    conn.execute("UPDATE account SET name = 'Основна' WHERE id = ?", (first[0].local_id,))
    second = link_accounts(conn, remote)
    assert [a.created for a in second] == [False, False]
    assert [a.local_id for a in second] == [a.local_id for a in first]
    assert (
        conn.execute("SELECT name FROM account WHERE id = ?", (first[0].local_id,)).fetchone()[0]
        == "Основна"
    )


def test_upsert_is_idempotent(conn: sqlite3.Connection, card: int) -> None:
    op = StatementItem.from_json(item("op-1", T0))
    assert upsert_statement_item(conn, card, op) is UpsertResult.INSERTED
    assert upsert_statement_item(conn, card, op) is UpsertResult.UNCHANGED
    assert conn.execute("SELECT count(*) FROM txn").fetchone()[0] == 1


def test_changed_hold_amount_updates_and_flags_allocation(
    conn: sqlite3.Connection, card: int
) -> None:
    upsert_statement_item(conn, card, StatementItem.from_json(item("op-1", T0, -10_000, hold=True)))
    me = create_person(conn, "Я", is_self=True)
    pocket = create_fund(conn, "Кишенькові", me, FundKind.ALLOWANCE)
    tid = txn_id(conn, "op-1")
    set_allocations(conn, tid, [AllocationPart(-10_000, pocket)])

    settled = StatementItem.from_json(item("op-1", T0, -10_250, hold=False))
    assert upsert_statement_item(conn, card, settled) is UpsertResult.UPDATED
    status = allocation_status(conn, tid)
    assert status.state is AllocationState.UNBALANCED
    assert status.remaining == -250


def test_operation_cannot_move_between_accounts(conn: sqlite3.Connection) -> None:
    a, b = (
        link.local_id
        for link in link_accounts(
            conn, [MonoAccount.from_json(account("a1")), MonoAccount.from_json(account("a2"))]
        )
    )
    op = StatementItem.from_json(item("op-1", T0))
    upsert_statement_item(conn, a, op)
    with pytest.raises(SyncError, match="another account"):
        upsert_statement_item(conn, b, op)


def test_import_history_end_to_end(conn: sqlite3.Connection, card: int) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert "/personal/statement/acc-synthetic-1/" in request.url.path
        return json_response(
            [
                item("op-2", T0 + 200, -15_600),
                item("op-1", T0 + 100, 600_000, description="Переказ"),
            ]
        )

    client, _ = make_client(handler)
    seen: list[int] = []
    stats = asyncio.run(
        import_history(conn, client, card, T0, T0 + 3600, on_page=lambda p, s: seen.append(len(p)))
    )
    assert seen == [2]
    assert stats.counts[UpsertResult.INSERTED] == 2

    rerun_client, _ = make_client(handler)
    again = asyncio.run(import_history(conn, rerun_client, card, T0, T0 + 3600))
    assert again.counts[UpsertResult.UNCHANGED] == 2
    assert conn.execute("SELECT sum(amount) FROM txn").fetchone()[0] == 600_000 - 15_600


def test_import_requires_linked_account(conn: sqlite3.Connection) -> None:
    client, _ = make_client(lambda r: json_response([]))
    with pytest.raises(SyncError, match="not a linked"):
        asyncio.run(import_history(conn, client, 999, T0, T0 + 1))


def test_reconcile_start_covers_overlap_and_downtime(conn: sqlite3.Connection, card: int) -> None:
    from kalyta.sync import RECONCILE_OVERLAP, reconcile_start

    now = T0 + 30 * 86400
    assert reconcile_start(conn, card, now) == now - RECONCILE_OVERLAP
    # last success 10 days ago: go back to it, plus the overlap
    conn.execute(
        "INSERT INTO sync_state (account_id, reconciled_to) VALUES (?, ?)", (card, now - 10 * 86400)
    )
    assert reconcile_start(conn, card, now) == now - 10 * 86400 - RECONCILE_OVERLAP


def test_reconcile_imports_and_records_progress(conn: sqlite3.Connection, card: int) -> None:
    from kalyta.sync import reconcile

    now = T0 + 86400
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        return json_response([item("op-late", now - 3600)])

    client, _ = make_client(handler)
    results = asyncio.run(reconcile(conn, client, now=now))
    assert results[card].counts[UpsertResult.INSERTED] == 1
    assert len(calls) == 1
    row = conn.execute("SELECT reconciled_to FROM sync_state WHERE account_id = ?", (card,))
    assert row.fetchone()[0] == now


def test_jars_are_linked_as_jar_accounts(conn: sqlite3.Connection, card: int) -> None:
    j = MonoJar.from_json(jar())
    first = link_accounts(conn, [j])
    again = link_accounts(conn, [j])
    assert first[0].created and not again[0].created
    row = conn.execute(
        "SELECT name, is_jar, kind FROM account WHERE id = ?", (first[0].local_id,)
    ).fetchone()
    assert tuple(row) == ("Банка «Відпустка»", 1, "bank")
    assert conn.execute("SELECT is_jar FROM account WHERE id = ?", (card,)).fetchone()[0] == 0


def test_jar_statement_imports_like_an_account(conn: sqlite3.Connection) -> None:
    jar_id = link_accounts(conn, [MonoJar.from_json(jar())])[0].local_id

    def handler(request: httpx.Request) -> httpx.Response:
        assert "/personal/statement/jar-synthetic-1/" in request.url.path
        return json_response([item("jar-op-1", T0 + 5, 440, description="Поповнення")])

    client, _ = make_client(handler)
    stats = asyncio.run(import_history(conn, client, jar_id, T0, T0 + 60))
    assert stats.counts[UpsertResult.INSERTED] == 1


def test_a_dropped_webhook_is_registered_again() -> None:
    url = "https://kalyta.example/mono/" + "s" * 40
    registered: list[str] = []

    def monobank(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/personal/webhook":
            registered.append(json.loads(request.content)["webHookUrl"])
            return json_response({})
        return json_response({"accounts": [], "webHookUrl": registered[-1] if registered else ""})

    async def run() -> list[bool]:
        client, _ = make_client(monobank)
        async with client:
            return [await ensure_webhook(client, url), await ensure_webhook(client, url)]

    assert asyncio.run(run()) == [True, False]
    assert registered == [url]
