"""HTTP endpoint for monobank webhooks.

monobank checks the URL with a GET (must return 200) and then POSTs
``{"type": "StatementItem", "data": {"account": ..., "statementItem": {...}}}``.
It retries a failed delivery twice (after 60 s and 600 s) and disables the
webhook after the third failure, so:
  * anything we can never process (unknown account, malformed item) is
    acknowledged with 200 and logged: retrying would not help and would only
    get the webhook disabled; the daily reconciliation catches up regardless;
  * a local failure (database error) returns 500 so monobank retries.

The secret is part of the path, so the access log stays off.
"""

from __future__ import annotations

import hmac
import logging
import sqlite3
from collections.abc import Callable

from aiohttp import web

from kalyta.mono.models import MonoPayloadError, StatementItem
from kalyta.sync import refresh_opening_balance, upsert_statement_item
from kalyta.transfers import process_own_transfers

log = logging.getLogger(__name__)

MAX_BODY = 64 * 1024

CONN_KEY = web.AppKey("conn", sqlite3.Connection)
SECRET_KEY = web.AppKey("secret", str)
ON_CHANGE_KEY = web.AppKey("on_change", Callable[[], None])


def make_app(
    conn: sqlite3.Connection, secret: str, on_change: Callable[[], None] | None = None
) -> web.Application:
    app = web.Application(client_max_size=MAX_BODY)
    app[CONN_KEY] = conn
    app[SECRET_KEY] = secret
    app[ON_CHANGE_KEY] = on_change or (lambda: None)
    app.router.add_get("/healthz", _health)
    app.router.add_get("/mono/{secret}", _verify)
    app.router.add_post("/mono/{secret}", _receive)
    return app


def _authorised(request: web.Request) -> bool:
    given = request.match_info["secret"].encode()
    return hmac.compare_digest(given, request.app[SECRET_KEY].encode())


async def _health(_: web.Request) -> web.Response:
    return web.Response(text="ok")


async def _verify(request: web.Request) -> web.Response:
    if not _authorised(request):
        raise web.HTTPNotFound()
    return web.Response(text="ok")


async def _receive(request: web.Request) -> web.Response:
    if not _authorised(request):
        raise web.HTTPNotFound()
    try:
        payload = await request.json()
    except ValueError:
        log.error("webhook: body is not JSON, ignored")
        return web.Response(text="ignored")

    if not isinstance(payload, dict) or payload.get("type") != "StatementItem":
        log.warning("webhook: unsupported event type, ignored")
        return web.Response(text="ignored")
    data = payload.get("data")
    if not isinstance(data, dict) or not isinstance(data.get("account"), str):
        log.error("webhook: event without account, ignored")
        return web.Response(text="ignored")
    try:
        item = StatementItem.from_json(data.get("statementItem"))  # type: ignore[arg-type]
    except MonoPayloadError as exc:
        log.error("webhook: malformed statement item (%s), ignored", exc)
        return web.Response(text="ignored")

    conn = request.app[CONN_KEY]
    try:
        row = conn.execute(
            "SELECT id FROM account WHERE external_id = ? AND kind = 'bank'", (data["account"],)
        ).fetchone()
        if row is None:
            log.warning("webhook: operation for an unlinked account, ignored (run `accounts`)")
            return web.Response(text="ignored")
        result = upsert_statement_item(conn, row["id"], item)
        # The other half of a card <-> jar transfer may already be here.
        process_own_transfers(conn)
        refresh_opening_balance(conn, row["id"])
    except sqlite3.Error:
        log.exception("webhook: database error, asking monobank to retry")
        raise web.HTTPInternalServerError() from None
    log.info("webhook: operation %s on account %d", result.value, row["id"])
    request.app[ON_CHANGE_KEY]()
    return web.Response(text="ok")
