from __future__ import annotations

import asyncio
import logging
import sqlite3
from collections.abc import Awaitable, Callable
from typing import Any

import pytest
from aiohttp.test_utils import TestClient, TestServer

from kalyta.mono.models import MonoAccount, MonoJar
from kalyta.sync import link_accounts
from kalyta.webhook import make_app
from tests.mono_fakes import account, item, jar

SECRET = "w" * 40
T0 = 1_900_000_000


def event(acc: str = "acc-synthetic-1", **item_extra: Any) -> dict[str, Any]:
    return {
        "type": "StatementItem",
        "data": {"account": acc, "statementItem": item("op-1", T0, **item_extra)},
    }


def run(conn: sqlite3.Connection, scenario: Callable[[TestClient], Awaitable[None]]) -> None:
    async def go() -> None:
        async with TestClient(TestServer(make_app(conn, SECRET))) as client:
            await scenario(client)

    asyncio.run(go())


@pytest.fixture
def card(conn: sqlite3.Connection) -> int:
    return link_accounts(conn, [MonoAccount.from_json(account())])[0].local_id


def txn_count(conn: sqlite3.Connection) -> int:
    return conn.execute("SELECT count(*) FROM txn").fetchone()[0]


def test_registration_check_and_health(conn: sqlite3.Connection) -> None:
    async def scenario(client: TestClient) -> None:
        assert (await client.get(f"/mono/{SECRET}")).status == 200
        assert (await client.get("/healthz")).status == 200

    run(conn, scenario)


def test_wrong_secret_is_not_found(conn: sqlite3.Connection, card: int) -> None:
    async def scenario(client: TestClient) -> None:
        assert (await client.get("/mono/" + "x" * 40)).status == 404
        assert (await client.post("/mono/" + "x" * 40, json=event())).status == 404
        assert (await client.post("/", json=event())).status in (404, 405)

    run(conn, scenario)
    assert txn_count(conn) == 0


def test_delivery_is_stored_once(conn: sqlite3.Connection, card: int) -> None:
    async def scenario(client: TestClient) -> None:
        for _ in range(2):  # monobank may deliver the same event again
            resp = await client.post(f"/mono/{SECRET}", json=event())
            assert resp.status == 200
            assert await resp.text() == "ok"

    run(conn, scenario)
    assert txn_count(conn) == 1


@pytest.mark.parametrize(
    "body",
    [
        b"not json",
        b'{"type": "Other"}',
        b'{"type": "StatementItem", "data": {}}',
        b'{"type": "StatementItem", "data": {"account": "acc-synthetic-1", "statementItem": {}}}',
    ],
)
def test_unprocessable_events_are_acknowledged(
    conn: sqlite3.Connection, card: int, body: bytes
) -> None:
    async def scenario(client: TestClient) -> None:
        resp = await client.post(f"/mono/{SECRET}", data=body)
        assert resp.status == 200  # a retry could never succeed; it would only disable the hook
        assert await resp.text() == "ignored"

    run(conn, scenario)
    assert txn_count(conn) == 0


def test_unlinked_account_is_acknowledged(conn: sqlite3.Connection) -> None:
    async def scenario(client: TestClient) -> None:
        resp = await client.post(f"/mono/{SECRET}", json=event("acc-unknown"))
        assert (resp.status, await resp.text()) == (200, "ignored")

    run(conn, scenario)


def test_database_failure_asks_for_retry(
    conn: sqlite3.Connection, card: int, caplog: pytest.LogCaptureFixture
) -> None:
    conn.execute("DROP INDEX txn_external")
    conn.execute("ALTER TABLE txn RENAME TO txn_gone")

    async def scenario(client: TestClient) -> None:
        resp = await client.post(f"/mono/{SECRET}", json=event())
        assert resp.status == 500

    with caplog.at_level(logging.ERROR):
        run(conn, scenario)
    assert "retry" in caplog.text


def test_oversized_body_is_rejected(conn: sqlite3.Connection, card: int) -> None:
    async def scenario(client: TestClient) -> None:
        resp = await client.post(f"/mono/{SECRET}", data=b"x" * (128 * 1024))
        assert resp.status == 413

    run(conn, scenario)


def test_webhook_links_card_and_jar_halves(conn: sqlite3.Connection, card: int) -> None:
    link_accounts(conn, [MonoJar.from_json(jar())])

    async def scenario(client: TestClient) -> None:
        card_half = event()
        card_half["data"]["statementItem"] = item("op-c", T0, -440)
        jar_half = event("jar-synthetic-1")
        jar_half["data"]["statementItem"] = item("op-j", T0 + 3, 440)
        for body in (card_half, jar_half):
            assert (await client.post(f"/mono/{SECRET}", json=body)).status == 200

    run(conn, scenario)
    assert conn.execute("SELECT count(*) FROM txn_link").fetchone()[0] == 1
