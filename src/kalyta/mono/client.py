"""Async client for the monobank personal API.

Limits honoured here (see https://api.monobank.ua/docs/):
  * one request per 60 seconds per token;
  * a statement window of at most 31 days + 1 hour;
  * at most 500 operations per statement response, newest first; when a
    response is full, the next page is requested with ``to`` set to the time
    of the oldest operation received.
"""

from __future__ import annotations

import asyncio
import fcntl
import logging
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from pathlib import Path
from types import TracebackType
from typing import Any, Self

import httpx

from kalyta import __version__
from kalyta.mono.models import ClientInfo, MonoAccount, MonoJar, MonoPayloadError, StatementItem

log = logging.getLogger(__name__)

BASE_URL = "https://api.monobank.ua"
REQUEST_INTERVAL = 60.0
# Stay one hour below the documented maximum of 31 days + 1 hour.
MAX_STATEMENT_WINDOW = 31 * 24 * 3600
STATEMENT_PAGE_LIMIT = 500


class MonoError(RuntimeError):
    """A monobank request failed."""


class MonoAuthError(MonoError):
    """The token was rejected; retrying will not help."""


class MonoResponseError(MonoError):
    """monobank answered with an error status."""

    def __init__(self, message: str, status: int, reason: str) -> None:
        super().__init__(message)
        self.status = status
        self.reason = reason


