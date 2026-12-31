"""The Mini App over HTTP: its static page under /app/ and a JSON API under /api/.

Every API request carries Telegram's signed launch data in the header
``Authorization: tma <initData>``; only the owner's passes (see auth.py). The
launch data is a bearer credential for a day, so it is never logged or echoed.

The API reuses the bot's logic: allocating here is exactly the same as
replying to a transaction message, and afterwards the bot brings its chat
messages for that transaction up to date (``WebApp.on_allocated``).
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import re
import sqlite3
import time
from collections.abc import Awaitable, Callable
from dataclasses import asdict, dataclass, field, replace
from datetime import date, datetime
from pathlib import Path
from typing import Any

from aiohttp import web

from kalyta import (
    assistant,
    changes,
    deduction,
    history,
    ocr,
    pdf,
    reading,
    receipt_files,
    receipt_text,
    receipts,
    wallet,
)
from kalyta.bot import logic
from kalyta.bot.parse import MissingPartError, ParseError, parse_allocation
from kalyta.categories import (
    CategoryExistsError,
    CategoryNotFoundError,
    categories,
    delete_category,
    get_category,
    merge_category,
    rename_category,
    set_counted,
    usage,
)
from kalyta.chat import Chat, Turn
from kalyta.ledger import (
    FUND_CURRENCY,
    AllocationState,
    CategoryKind,
    LedgerError,
    get_or_create_person,
    rename_transaction,
    save_draft_note,
)
from kalyta.local_model import LocalModel, ModelError, ModelRefusedError
from kalyta.money import parse_amount
from kalyta.mono.client import MAX_STATEMENT_WINDOW
from kalyta.question import Form
from kalyta.receipt_text import Item
from kalyta.settlements import errand, settlements, suggested_settlement
from kalyta.suggestions import ask, cached
from kalyta.transfers import automatic_top_ups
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
    " img-src 'self' data: blob:; base-uri 'none'; form-action 'none';"
    " frame-ancestors https://web.telegram.org"
)


@dataclass
class WebApp:
    conn: sqlite3.Connection
    bot_token: str
    owner_id: int | None
    # Called with the transaction id after every change made in the app.
    on_allocated: Callable[[int], None] = field(default=lambda _: None)
    # Called with the bot's message about a receipt that was changed or deleted here.
    on_receipt_changed: Callable[[int], None] = field(default=lambda _: None)
    # Called after queueing a history import; None when there is no monobank token.
    start_import: Callable[[], None] | None = None
    llm: LocalModel | None = None  # suggestions, if the owner runs a model
    on_receipt: Callable[[], None] = field(default=lambda: None)  # a photo is queued
    # Sends a kept file to the owner's chat under this name; None without the bot.
    send_file: Callable[[Path, str], Awaitable[None]] | None = None
    clock: Callable[[], float] = time.time
    chat: Chat = field(default_factory=Chat)  # the questions asked in the app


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
    r.add_get("/api/txns/{id:\\d+}/around", _api(_around))
    r.add_post("/api/txns/{id:\\d+}/allocate", _api(_allocate))
    r.add_post("/api/txns/{id:\\d+}/name", _api(_rename))
    r.add_post("/api/txns/{id:\\d+}/suggest", _api(_suggest))
    r.add_post("/api/txns/{id:\\d+}/cash", _api(_cash))
    r.add_get("/api/wallet", _api(_wallet))
    r.add_post("/api/wallet", _api(_change_wallet))
    r.add_get("/api/ask", _api(_chat))
    r.add_post("/api/ask", _api(_ask))
    r.add_get("/api/changes", _api(_changes))
    r.add_get("/api/receipts", _api(_receipts))
    r.add_get("/api/receipts/all", _api(_all_receipts))
    r.add_post("/api/receipts/files", _api(_choose_files))
    r.add_get("/api/receipts/trash", _api(_trash))
    r.add_post("/api/receipts/trash", _api(_empty_trash))
    r.add_get("/api/files/{id:\\d+}", _api(_file))
    r.add_post("/api/files/{id:\\d+}", _api(_change_file))
    r.add_get("/api/files/{id:\\d+}/picture", _api(_file_picture))
    r.add_post("/api/receipts/photo", _api(_receipt_photo))
    r.add_post("/api/receipts/qr", _api(_receipt_qr))
    r.add_get("/api/receipts/{id:\\d+}", _api(_receipt))
    r.add_post("/api/receipts/{id:\\d+}", _api(_save_receipt))
    r.add_post("/api/receipts/{id:\\d+}/name", _api(_rename_receipt))
    r.add_post("/api/receipts/{id:\\d+}/same", _api(_same_receipt))
    r.add_get("/api/categories", _api(_categories))
    r.add_post("/api/categories/{id:\\d+}", _api(_change_category))
    r.add_post("/api/stale", _api(_hide_stale))
    r.add_post("/api/names", _api(_add_name))
    r.add_get("/api/month", _api(_month))
    r.add_get("/api/month/category", _api(_month_category))
    r.add_get("/api/deduction", _api(_deduction))
    r.add_post("/api/deduction", _api(_set_deduction))
    r.add_post("/api/deduction/source", _api(_set_source))
    r.add_post("/api/deduction/reset", _api(_reset_overpaid))
    r.add_get("/api/people/{id:\\d+}", _api(_person))
    r.add_get("/api/funds/{id:\\d+}", _api(_fund))
    r.add_get("/api/import", _api(_import))
    r.add_post("/api/import", _api(_start_import))
    app.on_response_prepare.append(_headers)
    app.on_shutdown.append(_end_chat)


async def _end_chat(app: web.Application) -> None:
    await app[WEBAPP_KEY].chat.clear()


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

Handler = Callable[[web.Request, sqlite3.Connection], Awaitable[dict[str, Any] | web.Response]]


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
            answer = await handler(request, webapp.conn)
            return answer if isinstance(answer, web.Response) else web.json_response(answer)
        except ApiError as exc:
            return _error(exc.status, str(exc), **exc.extra)

    return wrapped


def _error(status: int, message: str, **extra: Any) -> web.Response:
    return web.json_response({"error": message, **extra}, status=status)


async def _overview(request: web.Request, conn: sqlite3.Connection) -> dict[str, Any]:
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
    cash = wallet.wallet(conn)
    return {
        "todo": pending,
        "asked": bool(request.app[WEBAPP_KEY].chat.turns),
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
        "import": _import_state(conn),
        "cash": None if cash is None else cash.balance,
        "version": changes.full_version(),
    }


async def _changes(_: web.Request, __: sqlite3.Connection) -> dict[str, Any]:
    """What is new in each version, in plain text."""
    return {
        "version": changes.full_version(),
        "releases": [
            {
                "version": r.version,
                "date": r.date,
                "sections": [{"title": title, "items": items} for title, items in r.sections()],
            }
            for r in changes.releases(changes.text())
        ],
    }


def _import_state(conn: sqlite3.Connection) -> dict[str, Any] | None:
    """The last history import in short; None when there was none."""
    tasks = history.latest(conn)
    if not tasks:
        return None
    whole = sum(t.started_from - t.since for t in tasks)
    done = sum(t.started_from - (t.since if t.status == "done" else t.done_to) for t in tasks)
    return {
        "running": any(t.status == "queued" for t in tasks),
        "requests_left": sum(t.requests_left for t in tasks),
        "percent": done * 100 // whole if whole else 100,
        "error": next((t.error for t in tasks if t.status == "failed"), None),
    }


async def _txns(request: web.Request, conn: sqlite3.Connection) -> dict[str, Any]:
    """?view=todo, or operations latest first: ?month=YYYY-MM, ?q=, ?open=1 (undecided), ?limit=."""
    query = request.query
    extra: dict[str, Any] = {}
    if query.get("view") == "todo":
        ids, total = logic.todo(conn, limit=MAX_ITEMS)
        hidden = logic.stale_hidden(conn)
        extra = {
            "stale": logic.stale_count(conn),
            "days": logic.todo_days(conn),
            "hidden": None if hidden is None else hidden - 1,  # within its day
        }
    else:
        ids, total = _search(
            conn,
            query.get("q", ""),
            query.get("month", ""),
            only_open=query.get("open") == "1",
            limit=_limit(request),
        )
        extra = {"months": _months(conn)}
    views = [logic.load_txn(conn, txn_id) for txn_id in ids]
    items = [_txn_json(view) for view in views if view is not None]
    return {"items": items, "total": total, **extra}


# The jar or cash side of an own transfer is not listed: it is in the card side's details.
_LISTED = (
    " FROM txn t JOIN account a ON a.id = t.account_id"
    " JOIN txn_allocation_status s ON s.txn_id = t.id"
    " WHERE NOT ((a.is_jar OR a.kind = 'cash') AND EXISTS (SELECT 1 FROM txn_link l"
    "            WHERE (l.out_txn_id = t.id OR l.in_txn_id = t.id)))"
)
# Everything a search looks in.
_TEXTS = (
    "t.description || ' ' || coalesce(t.title, '') || ' ' || coalesce(t.comment, '')"
    " || ' ' || coalesce(t.draft_note, '')"
    " || ' ' || coalesce((SELECT group_concat(al.note, ' ') FROM allocation al"
    "                     WHERE al.txn_id = t.id), '')"
    " || ' ' || coalesce((SELECT p.description FROM txn_link l JOIN txn p ON p.id ="
    "                     CASE WHEN l.out_txn_id = t.id THEN l.in_txn_id ELSE l.out_txn_id END"
    "                     WHERE l.out_txn_id = t.id OR l.in_txn_id = t.id), '')"
    " || ' ' || coalesce((SELECT group_concat(i.name, ' ') FROM receipt_item i"
    "                     JOIN receipt r ON r.id = i.receipt_id WHERE r.txn_id = t.id), '')"
)
_OPEN = f" AND s.status NOT IN ('balanced', 'cancelled') AND a.currency_code = {FUND_CURRENCY}"


def _search(
    conn: sqlite3.Connection, q: str, month: str, *, only_open: bool, limit: int | None
) -> tuple[list[int], int]:
    """Latest first. Automatic jar top-ups (round-ups, "1 %") are not listed:
    they are in the details of the payment that caused them, which a search
    for their wording finds."""
    where, args = "", ()
    if month:
        year, number = _month_arg(month)
        where, args = " AND t.time >= ? AND t.time < ?", logic.month_bounds(year, number)
    if only_open:
        where += _OPEN
    needle = " ".join(q.split()).casefold()
    # The texts of thousands of operations are read only when there is something to find in them.
    texts = _TEXTS if needle else "''"
    text = {
        int(r[0]): r[1].casefold()
        for r in conn.execute(
            f"SELECT t.id, {texts}" + _LISTED + where + " ORDER BY t.time DESC, t.id DESC", args
        )
    }
    # When asking for undecided ones a top-up is listed itself: it needs a decision.
    parent_of = {} if only_open else automatic_top_ups(conn)
    for child, parent in parent_of.items():
        if child in text and parent in text:
            text[parent] += " " + text.pop(child)
    hits = [txn_id for txn_id, haystack in text.items() if needle in haystack]
    return hits[:limit], len(hits)


def _months(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    """Months with operations, latest first, and how many in each are undecided."""
    counts: dict[str, int] = {}
    for time_, status, currency in conn.execute(
        "SELECT t.time, s.status, a.currency_code" + _LISTED + " ORDER BY t.time DESC"
    ):
        month = datetime.fromtimestamp(time_, logic.LOCAL_TZ).strftime("%Y-%m")
        undecided = status not in ("balanced", "cancelled") and currency == FUND_CURRENCY
        counts[month] = counts.get(month, 0) + undecided
    return [{"month": month, "open": n} for month, n in counts.items()]


async def _around(request: web.Request, conn: sqlite3.Connection) -> dict[str, Any]:
    """The list of operations where this one is: ?newer= and ?older= of them on each side."""
    view = _load(conn, request)
    ids, _ = _search(conn, "", "", only_open=False, limit=None)
    # Not listed themselves: the jar side of a transfer (its card side is) and an
    # automatic top-up, either side of it (the payment it came from is).
    row = conn.execute(
        "SELECT out_txn_id + in_txn_id - ? FROM txn_link WHERE ? IN (out_txn_id, in_txn_id)",
        (view.id, view.id),
    ).fetchone()
    parent_of = automatic_top_ups(conn)
    sides = [view.id] if row is None else [view.id, int(row[0])]
    shown = set(ids)
    focus = next((i for i in (*sides, *(parent_of.get(s) for s in sides)) if i in shown), None)
    if focus is None:
        raise ApiError(404, "Операції немає у виписці")
    at = ids.index(focus)
    first = max(0, at - _limit(request, "newer", 20))
    last = min(len(ids), at + 1 + _limit(request, "older", 20))
    views = [logic.load_txn(conn, txn_id) for txn_id in ids[first:last]]
    return {
        "focus": focus,
        "items": [_txn_json(v) for v in views if v is not None],
        "newer": first,
        "older": len(ids) - last,
    }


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
    parent_of = automatic_top_ups(conn)
    children = [
        logic.load_txn(conn, child) for child, parent in parent_of.items() if parent == view.id
    ]
    cause = logic.load_txn(conn, parent_of[view.id]) if view.id in parent_of else None
    proposal = logic.comment_split(conn, view.id)
    cash_role, at_bank = wallet.role(conn, view.id)
    undecided = view.status is AllocationState.UNALLOCATED
    sent = errand(conn, view.id) if undecided else None
    llm = request.app[WEBAPP_KEY].llm
    ready = cached(conn, llm, view.id) if undecided and llm is not None else None
    return {
        "txn": _txn_json(view),
        "cash": {"role": cash_role, "sure": at_bank},
        "text": logic.allocation_text(conn, view.id),
        "proposal": logic.comment_split_label(conn, proposal) if proposal else None,
        "choices": choices,
        "categories": tags,
        "top_ups": [_txn_json(c) for c in children if c is not None],
        "cause": None if cause is None else _txn_json(cause),
        "assistant": llm is not None,
        "suggestion": None if ready is None else asdict(ready),
        "errand": None if sent is None else asdict(sent),
        "receipt": None
        if (receipt := receipts.of_payment(conn, view.id)) is None
        else _receipt_json(conn, receipt),
    }


async def _allocate(request: web.Request, conn: sqlite3.Connection) -> dict[str, Any]:
    """One of:

    * {"fund_id": 3} — the whole amount, like a button; "note" and "tag" optional;
    * {"text": "мама 120; я"} — as in the bot;
    * {"proposal": true} — the split the payment's own comment spells out;
    * {"note": ..., "tag": ..., "part": 7} — change those of an allocated
      transaction, or of one part of it.

    A note for a transaction not allocated yet is kept even alone, until the
    allocation takes it over.

    An emergency fund also needs ``"confirmed": true``, as its bot button asks again.
    """
    view = _load(conn, request)
    body = await _json(request)
    note, tag = _short(body, "note"), _short(body, "tag")
    if note is not None:
        note = " ".join(note.split())
    undecided = view.status in (AllocationState.UNALLOCATED, AllocationState.UNBALANCED)
    if note is not None and undecided:
        save_draft_note(conn, view.id, note)
    try:
        if "fund_id" in body:
            fund_id = body["fund_id"]
            fund = logic.open_fund(conn, fund_id) if isinstance(fund_id, int) else None
            if fund is None:
                raise ApiError(400, "Такого фонду немає або він закритий")
            if fund.emergency and body.get("confirmed") is not True:
                raise ApiError(400, f"«{fund.name}» — на крайній випадок. Підтвердіть.")
            logic.allocate_whole(conn, view.id, fund.id, note=note or None, tag=tag or None)
        elif body.get("proposal") is True:
            proposal = logic.comment_split(conn, view.id)
            if not proposal:
                raise ApiError(400, "Коментар чи сума вже змінились")
            logic.apply(conn, view.id, proposal)
        elif "text" not in body and (note is not None or tag):
            if view.status is AllocationState.BALANCED:
                part = body.get("part")
                if part is not None and type(part) is not int:
                    raise ApiError(400, "part — число")
                logic.annotate(conn, view.id, note=note, tag=tag or None, part=part)
            elif tag or not undecided:
                raise ApiError(400, "Спершу розподіліть операцію")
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
    except MissingPartError as exc:
        choices = [{"label": a, "text": b} for a, b in logic.remainder_choices(conn)]
        missing = {"amount": exc.missing, "choices": choices}
        raise ApiError(400, str(exc), missing=missing) from None
    except (ParseError, LedgerError) as exc:
        raise ApiError(400, str(exc)) from None
    request.app[WEBAPP_KEY].on_allocated(view.id)
    updated = logic.load_txn(conn, view.id)
    assert updated is not None
    return {"txn": _txn_json(updated), "text": logic.allocation_text(conn, view.id)}


async def _rename(request: web.Request, conn: sqlite3.Connection) -> dict[str, Any]:
    """Body {"name": "..."}; an empty one brings back what the bank said."""
    view = _load(conn, request)
    rename_transaction(conn, view.id, _new_name(await _json(request)))
    request.app[WEBAPP_KEY].on_allocated(view.id)
    view = _load(conn, request)
    return {"name": view.description, "original": view.original}


async def _rename_receipt(request: web.Request, conn: sqlite3.Connection) -> dict[str, Any]:
    """The same for a receipt; one of a known payment shares its name."""
    receipt_id = int(request.match_info["id"])
    name = _new_name(await _json(request))
    try:
        receipts.rename(conn, receipt_id, name)
    except LedgerError:
        raise ApiError(404, "Цього чека вже немає") from None
    receipt = receipts.load(conn, receipt_id)
    assert receipt is not None
    if receipt.txn_id is None:
        _tell_of_receipt(request, receipt)
        return {"name": receipts.name(conn, receipt), "original": receipt.title and ""}
    request.app[WEBAPP_KEY].on_allocated(receipt.txn_id)
    view = logic.load_txn(conn, receipt.txn_id)
    assert view is not None
    return {"name": view.description, "original": view.original}


def _new_name(body: dict[str, Any]) -> str:
    name = _short(body, "name")
    if name is None or len(name) > receipt_text.MAX_NAME:
        raise ApiError(400, f"Потрібна назва, до {receipt_text.MAX_NAME} символів")
    return name


async def _cash(request: web.Request, conn: sqlite3.Connection) -> dict[str, Any]:
    """Body {"on": true}: this card operation is a cash withdrawal or deposit;
    {"on": false}: it is not after all, or delete an entry of the wallet."""
    view = _load(conn, request)
    on = (await _json(request)).get("on")
    if type(on) is not bool:
        raise ApiError(400, "Потрібне on")
    try:
        if on:
            wallet.link(conn, view.id)
            card = view.id
        else:
            card = wallet.remove(conn, view.id)
    except LedgerError:
        raise ApiError(400, "З цією операцією так не можна") from None
    request.app[WEBAPP_KEY].on_allocated(view.id if card is None else card)
    return {"txn": card}


async def _wallet(request: web.Request, conn: sqlite3.Connection) -> dict[str, Any]:
    """The cash there should be and the wallet's entries, latest first; ?limit=."""
    found = wallet.wallet(conn)
    if found is None:
        return {"on": False}
    ids = [
        r[0]
        for r in conn.execute(
            "SELECT id FROM txn WHERE account_id = ? ORDER BY time DESC, id DESC",
            (found.account_id,),
        )
    ]
    views = [logic.load_txn(conn, txn_id) for txn_id in ids[: _limit(request)]]
    return {
        "on": True,
        "balance": found.balance,
        "since": found.since,
        "items": [_txn_json(v) for v in views if v is not None],
        "total": len(ids),
    }


