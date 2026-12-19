"""aiogram wiring: commands, buttons, replies, and the notification loop.

The bot answers only its owner (TG_OWNER_ID). Messages from anyone else are
ignored; their sender id is logged so the owner can find their own id on the
first start.
"""

from __future__ import annotations

import asyncio
import contextlib
import itertools
import logging
import sqlite3
import time
from dataclasses import dataclass, field

from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.exceptions import (
    TelegramAPIError,
    TelegramBadRequest,
    TelegramNetworkError,
    TelegramServerError,
    TelegramUnauthorizedError,
)
from aiogram.filters import Command, CommandStart
from aiogram.types import (
    CallbackQuery,
    ForceReply,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)

from kalyta.bot import logic
from kalyta.bot.parse import ParseError, parse_allocation
from kalyta.ledger import AllocationState, LedgerError

log = logging.getLogger(__name__)

NOTIFY_INTERVAL = 30.0
MAX_FUND_BUTTONS = 8

HELP = (
    "Я пишу про кожну нову операцію. Розподілити її можна кнопкою (уся сума в один фонд)"
    " або відповіддю на повідомлення:\n"
    "<code>тітка 720 лампи, я 180</code>\n"
    "<code>гальма 4000, тусовка 1500, тижневики</code> — частина без суми забирає залишок\n"
    "Фонд «на крайній випадок» — з «!» після назви: <code>мрію! 200</code>\n\n"
    "/todo — що ще не розподілено (по одній, у тому самому повідомленні)\n"
    "/funds — баланси фондів"
)


@dataclass
class BotContext:
    conn: sqlite3.Connection
    owner_id: int | None
    wake: asyncio.Event = field(default_factory=asyncio.Event)
    # /todo queue messages: message id -> transactions skipped with "later".
    # In memory only: after a restart an old queue message acts like a plain one.
    queues: dict[int, set[int]] = field(default_factory=dict)
    # "split" prompt message id -> the transaction message it was opened from
    prompt_origin: dict[int, int] = field(default_factory=dict)


def keyboard(conn: sqlite3.Connection, txn_id: int) -> InlineKeyboardMarkup:
    funds = logic.fund_choices(conn)[:MAX_FUND_BUTTONS]
    buttons = [
        InlineKeyboardButton(
            text=("🛟 " if f.emergency else "") + f.name, callback_data=f"a:{txn_id}:{f.id}"
        )
        for f in funds
    ]
    rows = [buttons[i : i + 2] for i in range(0, len(buttons), 2)]
    rows.append(
        [
            InlineKeyboardButton(text="✂️ Розбити", callback_data=f"s:{txn_id}"),
            InlineKeyboardButton(text="⏭ Пізніше", callback_data=f"l:{txn_id}"),
        ]
    )
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _markup_for(conn: sqlite3.Connection, view: logic.TxnView) -> InlineKeyboardMarkup | None:
    return None if view.status is AllocationState.BALANCED else keyboard(conn, view.id)


async def send_txn(bot: Bot, ctx: BotContext, txn_id: int) -> None:
    assert ctx.owner_id is not None
    view = logic.load_txn(ctx.conn, txn_id)
    if view is None:
        return
    sent = await bot.send_message(
        ctx.owner_id, logic.render(view), reply_markup=_markup_for(ctx.conn, view)
    )
    logic.remember_message(ctx.conn, sent.chat.id, sent.message_id, txn_id)


async def _after_allocation(
    bot: Bot, ctx: BotContext, chat_id: int, txn_id: int, origin: int | None
) -> None:
    """Bring every message that shows this transaction up to date.

    ``origin`` is the transaction message the action came from: it loses its
    buttons and shows the result. Open /todo queues move on, since the
    transaction they show may be the one just allocated.
    """
    if origin is not None and origin not in ctx.queues:
        view = logic.load_txn(ctx.conn, txn_id)
        if view is not None:
            with contextlib.suppress(TelegramBadRequest):  # "message is not modified" etc.
                await bot.edit_message_text(
                    text=logic.render(view),
                    chat_id=chat_id,
                    message_id=origin,
                    reply_markup=_markup_for(ctx.conn, view),
                )
    for queue_id in list(ctx.queues):
        await _show_next(bot, ctx, chat_id, queue_id)