class RateLimiter:
    """Spaces requests at least ``interval`` seconds apart."""

    def __init__(
        self,
        interval: float = REQUEST_INTERVAL,
        *,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self._interval = interval
        self._clock = clock
        self._sleep = sleep
        self._last: float | None = None
        self._lock = asyncio.Lock()

    async def wait(self) -> None:
        async with self._lock:
            if self._last is not None:
                delay = self._last + self._interval - self._clock()
                if delay > 0:
                    await self._sleep(delay)
            self._last = self._clock()

    def restart(self) -> None:
        """Start a full interval from now (after the server said we were too fast)."""
        self._last = self._clock()


class SharedRateLimiter(RateLimiter):
    """The same spacing across processes that use one token.

    The service, the nightly reconciliation and the CLI may run at once. Each
    books the next free moment in a small file and waits for it; the file is
    locked only while booking, never while waiting.
    """

    def __init__(
        self,
        path: Path,
        interval: float = REQUEST_INTERVAL,
        *,
        clock: Callable[[], float] = time.time,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        super().__init__(interval, clock=clock, sleep=sleep)
        self._path = path

    async def wait(self) -> None:
        async with self._lock:
            delay = self._book()
            if delay > 0:
                await self._sleep(delay)

    def restart(self) -> None:
        self._book(refused=True)

    def _book(self, *, refused: bool = False) -> float:
        """Take the next free moment; returns the seconds until it."""
        self._path.parent.mkdir(parents=True, exist_ok=True)
        with self._path.open("a+") as file:
            fcntl.flock(file, fcntl.LOCK_EX)
            file.seek(0)
            now = self._clock()
            try:
                free = float(file.read())
            except ValueError:
                free = now
            # Far ahead only if the system clock was moved back.
            if free > now + 10 * self._interval:
                free = now + self._interval
            slot = max(now, free)
            file.truncate(0)
            file.write(repr(max(free, now + self._interval) if refused else slot + self._interval))
        return slot - now


class MonoClient:
    def __init__(
        self,
        token: str,
        *,
        http: httpx.AsyncClient | None = None,
        limiter: RateLimiter | None = None,
        max_attempts: int = 3,
        base_url: str = BASE_URL,
    ) -> None:
        if not token or not token.strip():
            raise MonoAuthError("monobank token is empty")
        self._token = token.strip()
        self._own_http = http is None
        self._http = http or httpx.AsyncClient(base_url=base_url, timeout=30.0)
        # The rate limit is monobank's; a stand-in for development does not need it.
        real = base_url.rstrip("/") == BASE_URL
        self._limiter = limiter or RateLimiter(REQUEST_INTERVAL if real else 0.0)
        self._max_attempts = max_attempts

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        if self._own_http:
            await self._http.aclose()

    async def client_info(self) -> ClientInfo:
        data = await self._request("GET", "/personal/client-info")
        if not isinstance(data, dict) or not isinstance(data.get("accounts"), list):
            raise MonoError("unexpected client-info response shape")
        try:
            accounts = tuple(MonoAccount.from_json(a) for a in data["accounts"])
            raw_jars = data.get("jars") or []
            if not isinstance(raw_jars, list):
                raise MonoPayloadError("field 'jars' must be a list")
            jars = tuple(MonoJar.from_json(j) for j in raw_jars)
        except MonoPayloadError as exc:
            raise MonoError(f"unexpected client-info payload: {exc}") from exc
        webhook = data.get("webHookUrl")
        return ClientInfo(accounts, jars, webhook if isinstance(webhook, str) and webhook else None)

    async def set_webhook(self, url: str) -> None:
        """Register the webhook URL; monobank checks it with a GET that must return 200."""
        await self._request("POST", "/personal/webhook", json={"webHookUrl": url})

    async def statement(self, account: str, from_: int, to: int) -> list[StatementItem]:
        """One statement request: operations in [from_, to], newest first, at most 500."""
        if not 0 <= to - from_ <= MAX_STATEMENT_WINDOW:
            raise ValueError(f"statement window must be 0..{MAX_STATEMENT_WINDOW} seconds")
        data = await self._request("GET", f"/personal/statement/{account}/{from_}/{to}")
        if not isinstance(data, list):
            raise MonoError("unexpected statement response shape")
        try:
            return [StatementItem.from_json(item) for item in data]
        except MonoPayloadError as exc:
            raise MonoError(f"unexpected statement item: {exc}") from exc

    async def statement_range(
        self, account: str, from_: int, to: int
    ) -> AsyncIterator[list[StatementItem]]:
        """Yield statement pages covering [from_, to], oldest window first."""
        if from_ > to:
            raise ValueError("from_ must not be after to")
        window_from = from_
        while window_from <= to:
            window_to = min(window_from + MAX_STATEMENT_WINDOW, to)
            page_to = window_to
            while True:
                items = await self.statement(account, window_from, page_to)
                yield items
                if len(items) < STATEMENT_PAGE_LIMIT:
                    break
                oldest = min(item.time for item in items)
                if oldest >= page_to:
                    raise MonoError(
                        f"more than {STATEMENT_PAGE_LIMIT} operations share one second;"
                        " cannot paginate further"
                    )
                # Re-include the oldest second: the rest of it may be on the next page.
                page_to = oldest
            window_from = window_to + 1

    async def _request(self, method: str, path: str, json: Any = None) -> Any:
        last_error = "no attempts made"
        refused: tuple[int, str] | None = None  # the server's error, if that was the last one
        for attempt in range(1, self._max_attempts + 1):
            await self._limiter.wait()
            try:
                response = await self._http.request(
                    method,
                    path,
                    json=json,
                    headers={"X-Token": self._token, "User-Agent": f"kalyta/{__version__}"},
                )
            except httpx.TransportError as exc:
                last_error, refused = f"network error: {type(exc).__name__}", None
                log.warning("monobank request failed (attempt %d): %s", attempt, last_error)
                continue

            status = response.status_code
            if status == 200:
                if not response.content:
                    return None
                try:
                    return response.json()
                except ValueError as exc:
                    raise MonoError("monobank returned invalid JSON") from exc
            reason = _error_description(response)
            if status in (401, 403):
                raise MonoAuthError(f"monobank rejected the token ({status}): {reason}")
            if status == 429:
                self._limiter.restart()
                last_error, refused = "rate limited (429)", None
                log.warning("monobank rate limit hit (attempt %d), waiting", attempt)
                continue
            if status >= 500:
                last_error, refused = f"server error {status}: {reason}", (status, reason)
                log.warning("monobank server error (attempt %d): %s", attempt, last_error)
                continue
            message = f"monobank request failed ({status}): {reason}"
            raise MonoResponseError(message, status, reason)
        message = f"monobank request failed after {self._max_attempts} attempts: {last_error}"
        raise MonoError(message) if refused is None else MonoResponseError(message, *refused)


def _error_description(response: httpx.Response) -> str:
    try:
        body = response.json()
    except ValueError:
        return "no details"
    if isinstance(body, dict) and isinstance(body.get("errorDescription"), str):
        return body["errorDescription"][:200]
    return "no details"
