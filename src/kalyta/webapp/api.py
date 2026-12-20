"""The Mini App over HTTP: its static page under /app/ and a JSON API under /api/.

Every API request carries Telegram's signed launch data in the header
``Authorization: tma <initData>``; only the owner's passes (see auth.py). The
launch data is a bearer credential for a day, so it is never logged or echoed.

The API reuses the bot's logic: allocating here is exactly the same as
replying to a transaction message, and afterwards the bot brings its chat
messages for that transaction up to date (``WebApp.on_allocated``).
"""

from __future__ import annotations

import html
import logging
import re
import sqlite3
import time
from collections.abc import Awaitable, Callable
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from aiohttp import web

from kalyta import deduction
from kalyta.bot import logic
from kalyta.bot.parse import ParseError, parse_allocation
from kalyta.categories import categories
from kalyta.ledger import CategoryKind, LedgerError, get_or_create_person
from kalyta.settlements import settlements, suggested_settlement
from kalyta.webapp.auth import AuthError, verify_init_data

log = logging.getLogger(__name__)

STATIC = Path(__file__).parent / "static"
ASSETS = {"app.js": "text/javascript", "app.css": "text/css"}
MAX_TEXT = 500
MAX_ITEMS = 100

# The page loads nothing from elsewhere (not even Telegram's SDK: the few
# client calls it needs are made directly), so everything but our origin is shut.
CSP = (
    "default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self';"
    " img-src 'self' data:; base-uri 'none'; form-action 'none';"
    " frame-ancestors https://web.telegram.org"
)


@dataclass
class WebApp:
    conn: sqlite3.Connection
    bot_token: str
    owner_id: int | None
    # Called with the transaction id after every change made in the app.
    on_allocated: Callable[[int], None] = field(default=lambda _: None)
    clock: Callable[[], float] = time.time


WEBAPP_KEY = web.AppKey("webapp", WebApp)


class ApiError(Exception):
    def __init__(self, status: int, message: str, **extra: Any) -> None:
        super().__init__(message)
        self.status = status
        self.extra = extra


def add_routes(app: web.Application, webapp: WebApp) -> None:
    app[WEBAPP_KEY] = webapp
    r = app.router
    r.add_get("/app", _to_index)
    r.add_get("/app/", _index)
    r.add_get("/app/{name}", _asset)
    r.add_get("/api/overview", _api(_overview))
    r.add_get("/api/txns", _api(_txns))
    r.add_get("/api/txns/{id:\\d+}", _api(_txn))
    r.add_post("/api/txns/{id:\\d+}/allocate", _api(_allocate))
    r.add_post("/api/names", _api(_add_name))
    r.add_get("/api/month", _api(_month))
    r.add_get("/api/people/{id:\\d+}", _api(_person))
    app.on_response_prepare.append(_headers)


async def _headers(request: web.Request, response: web.StreamResponse) -> None:
    path = request.path
    if not (path.startswith("/app") or path.startswith("/api/")):
        return
    response.headers["Content-Security-Policy"] = CSP
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Referrer-Policy"] = "no-referrer"
    # The API answers with private data; the page must pick up a deploy at once.
    response.headers["Cache-Control"] = "no-store" if path.startswith("/api/") else "no-cache"


# --- the page ----------------------------------------------------------------


async def _to_index(_: web.Request) -> web.Response:
    raise web.HTTPPermanentRedirect("/app/")


async def _index(_: web.Request) -> web.FileResponse:
    return web.FileResponse(STATIC / "index.html", headers={"Content-Type": "text/html"})


async def _asset(request: web.Request) -> web.FileResponse:
    name = request.match_info["name"]
    if name not in ASSETS:
        raise web.HTTPNotFound()
    return web.FileResponse(STATIC / name, headers={"Content-Type": ASSETS[name]})


# --- the API -----------------------------------------------------------------

Handler = Callable[[web.Request, sqlite3.Connection], Awaitable[dict[str, Any]]]


def _api(handler: Handler) -> Callable[[web.Request], Awaitable[web.Response]]:
    async def wrapped(request: web.Request) -> web.Response:
        webapp = request.app[WEBAPP_KEY]
        if not webapp.bot_token or webapp.owner_id is None:
            return _error(503, "Бот не налаштовано (TG_BOT_TOKEN, TG_OWNER_ID)")
        scheme, _, init_data = request.headers.get("Authorization", "").partition(" ")
        try:
            if scheme != "tma":
                raise AuthError("no launch data")
            verify_init_data(init_data, webapp.bot_token, webapp.owner_id, now=int(webapp.clock()))
        except AuthError as exc:
            log.warning("mini app: request refused: %s", exc)
            return _error(401, "Відкрийте застосунок із чату з ботом")
        try:
            return web.json_response(await handler(request, webapp.conn))
        except ApiError as exc:
            return _error(exc.status, str(exc), **exc.extra)

    return wrapped