async def _change_wallet(request: web.Request, conn: sqlite3.Connection) -> dict[str, Any]:
    """One of:

    * {"open": "350"} — start with this much cash;
    * {"spent": "120,50"} or {"received": "500"}, with "what" and "date" (optional);
    * {"count": "340"} — what there really is;
    * {"close": true} — undo opening, while there are no entries.

    Answers {"txn": id} of the new entry, which waits for its allocation, or null.
    """
    body = await _json(request)
    now = int(request.app[WEBAPP_KEY].clock())
    txn = None
    try:
        if body.get("close") is True:
            wallet.close_wallet(conn)
        elif "open" in body:
            wallet.open_wallet(conn, _amount(body, "open"), now=now)
        elif "count" in body:
            txn = wallet.count(conn, _amount(body, "count"), now=now)
        else:
            key, sign = ("received", 1) if "received" in body else ("spent", -1)
            amount = _amount(body, key)
            day = _past_day(request, body) if body.get("date") else None
            what = _short(body, "what") or ""
            txn = logic.cash_entry_on(conn, sign * amount, what, day, now=now)
    except ParseError as exc:
        raise ApiError(400, str(exc)) from None
    except LedgerError:
        raise ApiError(400, "Так не вийде: гаманець уже змінився або сума нульова") from None
    return {"txn": txn}