def _queue_text(ctx: BotContext, message_id: int) -> tuple[str, InlineKeyboardMarkup | None]:
    skipped = ctx.queues[message_id]
    ids, total = logic.todo(ctx.conn, limit=1, skip=skipped)
    if not ids:
        if total:
            return f"Пропущено {total} — /todo, щоб пройтись ще раз.", None
        return "Усе розподілено ✓", None
    view = logic.load_txn(ctx.conn, ids[0])
    assert view is not None
    header = f"📋 <b>Нерозподілених: {total}</b>"
    return f"{header}\n\n{logic.render(view)}", keyboard(ctx.conn, ids[0])


async def _show_next(bot: Bot, ctx: BotContext, chat_id: int, message_id: int) -> None:
    text, markup = _queue_text(ctx, message_id)
    if markup is None:
        ctx.queues.pop(message_id, None)
    else:
        txn_id = _txn_in(markup)
        logic.remember_message(ctx.conn, chat_id, message_id, txn_id)
    with contextlib.suppress(TelegramBadRequest):
        await bot.edit_message_text(
            text=text, chat_id=chat_id, message_id=message_id, reply_markup=markup
        )


def _txn_in(markup: InlineKeyboardMarkup) -> int:
    """The transaction a keyboard belongs to (every button carries it)."""
    data = markup.inline_keyboard[-1][0].callback_data or ""
    return int(data.split(":")[1])


def build_dispatcher(ctx: BotContext) -> Dispatcher:
    dp = Dispatcher()
    owner = Router(name="owner")
    owner.message.filter(F.from_user.id == ctx.owner_id)
    owner.callback_query.filter(F.from_user.id == ctx.owner_id)

    @owner.message(CommandStart())
    @owner.message(Command("help"))
    async def on_help(message: Message) -> None:
        await message.answer(HELP)

    @owner.message(Command("funds"))
    async def on_funds(message: Message) -> None:
        await message.answer(logic.funds_report(ctx.conn))

    @owner.message(Command("todo"))
    async def on_todo(message: Message) -> None:
        sent = await message.answer("…")
        ctx.queues[sent.message_id] = set()
        text, markup = _queue_text(ctx, sent.message_id)
        if markup is None:
            ctx.queues.pop(sent.message_id, None)
        else:
            logic.remember_message(ctx.conn, sent.chat.id, sent.message_id, _txn_in(markup))
        await sent.edit_text(text, reply_markup=markup)

    @owner.callback_query(F.data.startswith("a:") | F.data.startswith("e:"))
    async def on_fund(query: CallbackQuery, bot: Bot) -> None:
        kind, txn_raw, fund_raw = (query.data or "").split(":")
        txn_id, fund_id = int(txn_raw), int(fund_raw)
        fund = next((f for f in logic.fund_choices(ctx.conn) if f.id == fund_id), None)
        if fund is None:
            await query.answer("Фонд уже закритий", show_alert=True)
            return
        message = query.message if isinstance(query.message, Message) else None
        if fund.emergency and kind == "a" and message is not None:
            confirm = InlineKeyboardMarkup(
                inline_keyboard=[
                    [
                        InlineKeyboardButton(
                            text=f"🛟 Так, з «{fund.name}»", callback_data=f"e:{txn_id}:{fund_id}"
                        ),
                        InlineKeyboardButton(text="Ні", callback_data=f"x:{txn_id}"),
                    ]
                ]
            )
            await message.edit_reply_markup(reply_markup=confirm)
            await query.answer("Це фонд на крайній випадок — підтвердіть")
            return
        try:
            logic.allocate_whole(ctx.conn, txn_id, fund_id)
        except LedgerError as exc:
            await query.answer(str(exc), show_alert=True)
            return
        await query.answer(f"✓ {fund.name}")
        if message is not None:
            await _after_allocation(bot, ctx, message.chat.id, txn_id, message.message_id)

    @owner.callback_query(F.data.startswith("x:"))
    async def on_cancel(query: CallbackQuery) -> None:
        txn_id = int((query.data or "").split(":")[1])
        if isinstance(query.message, Message):
            await query.message.edit_reply_markup(reply_markup=keyboard(ctx.conn, txn_id))
        await query.answer()

    @owner.callback_query(F.data.startswith("s:"))
    async def on_split(query: CallbackQuery, bot: Bot) -> None:
        txn_id = int((query.data or "").split(":")[1])
        assert ctx.owner_id is not None
        prompt = await bot.send_message(
            ctx.owner_id,
            "Напишіть розподіл у відповідь, наприклад:\n<code>тітка 720 лампи, я 180</code>",
            reply_markup=ForceReply(input_field_placeholder="фонд або людина, сума, примітка"),
        )
        logic.remember_message(ctx.conn, prompt.chat.id, prompt.message_id, txn_id)
        if isinstance(query.message, Message):
            ctx.prompt_origin[prompt.message_id] = query.message.message_id
        await query.answer()

    @owner.callback_query(F.data.startswith("l:"))
    async def on_later(query: CallbackQuery, bot: Bot) -> None:
        txn_id = int((query.data or "").split(":")[1])
        message = query.message if isinstance(query.message, Message) else None
        if message is not None and message.message_id in ctx.queues:
            ctx.queues[message.message_id].add(txn_id)
            await _show_next(bot, ctx, message.chat.id, message.message_id)
            await query.answer()
            return
        await query.answer("Лишилось у /todo")

    @owner.message(F.reply_to_message & F.text)
    async def on_reply(message: Message, bot: Bot) -> None:
        assert message.reply_to_message is not None and message.text is not None
        txn_id = logic.txn_for_message(
            ctx.conn, message.chat.id, message.reply_to_message.message_id
        )
        if txn_id is None:
            await message.answer("Не знаю, до якої операції ця відповідь. Спробуйте /todo.")
            return
        try:
            logic.allocate_text(ctx.conn, txn_id, parse_allocation(message.text))
        except (ParseError, LedgerError) as exc:
            await message.reply(f"⚠️ {exc}")
            return
        view = logic.load_txn(ctx.conn, txn_id)
        if view is not None:
            await message.reply(logic.render(view))
        replied = message.reply_to_message.message_id
        origin: int | None = replied
        if replied in ctx.prompt_origin:
            # The prompt has done its job; removing it also ends the client's
            # "reply to" mode, which would otherwise stick to it.
            origin = ctx.prompt_origin.pop(replied)
            with contextlib.suppress(TelegramBadRequest):
                await bot.delete_message(message.chat.id, replied)
        await _after_allocation(bot, ctx, message.chat.id, txn_id, origin)

    @owner.message(F.text)
    async def on_text(message: Message) -> None:
        await message.answer(
            "Щоб розподілити операцію, відповідайте (reply) на її повідомлення. /help"
        )

    strangers = Router(name="strangers")

    @strangers.message()
    async def on_stranger(message: Message) -> None:
        user = message.from_user
        if user is not None and user.id == ctx.owner_id:
            return  # the owner sent something the bot does not handle (a photo, a sticker)
        log.info("message from a user who is not the owner: id=%s", user.id if user else "?")

    @strangers.callback_query()
    async def on_stranger_button(query: CallbackQuery) -> None:
        await query.answer()

    dp.include_router(owner)
    dp.include_router(strangers)
    return dp