def _error(status: int, message: str, **extra: Any) -> web.Response:
    return web.json_response({"error": message, **extra}, status=status)


async def _overview(_: web.Request, conn: sqlite3.Connection) -> dict[str, Any]:
    funds = [
        {
            "id": f.id,
            "name": f.name,
            "kind": f.kind.value,
            "emergency": f.emergency,
            "balance": conn.execute(
                "SELECT balance FROM fund_balance WHERE fund_id = ?", (f.id,)
            ).fetchone()[0],
        }
        for f in logic.fund_choices(conn)
    ]
    st = deduction.status(conn)
    _, pending = logic.todo(conn, limit=0)
    return {
        "todo": pending,
        "funds": funds,
        "settlements": [asdict(s) for s in settlements(conn, nonzero=True)],
        "deduction": None
        if st is None
        else {
            "name": st.config.name,
            "percent": st.config.percent,
            "income": st.income,
            "accrued": st.accrued,
            "paid": st.paid,
            "due": st.due,
            "uncategorized": st.uncategorized,
        },
    }


async def _txns(request: web.Request, conn: sqlite3.Connection) -> dict[str, Any]:
    """?view=todo, or the latest operations, optionally of ?month=YYYY-MM and matching ?q=."""
    query = request.query
    extra: dict[str, Any] = {}
    if query.get("view") == "todo":
        ids, total = logic.todo(conn, limit=MAX_ITEMS)
        extra = {"stale": logic.stale_count(conn), "days": logic.todo_days(conn)}
    else:
        ids, total = _search(conn, query.get("q", ""), query.get("month", ""))
    views = [logic.load_txn(conn, txn_id) for txn_id in ids]
    items = [_txn_json(view) for view in views if view is not None]
    return {"items": items, "total": total, **extra}


def _search(conn: sqlite3.Connection, q: str, month: str) -> tuple[list[int], int]:
    """Latest first. Of a transfer between own card and jar only the card side
    is listed; the jar side (with its reason, e.g. "1%") is in its details."""
    where, args = "", ()
    if month:
        year, number = _month_arg(month)
        where, args = " AND t.time >= ? AND t.time < ?", logic.month_bounds(year, number)
    rows = conn.execute(
        "SELECT t.id, t.description, coalesce(t.comment, '') AS comment,"
        " coalesce((SELECT group_concat(coalesce(al.note, ''), ' ') FROM allocation al"
        "           WHERE al.txn_id = t.id), '') AS notes,"
        " coalesce((SELECT p.description FROM txn_link l JOIN txn p ON p.id ="
        "           CASE WHEN l.out_txn_id = t.id THEN l.in_txn_id ELSE l.out_txn_id END"
        "           WHERE t.id IN (l.out_txn_id, l.in_txn_id)), '') AS partner"
        " FROM txn t JOIN account a ON a.id = t.account_id"
        " WHERE NOT (a.is_jar AND EXISTS (SELECT 1 FROM txn_link l"
        "            WHERE t.id IN (l.out_txn_id, l.in_txn_id)))"
        + where
        + " ORDER BY t.time DESC, t.id DESC",
        args,
    ).fetchall()
    needle = " ".join(q.split()).casefold()
    hits = [
        int(r["id"])
        for r in rows
        if needle in f"{r['description']} {r['comment']} {r['notes']} {r['partner']}".casefold()
    ]
    return hits[:MAX_ITEMS], len(hits)


async def _txn(request: web.Request, conn: sqlite3.Connection) -> dict[str, Any]:
    view = _load(conn, request)
    choices = [
        {"fund_id": f.id, "name": f.name, "emergency": f.emergency, "person": False}
        for f in logic.fund_choices(conn)
    ]
    suggested = suggested_settlement(conn, view.id)
    if suggested is not None:
        person = {"fund_id": suggested.fund_id, "name": suggested.person, "person": True}
        choices.insert(0, {**person, "emergency": False})
    kind = CategoryKind.INCOME if view.amount > 0 else CategoryKind.EXPENSE
    tags = [
        {"name": c.name, "tag": "_".join(c.name.split())}
        for c in categories(conn)
        if c.kind is kind
    ]
    return {"txn": _txn_json(view), "choices": choices, "categories": tags}