def _amount(body: dict[str, Any], key: str) -> int:
    amount = parse_amount("".join((_short(body, key) or "").split()))
    if amount is None:
        raise ApiError(400, "Сума — число, напр. 350 або 120,50")
    return amount


async def _suggest(request: web.Request, conn: sqlite3.Connection) -> dict[str, Any]:
    """What the local model would choose; changes nothing."""
    llm = request.app[WEBAPP_KEY].llm
    if llm is None:
        raise ApiError(503, "Локальну модель не налаштовано (LMSTUDIO_URL)")
    view = _load(conn, request)
    try:
        found = await ask(conn, llm, view.id)
    except ModelRefusedError as exc:
        log.warning("no suggestion: %s", exc)
        raise ApiError(502, f"LM Studio відмовив ({exc.status}): {exc.reason}") from None
    except ModelError as exc:
        log.warning("no suggestion: %s", exc)
        raise ApiError(502, "Модель не відповіла: перевірте, чи ввімкнено LM Studio") from None
    return asdict(found)


def _turn_json(turn: Turn) -> dict[str, Any]:
    answer = None if turn.answer is None else asdict(replace(turn.answer, form=None))
    return {"id": turn.id, "question": turn.question, "answer": answer, "error": turn.error}


async def _chat(request: web.Request, _: sqlite3.Connection) -> dict[str, Any]:
    """The conversation; an "answer" of null with no "error" is still to come."""
    return {"chat": [_turn_json(t) for t in request.app[WEBAPP_KEY].chat.turns]}