async def notification_loop(bot: Bot, ctx: BotContext) -> None:
    """Announce new transactions; wakes on webhook deliveries and every 30 s."""
    while True:
        if ctx.owner_id is not None:
            try:
                for txn_id in logic.due_notifications(ctx.conn, now=int(time.time())):
                    await send_txn(bot, ctx, txn_id)
                    logic.mark_notified(ctx.conn, txn_id, at=int(time.time()))
            except TelegramAPIError as exc:
                log.warning("could not send a notification, will retry: %s", exc)
            except Exception:
                log.exception("notification loop error")
        ctx.wake.clear()
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(ctx.wake.wait(), timeout=NOTIFY_INTERVAL)


def make_bot(token: str) -> Bot:
    return Bot(token, default=DefaultBotProperties(parse_mode=ParseMode.HTML))


async def run_polling(bot: Bot, dp: Dispatcher) -> None:
    """Poll Telegram. Waits out outages at start-up; a rejected token disables only the bot.

    Returns normally when the bot cannot work (bad token), so the webhook keeps
    running; any other failure propagates and the service restarts.
    """
    for attempt in itertools.count():
        try:
            me = await bot.me()
            log.info("telegram bot @%s ready", me.username)
            break
        except TelegramUnauthorizedError:
            log.error("TG_BOT_TOKEN was rejected by Telegram: the bot is disabled")
            return
        except (TelegramNetworkError, TelegramServerError) as exc:
            wait = min(60, 5 * 2**attempt)
            log.warning("Telegram is not answering (%s), retrying in %ss", exc, wait)
            await asyncio.sleep(wait)
    await dp.start_polling(
        bot,
        handle_signals=False,
        close_bot_session=False,
        allowed_updates=dp.resolve_used_update_types(),
    )
