"""Synthetic monobank responses and a fake transport. No real API data."""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

import httpx

from kalyta.mono import MonoClient, RateLimiter

TOKEN = "test-token-not-real"


def item(op_id: str, time: int, amount: int = -10_000, **extra: Any) -> dict[str, Any]:
    data: dict[str, Any] = {
        "id": op_id,
        "time": time,
        "description": "Магазин Колосок",
        "mcc": 5411,
        "originalMcc": 5411,
        "hold": False,
        "amount": amount,
        "operationAmount": amount,
        "currencyCode": 980,
        "commissionRate": 0,
        "cashbackAmount": 0,
        "balance": 1_000_000,
    }
    data.update(extra)
    return data


def account(acc_id: str = "acc-synthetic-1", currency: int = 980) -> dict[str, Any]:
    return {
        "id": acc_id,
        "sendId": "send-synthetic",
        "balance": 1_000_000,
        "creditLimit": 0,
        "type": "black",
        "currencyCode": currency,
        "cashbackType": "UAH",
        "maskedPan": ["000000******0042"],
        "iban": "UA000000000000000000000000042",
    }


class FakeClock:
    """Monotonic clock whose sleep just advances time."""

    def __init__(self) -> None:
        self.now = 1000.0
        self.sleeps: list[float] = []

    def __call__(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


Handler = Callable[[httpx.Request], httpx.Response]


def make_client(handler: Handler, clock: FakeClock | None = None) -> tuple[MonoClient, list[str]]:
    """A client wired to ``handler``; returns it and the list of requested paths."""
    clock = clock or FakeClock()
    paths: list[str] = []

    def recording(request: httpx.Request) -> httpx.Response:
        paths.append(request.url.path)
        assert request.headers["X-Token"] == TOKEN
        return handler(request)

    http = httpx.AsyncClient(
        base_url="https://api.monobank.test", transport=httpx.MockTransport(recording)
    )
    limiter = RateLimiter(clock=clock, sleep=clock.sleep)
    return MonoClient(TOKEN, http=http, limiter=limiter), paths


def json_response(data: Any, status: int = 200) -> httpx.Response:
    return httpx.Response(status, content=json.dumps(data).encode())


def jar(jar_id: str = "jar-synthetic-1", title: str = "Відпустка") -> dict[str, Any]:
    return {
        "id": jar_id,
        "sendId": "jar-send-synthetic",
        "title": title,
        "description": "",
        "currencyCode": 980,
        "balance": 50_000,
        "goal": 1_000_000,
    }