async def _ask(request: web.Request, conn: sqlite3.Connection) -> dict[str, Any]:
    """Body {"question": "скільки я витратив на каву?"}, or {"clear": true}."""
    body = await _json(request)
    if body.get("clear") is True:
        await request.app[WEBAPP_KEY].chat.clear()
        return {"chat": []}
    asked = " ".join((_short(body, "question") or "").split())
    if not asked or len(asked) > assistant.MAX_QUESTION:
        raise ApiError(400, "Напишіть коротке запитання")
    webapp = request.app[WEBAPP_KEY]

    async def answer(question: str, before: Form | None) -> assistant.Answer:
        now = int(webapp.clock())
        return await assistant.ask(conn, webapp.llm, question, now=now, before=before)

    return _turn_json(await webapp.chat.ask(asked, answer))


def _receipt_json(conn: sqlite3.Connection, receipt: receipts.StoredReceipt) -> dict[str, Any]:
    keys = ("id", "txn_id", "status", "total", "printed_at", "exact_time", "title", "qr", "error")
    keys += ("links", "source")
    return {
        **{key: getattr(receipt, key) for key in keys},
        "shop": receipts.name(conn, receipt),
        "items": [asdict(i) for i in receipt.items],
        "version": _version(receipt),
        "files": [_file_json(f) for f in receipt_files.of_receipt(conn, receipt.id)],
    }


def _version(receipt: receipts.StoredReceipt) -> str:
    """Of what the owner checks: another one after an XML or a photo came."""
    said = repr((receipt.source, receipt.total, receipt.items))
    return hashlib.sha256(said.encode()).hexdigest()[:16]


def _file_json(file: receipt_files.File) -> dict[str, Any]:
    return {"id": file.id, "kind": file.kind, "size": file.size}


async def _receipts(_: web.Request, conn: sqlite3.Connection) -> dict[str, Any]:
    """Receipts still to be read or checked, and how the files are kept."""
    count, size = receipt_files.usage(conn)
    saved = conn.execute("SELECT count(*) FROM receipt WHERE status = 'saved'").fetchone()[0]
    return {
        "items": [_receipt_json(conn, r) for r in receipts.unsaved(conn)],
        "saved": saved,
        "files": {
            "keep": receipt_files.keeping(conn),
            "tidy": receipt_files.tidying(conn),
            "count": count,
            "size": size,
            "trash": len(receipt_files.trash(conn)),
        },
    }


async def _all_receipts(request: web.Request, conn: sqlite3.Connection) -> dict[str, Any]:
    """?q= in the names of the shop and the goods, ?month=2026-12, ?limit=; latest first."""
    needle = " ".join(request.query.get("q", "").split()).casefold()
    month, limit = request.query.get("month", ""), _query_id(request, "limit") or 100
    since, until = logic.month_bounds(*_month_arg(month)) if month else (0, 1 << 62)
    months: dict[str, None] = {}
    found = []
    for r in conn.execute(
        "SELECT r.id, t.id AS txn_id, t.time, t.shown, -t.amount AS total,"
        " t.shown || ' ' || t.description || ' ' || coalesce(r.shop, '') || ' ' || coalesce("
        "   (SELECT group_concat(i.name, ' ') FROM receipt_item i WHERE i.receipt_id = r.id), '')"
        "   AS texts,"
        " (SELECT count(*) FROM receipt_file_of o WHERE o.receipt_id = r.id) AS files,"
        " (SELECT count(*) FROM receipt_item i WHERE i.receipt_id = r.id) AS bought"
        " FROM receipt r JOIN txn t ON t.id = r.txn_id WHERE r.status = 'saved'"
        " ORDER BY t.time DESC, r.id DESC"
    ):
        months[datetime.fromtimestamp(r["time"], logic.LOCAL_TZ).strftime("%Y-%m")] = None
        if since <= r["time"] < until and needle in r["texts"].casefold():
            keys = ("id", "txn_id", "time", "total", "files", "bought")
            found.append({**{k: r[k] for k in keys}, "shop": r["shown"]})
    return {"items": found[:limit], "total": len(found), "months": list(months)}


