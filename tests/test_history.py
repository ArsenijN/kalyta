"""Importing old history in the background, and spacing requests across processes."""

from __future__ import annotations

import asyncio
import sqlite3
from pathlib import Path

import httpx
import pytest

from kalyta import history
from kalyta.bot import logic
from kalyta.bot.parse import ParseError
from kalyta.ledger import fund_balance
from kalyta.mono.client import SharedRateLimiter
from tests.bot_helpers import T0, op
from tests.mono_fakes import FakeClock, item, json_response, make_client

DAY = 86_400
OLD = [(T0 - 50 * DAY, -3_000), (T0 - 20 * DAY, -2_000)]


def answer(request: httpx.Request) -> httpx.Response:
    """The card had 1000.00, then two old payments; the other accounts are empty."""
    _, account, from_, to = request.url.path.rsplit("/", 3)
    if account != "card":
        return json_response([])
    items = []
    balance = 100_000
    for n, (at, amount) in enumerate(OLD):
        balance += amount
        if int(from_) <= at <= int(to):
            items.append(item(f"old{n}", at, amount, balance=balance))
    return json_response(items)


async def drain(conn: sqlite3.Connection, handler: object = answer) -> list[str]:
    """Run the loop until it reports the import finished; returns the requested paths."""
    client, paths = make_client(handler)  # type: ignore[arg-type]
    done = asyncio.Event()

    async def finished() -> None:
        done.set()

    async def no_sleep(_: float) -> None:
        await asyncio.sleep(0)

    loop = asyncio.create_task(
        history.import_loop(conn, lambda: client, asyncio.Event(), finished, sleep=no_sleep)
    )
    await asyncio.wait_for(done.wait(), 5)
    loop.cancel()
    return paths


def test_goes_back_month_by_month_keeping_the_balance(
    conn: sqlite3.Connection, w: dict[str, int]
) -> None:
    op(conn, w["card"], "new", T0, -5_000, balance=90_000)
    history.start(conn, T0 - 60 * DAY, now=T0 + DAY, only=[w["card"]])
    with pytest.raises(history.ImportRunningError):
        history.start(conn, T0 - 90 * DAY, now=T0 + DAY)
    paths = asyncio.run(drain(conn))

    spans = [tuple(map(int, p.rsplit("/", 2)[1:])) for p in paths]
    assert spans == [(T0 - 31 * DAY, T0), (T0 - 60 * DAY, T0 - 31 * DAY)]
    (task,) = history.latest(conn)
    assert (task.status, task.operations, task.done_to) == ("done", 2, T0 - 60 * DAY)
    opening = conn.execute(
        "SELECT amount FROM opening_balance WHERE account_id = ?", (w["card"],)
    ).fetchone()[0]
    assert opening == 100_000
    # An empty stretch at the start counts as imported too.
    with pytest.raises(history.NothingToImportError):
        history.start(conn, T0 - 60 * DAY, now=T0 + DAY, only=[w["card"]])


def test_restart_continues_and_stop_keeps_what_is_done(
    conn: sqlite3.Connection, w: dict[str, int]
) -> None:
    op(conn, w["card"], "new", T0, -5_000, balance=90_000)
    history.start(conn, T0 - 60 * DAY, now=T0, only=[w["card"]])

    async def one_step() -> None:
        client, _ = make_client(answer)
        assert await history.import_step(conn, client)

    asyncio.run(one_step())
    assert history.latest(conn)[0].requests_left == 1
    history.stop(conn)
    (task,) = history.latest(conn)
    assert (task.status, task.operations, task.requests_left) == ("stopped", 1, 0)
    history.start(conn, T0 - 60 * DAY, now=T0, only=[w["card"]])
    assert len(asyncio.run(drain(conn))) == 1  # only the month that was left


def test_failures_end_the_task_not_the_service(conn: sqlite3.Connection, w: dict[str, int]) -> None:
    def refuse_card(request: httpx.Request) -> httpx.Response:
        if "/card/" in request.url.path:
            return json_response({"errorDescription": "no"}, 400)
        return json_response([])

    history.start(conn, T0 - DAY, now=T0, only=[w["card"], w["save"]])
    asyncio.run(drain(conn, refuse_card))
    assert [t.status for t in history.latest(conn)] == ["failed", "done"]
    assert "помилкою 400: no" in logic.import_report(conn)

    history.start(conn, T0 - DAY, now=T0, only=[w["card"], w["eur"]])
    asyncio.run(drain(conn, lambda _: json_response({"errorDescription": "no"}, 403)))
    assert {t.status for t in history.latest(conn)} == {"failed"}


