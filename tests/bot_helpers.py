"""Shared bot test helpers: a synthetic set of accounts and funds, a recording Bot."""

from __future__ import annotations

import asyncio
import datetime
import sqlite3
from typing import Any

import pytest
from aiogram import Bot
from aiogram.types import Message, Update

from kalyta.bot.app import BotContext, build_dispatcher
from kalyta.ledger import (
    FundKind,
    create_fund,
    create_person,
    ensure_self_person,
    personal_fund,
    set_account_fund,
)
from kalyta.mono import StatementItem
from kalyta.mono.models import MonoAccount, MonoJar
from kalyta.sync import link_accounts, upsert_statement_item
from tests.mono_fakes import account, item, jar

T0 = 1_900_000_000
OWNER = 100_000_001


@pytest.fixture
def w(conn: sqlite3.Connection) -> dict[str, int]:
    linked = link_accounts(
        conn,
        [
            MonoAccount.from_json(account("card")),
            MonoJar.from_json(jar("j-save", "Чорний день")),
            MonoAccount.from_json(account("eur", currency=978)),
        ],
    )
    card, save, eur = (x.local_id for x in linked)
    me = ensure_self_person(conn, "Я")
    personal = personal_fund(conn)
    set_account_fund(conn, card, personal)
    emergency = create_fund(conn, "Чорний день", me, FundKind.SAVINGS, emergency=True)
    set_account_fund(conn, save, emergency)
    brakes = create_fund(conn, "Гальма", create_person(conn, "Тато"), FundKind.TARGET)
    aunt = create_person(conn, "Тітка")
    return {
        "card": card,
        "save": save,
        "eur": eur,
        "me": me,
        "personal": personal,
        "emergency": emergency,
        "brakes": brakes,
        "aunt": aunt,
    }


def op(
    conn: sqlite3.Connection, account_id: int, op_id: str, t: int, amount: int, **kw: Any
) -> int:
    upsert_statement_item(conn, account_id, StatementItem.from_json(item(op_id, t, amount, **kw)))
    return conn.execute("SELECT id FROM txn WHERE external_id = ?", (op_id,)).fetchone()[0]


def allocations(
    conn: sqlite3.Connection, txn_id: int
) -> list[tuple[int, int, int | None, str | None]]:
    return [
        tuple(r)
        for r in conn.execute(
            "SELECT amount, fund_id, beneficiary_id, note FROM allocation"
            " WHERE txn_id = ? ORDER BY id",
            (txn_id,),
        )
    ]


class FakeBot(Bot):
    """Records Bot API calls instead of sending them."""

    def __init__(self) -> None:
        super().__init__("123456:" + "A" * 35)
        self.calls: list[tuple[str, str]] = []
        self.next_id = 900
        self.sent: list[int] = []  # ids of messages sent
        self.deleted: list[int] = []

    async def __call__(self, method: Any, request_timeout: int | None = None) -> Any:
        name = type(method).__name__
        self.calls.append((name, getattr(method, "text", None) or ""))
        if name == "DeleteMessage":
            self.deleted.append(method.message_id)
        if name in ("SendMessage", "EditMessageText"):
            self.next_id += 1
            if name == "SendMessage":
                self.sent.append(self.next_id)
            return Message.model_validate(
                {
                    "message_id": self.next_id,
                    "date": datetime.datetime.now(),
                    "chat": {"id": OWNER, "type": "private"},
                    "text": method.text or "x",
                }
            ).as_(self)
        return True


def update(
    n: int,
    *,
    user: int = OWNER,
    text: str | None = None,
    reply_to: int | None = None,
    data: str | None = None,
    message_id: int = 1,
) -> Update:
    sender = {"id": user, "is_bot": False, "first_name": "T"}
    chat = {"id": user, "type": "private"}
    now = datetime.datetime.now()
    if data is not None:
        message = {"message_id": message_id, "date": now, "chat": chat, "text": "x"}
        query = {
            "id": str(n),
            "from": sender,
            "chat_instance": "c",
            "data": data,
            "message": message,
        }
        return Update.model_validate({"update_id": n, "callback_query": query})
    msg: dict[str, Any] = {
        "message_id": 500 + n,
        "date": now,
        "chat": chat,
        "from": sender,
        "text": text,
    }
    if text and text.startswith("/"):
        msg["entities"] = [{"type": "bot_command", "offset": 0, "length": len(text.split()[0])}]
    if reply_to is not None:
        msg["reply_to_message"] = {"message_id": reply_to, "date": now, "chat": chat, "text": "x"}
    return Update.model_validate({"update_id": n, "message": msg})


def run_updates(conn: sqlite3.Connection, owner: int | None, *updates: Update) -> FakeBot:
    bot = FakeBot()
    ctx = BotContext(conn, owner)

    async def go() -> None:
        dp = build_dispatcher(ctx)
        for u in updates:
            await dp.feed_update(bot, u)

    asyncio.run(go())
    return bot