async def _choose_files(request: web.Request, conn: sqlite3.Connection) -> dict[str, Any]:
    """Body {"keep": true} and/or {"tidy": true}. Files kept already stay either way."""
    body = await _json(request)
    chosen = {
        key: body[name]
        for name, key in (("keep", receipt_files.KEEP), ("tidy", receipt_files.TIDY))
        if name in body
    }
    if not chosen or not all(isinstance(v, bool) for v in chosen.values()):
        raise ApiError(400, "keep, tidy — так чи ні")
    if chosen.get(receipt_files.KEEP):
        try:
            receipt_files.folder(conn).mkdir(mode=0o750, exist_ok=True)
        except OSError:
            log.exception("no place for the files of receipts")
            raise ApiError(503, "Сервер не може створити теку для файлів") from None
    for key, on in chosen.items():
        receipt_files.choose(conn, key, on)
    return await _receipts(request, conn)


async def _trash(_: web.Request, conn: sqlite3.Connection) -> dict[str, Any]:
    return {
        "days": receipt_files.TRASH // 86400,
        "items": [
            {
                **_file_json(f),
                "until": (f.deleted_at or 0) + receipt_files.TRASH,
                "whole": "receipts" not in f.was,  # the receipt was deleted, not only its file
                **{key: f.was.get(key) for key in ("name", "total", "at")},
            }
            for f in receipt_files.trash(conn)
        ],
    }


async def _empty_trash(request: web.Request, conn: sqlite3.Connection) -> dict[str, Any]:
    """Body {"empty": true}: for good."""
    if (await _json(request)).get("empty") is not True:
        raise ApiError(400, "Нічого робити")
    receipt_files.purge(conn, receipt_files.trash(conn))
    return await _trash(request, conn)


def _load_file(request: web.Request, conn: sqlite3.Connection) -> receipt_files.File:
    file = receipt_files.load(conn, int(request.match_info["id"]))
    if file is None:
        raise ApiError(404, "Цього файлу вже немає")
    return file


async def _file(request: web.Request, conn: sqlite3.Connection) -> dict[str, Any]:
    file = _load_file(request, conn)
    return {
        **_file_json(file),
        "deleted": file.deleted_at is not None,
        "name": _file_name(conn, file).rpartition(".")[0],
        "receipts": receipt_files.receipts_of(conn, file.id),
    }


def _file_name(conn: sqlite3.Connection, file: receipt_files.File) -> str:
    of = receipt_files.receipts_of(conn, file.id)
    first = receipts.load(conn, of[0]) if of else None
    shop = file.was.get("name") if first is None else receipts.name(conn, first)
    at = file.was.get("at") if first is None else first.printed_at
    day = f"{datetime.fromtimestamp(at, logic.LOCAL_TZ):%Y-%m-%d}" if at else ""
    called = re.sub(r'[\\/:*?"<>|\x00-\x1f]+', " ", f"Чек {day} {shop or ''}")
    return f"{' '.join(called.split())}.{file.kind}"


async def _file_picture(request: web.Request, conn: sqlite3.Connection) -> web.Response:
    file = _load_file(request, conn)
    try:
        data = await asyncio.to_thread(receipt_files.path(conn, file).read_bytes)
        picture, kind = await asyncio.to_thread(reading.preview, data, file.kind)
    except (OSError, ocr.OcrError) as exc:
        log.warning("a receipt's file could not be shown: %s", type(exc).__name__)
        raise ApiError(404, "Цей файл не показати, лише надіслати в чат") from None
    return web.Response(body=picture, content_type=kind)


async def _change_file(request: web.Request, conn: sqlite3.Connection) -> dict[str, Any]:
    """Body {"do": "send" | "read" | "delete" | "restore" | "purge"}; "read" anew needs
    "receipt" as well."""
    file, webapp, body = _load_file(request, conn), request.app[WEBAPP_KEY], await _json(request)
    match body.get("do"):
        case "send" if webapp.send_file is not None:
            try:
                await webapp.send_file(receipt_files.path(conn, file), _file_name(conn, file))
            except Exception as exc:  # Telegram's, or the disk's
                log.warning("a receipt's file could not be sent: %s", type(exc).__name__)
                raise ApiError(502, "Не вдалося надіслати файл у чат") from None
            return {}
        case "read" if body.get("receipt") in receipt_files.receipts_of(conn, file.id):
            try:
                receipts.read_again(conn, file, body["receipt"])
            except (OSError, LedgerError):
                raise ApiError(400, "Цей файл не перечитати") from None
            webapp.on_receipt()
            return {}
        case "delete" if file.deleted_at is None:
            receipts.throw_file(conn, file.id)
            return {}
        case "restore" if file.deleted_at is not None:
            try:
                receipt_id, queued = receipts.restore(conn, file)
            except (OSError, LedgerError):
                raise ApiError(400, "Не вдалося відновити цей файл") from None
            if queued:
                webapp.on_receipt()
            receipt = receipts.load(conn, receipt_id)
            if receipt is not None and receipt.status == "saved" and receipt.txn_id is not None:
                webapp.on_allocated(receipt.txn_id)
            return {"receipt": receipt_id}
        case "purge" if file.deleted_at is not None:
            receipt_files.purge(conn, [file])
            return {}
    raise ApiError(400, "Цього з файлом не зробити")


