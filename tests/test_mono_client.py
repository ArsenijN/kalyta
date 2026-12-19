from __future__ import annotations

import asyncio
import json

import httpx
import pytest

from kalyta.mono import (
    MAX_STATEMENT_WINDOW,
    MonoAuthError,
    MonoError,
    StatementItem,
)
from kalyta.mono.models import MonoAccount, MonoPayloadError
from tests.mono_fakes import TOKEN, FakeClock, account, item, jar, json_response, make_client

T0 = 1_900_000_000


def statement_path(request: httpx.Request) -> tuple[int, int]:
    *_, from_, to = request.url.path.split("/")
    return int(from_), int(to)


def test_requests_are_spaced_by_the_rate_limit() -> None:
    clock = FakeClock()
    client, paths = make_client(lambda r: json_response({"accounts": []}), clock)

    async def run() -> None:
        async with client:
            await client.client_info()
            await client.client_info()

    asyncio.run(run())
    assert paths == ["/personal/client-info"] * 2
    assert clock.sleeps == [60.0]


def test_rate_limited_response_is_retried_after_a_full_interval() -> None:
    clock = FakeClock()
    responses = iter(
        [
            json_response({"errorDescription": "Too many requests"}, 429),
            json_response({"accounts": [account()]}),
        ]
    )
    client, paths = make_client(lambda r: next(responses), clock)

    info = asyncio.run(client.client_info())
    assert [a.id for a in info.accounts] == ["acc-synthetic-1"]
    assert info.webhook_url is None
    assert len(paths) == 2
    assert clock.sleeps == [60.0]


def test_rejected_token_fails_fast_without_leaking_it() -> None:
    client, paths = make_client(
        lambda r: json_response({"errorDescription": "Unknown 'X-Token'"}, 403)
    )
    with pytest.raises(MonoAuthError) as info:
        asyncio.run(client.client_info())
    assert len(paths) == 1
    assert TOKEN not in str(info.value)


def test_server_errors_give_up_after_max_attempts() -> None:
    client, paths = make_client(lambda r: json_response({}, 502))
    with pytest.raises(MonoError, match="after 3 attempts"):
        asyncio.run(client.client_info())
    assert len(paths) == 3


def test_statement_rejects_too_long_window() -> None:
    client, paths = make_client(lambda r: json_response([]))
    with pytest.raises(ValueError, match="window"):
        asyncio.run(client.statement("0", T0, T0 + MAX_STATEMENT_WINDOW + 1))
    assert paths == []


def test_statement_range_splits_windows_and_paginates() -> None:
    from_, to = T0, T0 + 40 * 24 * 3600  # needs two windows
    full_page_oldest = to - 1000
    calls: list[tuple[int, int]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        f, t = statement_path(request)
        calls.append((f, t))
        if len(calls) == 2 and t == to:  # second window, first page: full
            return json_response(
                [item(f"op-{i}", to - i * 2) for i in range(499)]
                + [item("op-oldest", full_page_oldest)]
            )
        return json_response([item(f"op-w{len(calls)}", t - 5)])

    client, _ = make_client(handler)

    async def collect() -> list[list[StatementItem]]:
        return [page async for page in client.statement_range("acc", from_, to)]

    pages = asyncio.run(collect())
    first_window_to = from_ + MAX_STATEMENT_WINDOW
    assert calls == [
        (from_, first_window_to),
        (first_window_to + 1, to),
        (first_window_to + 1, full_page_oldest),  # next page re-includes the oldest second
    ]
    assert [len(p) for p in pages] == [1, 500, 1]


def test_pagination_stops_when_it_cannot_progress() -> None:
    client, _ = make_client(lambda r: json_response([item(f"op-{i}", T0) for i in range(500)]))

    async def drain() -> None:
        async for _ in client.statement_range("acc", T0 - 10, T0):
            pass

    with pytest.raises(MonoError, match="share one second"):
        asyncio.run(drain())


def test_statement_item_parsing() -> None:
    parsed = StatementItem.from_json(item("op-1", T0, comment="", counterName="ФОП Вигаданий"))
    assert parsed.comment is None  # empty strings are normalised to None
    assert parsed.counter_name == "ФОП Вигаданий"
    minimal = StatementItem.from_json({"id": "x", "time": T0, "amount": -1, "currencyCode": 980})
    assert minimal.mcc is None
    assert minimal.hold is False


@pytest.mark.parametrize(
    "broken",
    [
        {"time": T0, "amount": -1, "currencyCode": 980},
        {"id": "x", "time": T0, "amount": -1.5, "currencyCode": 980},
        {"id": "x", "time": T0, "amount": True, "currencyCode": 980},
        {"id": "x", "time": T0, "amount": -1, "currencyCode": 980, "hold": "yes"},
    ],
)
def test_malformed_statement_items_are_rejected(broken: dict[str, object]) -> None:
    with pytest.raises(MonoPayloadError):
        StatementItem.from_json(broken)


def test_account_display_name_uses_last_digits_only() -> None:
    acc = MonoAccount.from_json(account())
    assert acc.display_name == "black UAH *0042"


def test_set_webhook_posts_url_and_accepts_empty_body() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200)

    client, _ = make_client(handler)
    asyncio.run(client.set_webhook("https://kalyta.example.com/mono/secret"))
    assert seen[0].method == "POST"
    assert seen[0].url.path == "/personal/webhook"
    assert json.loads(seen[0].content) == {"webHookUrl": "https://kalyta.example.com/mono/secret"}


def test_client_info_includes_jars() -> None:
    client, _ = make_client(
        lambda r: json_response({"accounts": [account()], "jars": [jar(title=" Відпустка ")]})
    )
    info = asyncio.run(client.client_info())
    assert [(j.id, j.title) for j in info.jars] == [("jar-synthetic-1", "Відпустка")]
    assert info.jars[0].display_name == "Банка «Відпустка»"