@pytest.mark.parametrize("status", [400, 500])
@pytest.mark.parametrize("before", [0, 7_000])
def test_a_jar_has_no_statement_before_it_was_opened(
    conn: sqlite3.Connection, w: dict[str, int], status: int, before: int
) -> None:
    """An error there is the end of its history, if it was empty by then; else a failure."""
    op(conn, w["save"], "new", T0, 5_000, balance=12_000)

    def handler(request: httpx.Request) -> httpx.Response:
        _, _, from_, to = request.url.path.rsplit("/", 3)
        if int(to) < T0 - 20 * DAY:
            return json_response({"errorDescription": "no such time"}, status)
        first = item("first", T0 - 10 * DAY, 7_000 - before, balance=7_000)
        return json_response([first] if int(from_) <= first["time"] <= int(to) else [])

    history.start(conn, T0 - 200 * DAY, now=T0 + DAY, only=[w["save"]])
    asyncio.run(drain(conn, handler))
    (task,) = history.latest(conn)
    assert (task.status, task.operations) == ("failed" if before else "done", 1)
    assert task.error is not None
    assert (f"{status}: no such time" if before else "це вся історія") in task.error
    assert task.done_to == T0 - 31 * DAY  # what was not received is not claimed


def test_out_of_bounds_is_the_start_of_the_history(
    conn: sqlite3.Connection, w: dict[str, int]
) -> None:
    """What monobank really says about months before an account or a jar was opened."""
    op(conn, w["card"], "new", T0, 5_000, balance=12_000)  # 70.00 before it: not a clean start

    def handler(request: httpx.Request) -> httpx.Response:
        if int(request.url.path.rsplit("/", 1)[1]) < T0 - 20 * DAY:
            return json_response({"errorDescription": "Value field 'to' out of bounds"}, 400)
        return json_response([])

    history.start(conn, T0 - 200 * DAY, now=T0 + DAY, only=[w["card"], w["save"]])
    paths = asyncio.run(drain(conn, handler))
    tasks = history.latest(conn)
    assert [t.status for t in tasks] == ["done", "done"]
    assert all(t.error == "раніших операцій monobank не має" for t in tasks)
    assert len(paths) == 4  # one answer is enough, it is not asked again


def test_dates_are_checked(conn: sqlite3.Connection, w: dict[str, int]) -> None:
    for text in ("колись", "2040-01-01", "2010-01-01"):
        with pytest.raises(ParseError):
            logic.start_import(conn, text, now=T0)
    assert logic.start_import(conn, "2030-01-01", now=T0) == 3


def test_fund_events_add_up_to_the_balance(conn: sqlite3.Connection, w: dict[str, int]) -> None:
    now = int(conn.execute("SELECT unixepoch()").fetchone()[0])
    recent = op(conn, w["card"], "a", now - 100, -5_000, balance=70_000)
    op(conn, w["card"], "b", now - 40 * DAY, -25_000, balance=75_000)  # old, undecided
    logic.allocate_whole(conn, recent, w["personal"], note="кава")
    from kalyta.sync import refresh_opening_balance

    refresh_opening_balance(conn, w["card"])
    opening, events = logic.fund_events(conn, w["personal"], now=now)
    assert [(e.amount, e.note, e.undecided) for e in events] == [
        (-5_000, "кава", False),
        (-25_000, None, True),
    ]
    assert opening + sum(e.amount for e in events) == fund_balance(conn, w["personal"]) == 70_000


def test_processes_share_one_request_a_minute(tmp_path: Path) -> None:
    clock = FakeClock()
    path = tmp_path / "data" / "mono-rate"
    waits: list[float] = []

    async def note(seconds: float) -> None:
        waits.append(seconds)

    service = SharedRateLimiter(path, clock=clock, sleep=note)
    nightly = SharedRateLimiter(path, clock=clock, sleep=note)

    async def go() -> None:
        await service.wait()
        await nightly.wait()
        await service.wait()
        assert waits == [60, 120]  # the clock stands still: each books after the other
        clock.now += 1_000
        await nightly.wait()
        assert waits == [60, 120]
        clock.now += 60
        service.restart()  # refused by the server: a full minute from now, for both
        await nightly.wait()
        assert waits[-1] == 60
        clock.now -= 100_000  # the system clock was set back
        await service.wait()
        assert waits[-1] == 60

    asyncio.run(go())