async def _receipt(request: web.Request, conn: sqlite3.Connection) -> dict[str, Any]:
    """What was read, and the payments it may belong to unless that is known."""
    wanted = int(request.match_info["id"])
    receipt = receipts.load(conn, wanted) or receipts.load(conn, receipts.current_id(conn, wanted))
    if receipt is None:
        raise ApiError(404, "Цього чека вже немає")
    fixed = receipt.txn_id is not None
    ids = [receipt.txn_id] if receipt.txn_id is not None else receipts.matches(conn, receipt)
    views = [logic.load_txn(conn, txn_id) for txn_id in ids[:10]]
    cash = wallet.wallet(conn)
    at = receipt.printed_at
    return {
        "receipt": _receipt_json(conn, receipt),
        "payments": [_txn_json(v) for v in views if v is not None],
        # Not on a card: it can be written down as paid out of the wallet.
        "cash": not fixed and cash is not None and (at is None or at >= cash.since),
        "similar": [
            {
                **{key: getattr(r, key) for key in ("id", "status", "total", "printed_at")},
                "shop": receipts.name(conn, r),
                "bought": [i.name for i in r.items],
            }
            for r in receipts.similar(conn, receipt)
        ],
    }


async def _same_receipt(request: web.Request, conn: sqlite3.Connection) -> dict[str, Any]:
    """{"with": 7, "same": true}: the owner says whether these two are one receipt."""
    receipt_id, body = int(request.match_info["id"]), await _json(request)
    other = body.get("with")
    if type(other) is not int or type(body.get("same")) is not bool:
        raise ApiError(400, "Потрібні with і same")
    before = [receipts.load(conn, i) for i in (receipt_id, other)]
    try:
        if body["same"]:
            receipt_id = receipts.merge(conn, receipt_id, other)
        else:
            receipts.tell_apart(conn, receipt_id, other)
    except LedgerError:
        raise ApiError(400, "Не вдалося: котрийсь із чеків уже змінився") from None
    for one in before:
        _tell_of_receipt(request, one)
    kept = receipts.load(conn, receipt_id)
    if kept is not None and kept.status == "saved" and kept.txn_id is not None:
        request.app[WEBAPP_KEY].on_allocated(kept.txn_id)  # it may name the goods better now
    return {"receipt": receipt_id}


def _tell_of_receipt(request: web.Request, receipt: receipts.StoredReceipt | None) -> None:
    if receipt is not None and receipt.message_id is not None:
        request.app[WEBAPP_KEY].on_receipt_changed(receipt.message_id)


async def _receipt_photo(request: web.Request, conn: sqlite3.Connection) -> dict[str, Any]:
    """The body is the photo or PDF; ?txn= of this payment, or ?receipt= another one of it."""
    txn_id, receipt_id = _query_id(request, "txn"), _query_id(request, "receipt")
    photo = bytearray()
    async for chunk in request.content.iter_chunked(64 * 1024):
        photo += chunk
        if len(photo) > receipts.MAX_PHOTO:
            raise ApiError(413, "Завеликий файл")
    if not photo:
        raise ApiError(400, "Файл порожній")
    if pdf.is_pdf(photo):
        if not pdf.available():
            raise ApiError(503, "На сервері немає poppler: apt install poppler-utils")
    elif not await asyncio.to_thread(ocr.available):
        raise ApiError(503, "На сервері немає tesseract: apt install tesseract-ocr-ukr")
    try:
        added = receipts.add_photo(conn, bytes(photo), txn_id=txn_id, receipt_id=receipt_id)
    except LedgerError:
        raise ApiError(400, "До цієї операції чек не додати") from None
    request.app[WEBAPP_KEY].on_receipt()
    return {"receipt": added}


async def _receipt_qr(request: web.Request, conn: sqlite3.Connection) -> dict[str, Any]:
    """Body {"text": what the code says}, and of what, if known: "txn": 5 or "receipt": 7."""
    body = await _json(request)
    txn_id, receipt_id = body.get("txn"), body.get("receipt")
    if any(i is not None and type(i) is not int for i in (txn_id, receipt_id)):
        raise ApiError(400, "txn і receipt — числа")
    text = _short(body, "text") or ""
    if receipt_text.parse_qr(text) is None:
        raise ApiError(400, "Це не QR-код фіскального чека")
    before = {r[0] for r in conn.execute("SELECT id FROM receipt")}
    try:
        receipt_id = receipts.add_qr(conn, text, txn_id=txn_id, receipt_id=receipt_id)
    except LedgerError:
        raise ApiError(400, "Чек на іншу суму, ніж цей платіж") from None
    receipt = receipts.load(conn, receipt_id)
    _tell_of_receipt(request, receipt)
    assert receipt is not None
    # The owner also scans to see whether a receipt is here already.
    return {"receipt": receipt_id, "known": receipt_id in before, "status": receipt.status}


async def _save_receipt(request: web.Request, conn: sqlite3.Connection) -> dict[str, Any]:
    """{"items": [{"name", "amount": "24,00", "quantity"}], "txn": 5} as the owner
    checked them; "txn": null for cash; "anyway": true when they do not add up;
    "version": of the receipt they were looking at, refused if it is another one now.
    Or {"delete": true}."""
    receipt_id = int(request.match_info["id"])
    body = await _json(request)
    if body.get("delete") is True:
        deleted = receipts.load(conn, receipt_id)
        receipts.delete(conn, receipt_id)
        _tell_of_receipt(request, deleted)
        if deleted is not None and deleted.txn_id is not None:
            request.app[WEBAPP_KEY].on_allocated(deleted.txn_id)  # it named what was bought
        return {"txn": None}
    listed, txn_id = body.get("items"), body.get("txn")
    if not isinstance(listed, list) or not all(isinstance(i, dict) for i in listed):
        raise ApiError(400, "Потрібні позиції чека")
    if txn_id is not None and type(txn_id) is not int:
        raise ApiError(400, "txn — число")
    now = receipts.load(conn, receipt_id)
    if (seen := body.get("version")) is not None and (now is None or _version(now) != seen):
        raise ApiError(409, "Чек щойно оновився. Перегляньте нове й збережіть ще раз")
    items = [
        Item(_short(i, "name") or "", _signed_amount(i), _short(i, "quantity") or None)
        for i in listed
    ]
    if not items or not all(i.name for i in items):
        raise ApiError(400, "Кожній позиції потрібна назва")
    try:
        paid = receipts.save(
            conn, receipt_id, items, txn_id=txn_id, anyway=body.get("anyway") is True
        )
    except receipts.MismatchError as exc:
        raise ApiError(400, "Сума позицій не збігається з платежем", missing=exc.missing) from None
    except wallet.BeforeWalletError:
        raise ApiError(400, "Тоді гаманця ще не було") from None
    except LedgerError:
        raise ApiError(400, "Не вдалося зберегти: чек чи платіж уже змінився") from None
    request.app[WEBAPP_KEY].on_allocated(paid)
    return {"txn": paid}