async def _allocate(request: web.Request, conn: sqlite3.Connection) -> dict[str, Any]:
    """Body {"fund_id": 3} (the whole amount, like a button) or {"text": "мама 120; я"}.

    An emergency fund also needs ``"confirmed": true``, as its bot button asks again.
    """
    view = _load(conn, request)
    body = await _json(request)
    try:
        if "fund_id" in body:
            fund_id = body["fund_id"]
            fund = logic.open_fund(conn, fund_id) if isinstance(fund_id, int) else None
            if fund is None:
                raise ApiError(400, "Такого фонду немає або він закритий")
            if fund.emergency and body.get("confirmed") is not True:
                raise ApiError(400, f"«{fund.name}» — на крайній випадок. Підтвердіть.")
            logic.allocate_whole(conn, view.id, fund.id)
        else:
            text = body.get("text")
            if not isinstance(text, str) or not text.strip():
                raise ApiError(400, "Напишіть, як розподілити")
            if len(text) > MAX_TEXT:
                raise ApiError(400, "Задовгий текст")
            logic.allocate_text(conn, view.id, parse_allocation(text))
    except logic.UnknownNameError as exc:
        raise ApiError(
            400,
            str(exc),
            unknown={
                "name": logic.category_name(exc.name)
                if exc.kind == "category"
                else logic.person_name(exc.name),
                "kind": exc.kind,
            },
        ) from None
    except (ParseError, LedgerError) as exc:
        raise ApiError(400, str(exc)) from None
    request.app[WEBAPP_KEY].on_allocated(view.id)
    updated = logic.load_txn(conn, view.id)
    assert updated is not None
    return {"txn": _txn_json(updated)}


async def _add_name(request: web.Request, conn: sqlite3.Connection) -> dict[str, Any]:
    """Body {"kind": "fund" | "person" | "category", "name": ..., "txn_id": ...}.

    What an unknown name in an allocation can become; a category takes the
    kind (income or expense) of the transaction it was typed for.
    """
    body = await _json(request)
    kind, name = body.get("kind"), body.get("name")
    if not isinstance(name, str) or not name.strip() or len(name) > 100:
        raise ApiError(400, "Потрібна назва")
    try:
        if kind == "fund":
            logic.new_fund(conn, name)
        elif kind == "person":
            get_or_create_person(conn, logic.person_name(name))
        elif kind == "category":
            txn_id = body.get("txn_id")
            if not isinstance(txn_id, int) or logic.load_txn(conn, txn_id) is None:
                raise ApiError(400, "Категорію додають для конкретної операції")
            logic.new_category(conn, name, txn_id)
        else:
            raise ApiError(400, "Невідомо, що додати")
    except LedgerError as exc:
        raise ApiError(400, str(exc)) from None
    return {"ok": True}


async def _month(request: web.Request, conn: sqlite3.Connection) -> dict[str, Any]:
    month = request.query.get("month", "")
    if month:
        year, number = _month_arg(month)
    else:
        today = datetime.fromtimestamp(request.app[WEBAPP_KEY].clock(), logic.LOCAL_TZ)
        year, number = today.year, today.month
    totals = logic.month_totals(conn, year, number)
    return {
        "month": f"{year:04d}-{number:02d}",
        "title": totals.title,
        "expense": [{"name": n, "total": t} for n, t in totals.expense],
        "income": [{"name": n, "total": t} for n, t in totals.income],
        "held": totals.held,
    }


async def _person(request: web.Request, conn: sqlite3.Connection) -> dict[str, Any]:
    person_id = int(request.match_info["id"])
    # Only people with a settlement: looking must not open one.
    if not any(s.person_id == person_id for s in settlements(conn)):
        raise ApiError(404, "Розрахунку з цією людиною немає")
    state, events = logic.settlement_events(conn, person_id)
    return {
        "settlement": asdict(state),
        "events": [asdict(e) for e in reversed(events[-MAX_ITEMS:])],
    }


# --- helpers -----------------------------------------------------------------


def _load(conn: sqlite3.Connection, request: web.Request) -> logic.TxnView:
    view = logic.load_txn(conn, int(request.match_info["id"]))
    if view is None:
        raise ApiError(404, "Операції немає")
    return view


async def _json(request: web.Request) -> dict[str, Any]:
    try:
        body = await request.json()
    except ValueError:
        raise ApiError(400, "Очікував JSON") from None
    if not isinstance(body, dict):
        raise ApiError(400, "Очікував JSON-об'єкт")
    return body


def _month_arg(text: str) -> tuple[int, int]:
    match = re.fullmatch(r"(\d{4})-(\d{2})", text)
    if match is None or not 1 <= int(match[2]) <= 12:
        raise ApiError(400, "Місяць у форматі РРРР-ММ")
    return int(match[1]), int(match[2])


_TAG = re.compile(r"<[^>]+>")


def _txn_json(view: logic.TxnView) -> dict[str, Any]:
    return {
        "id": view.id,
        "time": view.time,
        "amount": view.amount,
        "description": view.description,
        "account": view.account_name,
        "jar": view.is_jar,
        "hold": view.hold,
        "comment": view.comment,
        "status": view.status.value,
        "allocated": view.allocated,
        "partner": view.partner_account,
        "partner_description": view.partner_description,
        "allocations": [asdict(a) for a in view.allocations],
        "settlements": [asdict(s) for s in view.settlements],
        "suggested_category": view.suggested_category,
        # The bot's hints are Telegram HTML; the page shows plain text.
        "hint": html.unescape(_TAG.sub("", view.hint)) if view.hint else None,
    }