def _signed_amount(item: dict[str, Any]) -> int:
    """A discount is written with a minus."""
    text = _short(item, "amount") or ""
    unsigned = text.lstrip("-−")
    amount = _amount({"amount": unsigned}, "amount")
    return amount if unsigned == text else -amount


def _query_id(request: web.Request, key: str) -> int | None:
    text = request.query.get(key)
    if text is None:
        return None
    if not re.fullmatch(r"\d{1,12}", text):
        raise ApiError(400, f"{key} — число")
    return int(text)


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


async def _categories(_: web.Request, conn: sqlite3.Connection) -> dict[str, Any]:
    used = usage(conn)
    return {
        "items": [
            {
                "id": c.id,
                "name": c.name,
                "income": c.kind is CategoryKind.INCOME,
                "deduction": c.deduction,
                "used": used.get(c.id, 0),
            }
            for c in categories(conn)
        ]
    }


async def _change_category(request: web.Request, conn: sqlite3.Connection) -> dict[str, Any]:
    """Body {"name": "Кава"}, {"merge": 7} (into that one), or {"delete": true}."""
    category_id = int(request.match_info["id"])
    body = await _json(request)
    into = body.get("merge")
    try:
        if type(into) is int:
            merge_category(conn, category_id, into)
        elif body.get("delete") is True:
            delete_category(conn, category_id)
        else:
            name = _short(body, "name")
            if not name or not name.strip() or len(name) > 100:
                raise ApiError(400, "Потрібна назва")
            rename_category(conn, category_id, name)
    except CategoryNotFoundError:
        raise ApiError(404, "Такої категорії немає") from None
    except CategoryExistsError as exc:
        raise ApiError(400, f"«{exc.name}» вже є — об'єднайте їх") from None
    except LedgerError:
        raise ApiError(400, "Цю категорію так змінити не можна") from None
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
        "expense": [asdict(c) for c in totals.expense],
        "income": [asdict(c) for c in totals.income],
        "held": totals.held,
    }


async def _month_category(request: web.Request, conn: sqlite3.Connection) -> dict[str, Any]:
    """?month=YYYY-MM&kind=expense|income&id=3, without id: what has no category."""
    query = request.query
    year, number = _month_arg(query.get("month", ""))
    raw = query.get("id", "")
    if (raw and not re.fullmatch(r"\d{1,9}", raw)) or query.get("kind") not in (
        "expense",
        "income",
    ):
        raise ApiError(400, "Невідома категорія")
    category = get_category(conn, int(raw)) if raw else None
    if raw and category is None:
        raise ApiError(404, "Такої категорії немає")
    entries = logic.month_category(
        conn, year, number, category.id if category else None, income=query["kind"] == "income"
    )
    return {
        "name": category.name if category else "Без категорії",
        "month": logic.month_title(year, number),
        "total": sum(abs(e.amount) for e in entries),
        "entries": [asdict(e) for e in entries],
    }


async def _deduction(request: web.Request, conn: sqlite3.Connection) -> dict[str, Any]:
    """?period=payment (since the last one, the default) | current | previous | all.

    The current and the previous one are of the kind the owner pays by (a week, a month...).
    """
    st = deduction.status(conn)
    if st is None:
        return {"on": False}
    now = int(request.app[WEBAPP_KEY].clock())
    paid = deduction.payments(conn, st.config)
    every = st.config.period
    spans: dict[str, tuple[int, int | None]] = {
        "payment": (paid[0].time + 1 if paid else 0, None),
        "all": (0, None),
    }
    for back, key in enumerate(("current", "previous")):
        span = deduction.span(conn, st.config, now, back=back)
        if span is not None:
            spans[key] = span
    period = request.query.get("period", "payment")
    if period == "previous" and period not in spans:
        period = "current"  # its payment has just been taken back
    if period not in spans:
        raise ApiError(400, "Невідомий період")
    start, until = spans[period]
    since = start or st.config.since
    incomes = deduction.incomes(conn, st.config, since=since, until=until)
    skipped = deduction.skipped(conn, st.config, since=since, until=until)
    current, previous = deduction.PERIODS[every]
    income = sum(e.amount for e in incomes)
    early, early_income = deduction.before_start(conn, st.config)
    return {
        "on": True,
        "name": st.config.name,
        "tag": "_".join(st.config.name.split()),
        "percent": st.config.percent,
        "started": st.config.since,
        "early": {"count": early, "income": early_income},
        "due": st.due,
        "accrued": st.accrued,
        "paid": st.paid,
        "forgiven": st.forgiven,
        "reset": None if st.reset is None else st.reset - 1,  # within its day
        "overpaid": deduction.overpaid(conn, st.config, before=now + 1),
        "every": every,
        "period": period,
        "labels": {"current": current, "previous": previous if "previous" in spans else None},
        "since": since,
        "until": until,
        "income": income,
        "share": deduction.share(st.config, income),
        "incomes": [
            {**asdict(e), "share": deduction.share(st.config, e.amount)}
            for e in incomes[:MAX_ITEMS]
        ],
        "sources": [
            {"id": c.id, "name": c.name, "counted": c.counted}
            for c in categories(conn)
            if c.kind is CategoryKind.INCOME
        ],
        "skipped": [asdict(e) for e in skipped[:MAX_ITEMS]],
        "uncategorized": [asdict(e) for e in deduction.uncategorized(conn, st.config)[:MAX_ITEMS]],
        "payments": [asdict(e) for e in paid[:MAX_ITEMS]],
    }


async def _set_deduction(request: web.Request, conn: sqlite3.Connection) -> dict[str, Any]:
    """Body {"name": "Десятина", "percent": "10", "since": "2026-12-01",
    "every": "week"}: turn on or change."""
    body = await _json(request)
    name, percent, since, every = (
        _short(body, key) for key in ("name", "percent", "since", "every")
    )
    if not name or len(name) > 100:
        raise ApiError(400, "Потрібна назва")
    if every is not None and every not in deduction.PERIODS:
        raise ApiError(400, "Невідомий період")
    try:
        points = deduction.parse_percent(percent or "")
    except LedgerError:
        raise ApiError(400, "Відсоток — число від 0 до 100, напр. 10 або 2,5") from None
    try:
        start = datetime.strptime(since or "", "%Y-%m-%d").replace(tzinfo=logic.LOCAL_TZ)
    except ValueError:
        raise ApiError(400, "Вкажіть дату, з якої рахувати") from None
    try:
        deduction.enable(conn, name, points, since=int(start.timestamp()), period=every)
    except LedgerError:
        raise ApiError(400, f"«{name}» — категорія доходів, виберіть іншу назву") from None
    return {"ok": True}


async def _reset_overpaid(request: web.Request, conn: sqlite3.Connection) -> dict[str, Any]:
    """Body {"date": "2026-12-20"}: forget what was overpaid by the end of that day;
    {"date": null} takes it back."""
    body = await _json(request)
    cfg = deduction.config(conn)
    if cfg is None:
        raise ApiError(400, "Відрахування вимкнене")
    if "date" in body and body["date"] is None:
        deduction.set_reset(conn, None)
        return {"ok": True}
    now = int(request.app[WEBAPP_KEY].clock())
    day = _past_day(request, body)
    before = min(deduction.day_end(day), now + 1)  # a payment later today is not included
    if not deduction.overpaid(conn, cfg, before=before):
        raise ApiError(400, "Станом на цей день переплати не було")
    deduction.set_reset(conn, before)
    return {"ok": True}


async def _hide_stale(request: web.Request, conn: sqlite3.Connection) -> dict[str, Any]:
    """Body {"date": "2026-12-20"}: do not mention old undecided operations up to
    the end of that day; {"date": null} takes it back."""
    body = await _json(request)
    if "date" in body and body["date"] is None:
        logic.hide_stale(conn, None)
    else:
        logic.hide_stale(conn, deduction.day_end(_past_day(request, body)))
    return {"ok": True}


def _past_day(request: web.Request, body: dict[str, Any]) -> date:
    try:
        day = datetime.strptime(_short(body, "date") or "", "%Y-%m-%d").date()
    except ValueError:
        raise ApiError(400, "Вкажіть дату") from None
    now = request.app[WEBAPP_KEY].clock()
    if day > datetime.fromtimestamp(now, logic.LOCAL_TZ).date():
        raise ApiError(400, "Ця дата ще не настала")
    return day


async def _set_source(request: web.Request, conn: sqlite3.Connection) -> dict[str, Any]:
    """Body {"id": 20, "counted": true}: whether an income category counts."""
    body = await _json(request)
    category_id, counted = body.get("id"), body.get("counted")
    if type(category_id) is not int or type(counted) is not bool:
        raise ApiError(400, "Потрібні id і counted")
    try:
        set_counted(conn, category_id, counted)
    except LedgerError:
        raise ApiError(404, "Такої категорії доходів немає") from None
    return {"ok": True}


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


async def _fund(request: web.Request, conn: sqlite3.Connection) -> dict[str, Any]:
    """A fund's balance and what it is made of, latest first; ?limit=."""
    fund_id = int(request.match_info["id"])
    fund = next((f for f in logic.fund_choices(conn) if f.id == fund_id), None)
    if fund is None:
        raise ApiError(404, "Такого фонду немає або він закритий")
    now = int(request.app[WEBAPP_KEY].clock())
    opening, events = logic.fund_events(conn, fund_id, now=now)
    today = datetime.fromtimestamp(now, logic.LOCAL_TZ)
    start, end = logic.month_bounds(today.year, today.month)
    month = [e.amount + e.top_ups for e in events if start <= e.time < end]
    return {
        "name": fund.name,
        "emergency": fund.emergency,
        "balance": opening + sum(e.amount + e.top_ups for e in events),
        "opening": opening,
        "month": {"in": sum(a for a in month if a > 0), "out": sum(a for a in month if a < 0)},
        "events": [asdict(e) for e in events[: _limit(request)]],
        "total": len(events),
    }


async def _import(request: web.Request, conn: sqlite3.Connection) -> dict[str, Any]:
    tasks = history.latest(conn)
    return {
        "available": request.app[WEBAPP_KEY].start_import is not None,
        "running": any(t.status == "queued" for t in tasks),
        "requests_left": sum(t.requests_left for t in tasks),
        "window": MAX_STATEMENT_WINDOW,
        "accounts": [asdict(a) for a in history.accounts(conn)],
        "tasks": [asdict(t) for t in tasks],
    }


async def _start_import(request: web.Request, conn: sqlite3.Connection) -> dict[str, Any]:
    """Body {"since": "2026-01-01", "accounts": [1, 2]}, or {"stop": true}."""
    body = await _json(request)
    webapp = request.app[WEBAPP_KEY]
    if body.get("stop") is True:
        history.stop(conn)
        return await _import(request, conn)
    if webapp.start_import is None:
        raise ApiError(503, "На сервері не задано MONO_TOKEN")
    only = body.get("accounts")
    if not isinstance(only, list) or not only or not all(type(i) is int for i in only):
        raise ApiError(400, "Виберіть хоча б один рахунок")
    try:
        logic.start_import(conn, _short(body, "since") or "", now=int(webapp.clock()), only=only)
    except ParseError as exc:
        raise ApiError(400, str(exc)) from None
    webapp.start_import()
    return await _import(request, conn)


# --- helpers -----------------------------------------------------------------


def _limit(request: web.Request, key: str = "limit", default: int = MAX_ITEMS) -> int:
    limit = request.query.get(key, str(default))
    if not re.fullmatch(r"\d{1,5}", limit):
        raise ApiError(400, f"{key} — число")
    return int(limit)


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


def _short(body: dict[str, Any], key: str) -> str | None:
    value = body.get(key)
    if value is None:
        return None
    if not isinstance(value, str) or len(value) > MAX_TEXT:
        raise ApiError(400, "Задовгий текст")
    return value.strip()


def _month_arg(text: str) -> tuple[int, int]:
    match = re.fullmatch(r"(\d{4})-(\d{2})", text)
    if match is None or not 1 <= int(match[2]) <= 12:
        raise ApiError(400, "Місяць у форматі РРРР-ММ")
    return int(match[1]), int(match[2])


def _txn_json(view: logic.TxnView) -> dict[str, Any]:
    return {
        "id": view.id,
        "time": view.time,
        "amount": view.amount,
        "description": view.description,
        "original": view.original,
        "account": view.account_name,
        "balance": view.balance,
        "jar": view.is_jar,
        "hold": view.hold,
        "comment": view.comment,
        "note": view.draft_note,
        "counterparty": view.counterparty,
        "status": view.status.value,
        "allocated": view.allocated,
        "partner": view.partner_account,
        "partner_description": view.partner_description,
        "allocations": [asdict(a) for a in view.allocations],
        "settlements": [asdict(s) for s in view.settlements],
        "suggested_category": view.suggested_category,
        "bought": view.bought,
    }
