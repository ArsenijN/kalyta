"""aiogram wiring: commands, buttons, replies, and the notification loop.

The bot answers only its owner (TG_OWNER_ID). Messages from anyone else are
ignored; their sender id is logged so the owner can find their own id on the
first start.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import html
import io
import itertools
import logging
import sqlite3
import time
from collections.abc import Awaitable, Callable, Coroutine, Iterator, Sequence
from dataclasses import dataclass, field
from pathlib import Path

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
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.types import (
    BotCommand,
    CallbackQuery,
    ForceReply,
    FSInputFile,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InputProfilePhotoStatic,
    MenuButtonDefault,
    MenuButtonWebApp,
    Message,
    WebAppInfo,
)

from kalyta import (
    assistant,
    deduction,
    history,
    ocr,
    pdf,
    receipt_files,
    receipt_link,
    receipt_xml,
    receipts,
    settlements,
    signed,
    wallet,
)
from kalyta.bot import logic
from kalyta.bot.parse import ParseError, parse_allocation
from kalyta.ledger import (
    AllocationState,
    LedgerError,
    get_or_create_person,
)
from kalyta.local_model import LocalModel
from kalyta.money import format_money

log = logging.getLogger(__name__)

AVATAR = Path(__file__).parent / "assets" / "avatar.jpg"  # drawn in avatar.svg
NOTIFY_INTERVAL = 30.0
MAX_FUND_BUTTONS = 8
MAX_PENDING = 20

HELP = (
    "Я пишу про кожну нову операцію. Розподілити її можна кнопкою (уся сума в один фонд)"
    " або відповіддю на повідомлення:\n"
    "<code>гальма 4000, тусовка 1500, тижневики</code> — частина без суми забирає залишок\n"
    "Частку можна відсотком: <code>мама 50%, я</code>\n"
    "Уся сума собі, але з коментарем: <code>к: коментар</code> (або <code>я коментар</code>) —"
    " суму писати не треба. Так само можна додати коментар до вже розподіленої.\n"
    "Фонд «на крайній випадок» — з «!» після назви: <code>мрію! 200</code>\n\n"
    "<b>Розрахунки з людьми.</b> Ім'я людини замість фонду — це її розрахунок:"
    " гроші від неї, покупки для неї й повернення їй.\n"
    "<code>мама 170 продукти, я 40</code> — 170 з маминих грошей, 40 мої\n"
    "Подарунок чи покупка для когось без боргу — з особистих:"
    " <code>особисті 300 подарунок тітці</code>\n\n"
    "<b>Категорії</b> — хештегом у частині: <code>мама 113,50 хліб #продукти, я #кафе</code>."
    " Категорію я підставляю сам (за магазином і вашими попередніми рішеннями) — її видно"
    " рядком 🏷. Змінити вже розподілене: відповісти лише хештегом, <code>#кафе</code>.\n\n"
    "/app — застосунок: розподіл, баланси, звіти без зайвих повідомлень\n"
    "/guide — шпаргалка для типових випадків\n"
    "/todo — що ще не розподілено (по одній, у тому самому повідомленні)\n"
    "/funds — баланси фондів\n"
    "/month [місяць] — мої витрати й доходи за категоріями\n"
    "/ask запитання — «скільки я витратив на каву в листопаді?»; можна й без команди,"
    " якщо в кінці «?»\n"
    "/find текст — пошук за описом, коментарем, приміткою\n"
    "/debts [ім'я] — хто кому винен; з іменем — історія розрахунку\n"
    "/owe Ім'я сума [за що] — я винен без руху грошей (річ у розстрочку, старий борг)\n"
    "/owed Ім'я сума [за що] — мені винні без руху грошей\n"
    "/cash 120 кава — готівка з гаманця (якщо ви його ведете); без суми — скільки там має бути\n"
    "/categories — список категорій\n"
    "🧾 Фото чека (краще файлом, без стиснення) — прочитаю покупки й знайду платіж;"
    " відповіддю на операцію — додам саме до неї\n"
    "📄 XML чека із сайту ДПС (чи файл ЕЦП) — те саме, але точно, без помилок читання\n"
    "/tithe — десятина чи інше відрахування, якщо увімкнене\n"
    "/import дата — завантажити старіші платежі з monobank\n"
    "/remind 20:30 — щодня нагадувати про нерозподілене; /remind off — вимкнути"
)


GUIDE = (
    "<b>Шпаргалка: що писати</b> (відповіддю на операцію або через «✂️ Розбити»)\n\n"
    "🛒 Купили собі → кнопка «Особисті» (категорія підставиться сама)\n"
    "✏️ Собі, але з коментарем → <code>к: подарунок другу</code>\n"
    "🛒 Купили комусь, і він поверне → <code>мама 120 хліб, я</code>"
    " — 120 стане маминим боргом вам\n"
    "🎁 Купили комусь у подарунок → <code>особисті 300 подарунок тітці</code>\n"
    "💰 Оплата роботи, зарплата → <code>особисті #робота</code>\n"
    "📥 Людина скинула гроші на щось чи в борг → її ім'я: <code>мама</code>\n"
    "📤 Повернули людині гроші чи віддали борг → її ім'я\n"
    "💵 Людина дала вам готівку (картка не бачить) → <code>/owe Ім'я сума</code>\n"
    "💵 Ви дали людині готівку → <code>/owed Ім'я сума</code>\n"
    "💵 Якщо ведете «Гаманець», то замість цих двох: <code>/cash +100</code> чи"
    " <code>/cash 100</code>, далі — ім'я людини\n"
    "📱 Річ у розстрочку → один раз <code>/owe Ім'я повна_сума за що</code>,"
    " далі кожен платіж — її ім'я\n"
    "🏦 Зняли з банки на ціль → кнопка фонду цілі (напр. «Підписки»)\n"
    "🙏 Десятина, пожертва → <code>я 20 #десятина, я 130 #цдака</code>\n"
    "↩️ Повернення за покупку → так само, як саму покупку\n\n"
    "<b>Як читати розрахунок:</b> «ви винні» — у вас гроші людини; «винні вам» — навпаки."
    " /debts ім'я — історія з балансом після кожного запису.\n"
    "<b>Помилились?</b> Відповідайте на операцію ще раз — розподіл заміниться."
    " Помилковий /owe гасить /owed на ту саму суму (і навпаки).\n"
    "Підказки під операціями: /hints off — вимкнути."
)


COMMANDS = (
    ("app", "Відкрити застосунок"),
    ("todo", "Що ще не розподілено"),
    ("funds", "Баланси фондів"),
    ("month", "Витрати й доходи за місяць"),
    ("ask", "Спитати: скільки я витратив на каву?"),
    ("find", "Пошук операцій"),
    ("debts", "Хто кому винен"),
    ("guide", "Шпаргалка: як позначати різні випадки"),
    ("owe", "Я винен / отримав від людини готівку: Ім'я сума"),
    ("owed", "Мені винні / дав людині готівку: Ім'я сума"),
    ("cash", "Гаманець: 120 кава — витратили, +500 — отримали"),
    ("categories", "Категорії"),
    ("tithe", "Відрахування (десятина)"),
    ("import", "Завантажити старіші платежі"),
    ("remind", "Щоденне нагадування про нерозподілене"),
    ("help", "Як розподіляти"),
)


# What an empty chat with the bot says, and the line under its name in the profile.
DESCRIPTION = (
    "Калита — облік особистих фінансів на основі monobank.\n\n"
    "Я повідомляю про кожну операцію, а ви кажете, чиї це гроші й на що:"
    " особисті, ціль, борг людині чи її покупка. Баланси фондів, розрахунки"
    " «хто кому винен», категорії й звіти за місяць — тут і в застосунку.\n\n"
    "Працюю лише для свого власника."
)
SHORT_DESCRIPTION = "Облік особистих фінансів: чиї гроші й на що. monobank + фонди + розрахунки."


async def publish_commands(bot: Bot, ctx: BotContext | None = None) -> None:
    """The command menu and the menu button; a failure only costs the menu.

    /tithe is listed only while the deduction is on, /app only with a Mini App
    URL, which also becomes the owner's menu button.
    """
    tithe = ctx is not None and deduction.config(ctx.conn) is not None
    app_url = ctx.app_url if ctx is not None else None
    hidden = {"tithe"} if not tithe else set()
    if app_url is None:
        hidden.add("app")
    shown = [(c, d) for c, d in COMMANDS if c not in hidden]
    try:
        await bot.set_my_commands([BotCommand(command=c, description=d) for c, d in shown])
        await bot.set_my_description(DESCRIPTION)
        await bot.set_my_short_description(SHORT_DESCRIPTION)
        if ctx is not None:
            await _publish_avatar(bot, ctx.conn)
        if ctx is not None and ctx.owner_id is not None:
            button: MenuButtonWebApp | MenuButtonDefault = (
                MenuButtonDefault()
                if app_url is None
                else MenuButtonWebApp(text="Калита", web_app=WebAppInfo(url=app_url))
            )
            await bot.set_chat_menu_button(chat_id=ctx.owner_id, menu_button=button)
    except TelegramAPIError as exc:
        log.warning("could not publish the command menu: %s", exc)


async def _publish_avatar(bot: Bot, conn: sqlite3.Connection) -> None:
    """Upload the profile photo once per version of the file (each upload is a new photo)."""
    digest = hashlib.sha256(AVATAR.read_bytes()).hexdigest()
    row = conn.execute("SELECT value FROM setting WHERE key = 'bot.avatar_sha256'").fetchone()
    if row is not None and row[0] == digest:
        return
    try:
        await bot.set_my_profile_photo(photo=InputProfilePhotoStatic(photo=FSInputFile(AVATAR)))
    except TelegramAPIError as exc:  # retried on the next start; the menu still goes out
        log.warning("could not update the bot's profile photo: %s", exc)
        return
    conn.execute(
        "INSERT INTO setting (key, value) VALUES ('bot.avatar_sha256', ?)"
        " ON CONFLICT (key) DO UPDATE SET value = excluded.value",
        (digest,),
    )
    log.info("bot profile photo updated")


def app_listener(bot: Bot, ctx: BotContext) -> Callable[[int], None]:
    """What the Mini App calls after a change: the chat catches up in the background."""

    async def refresh(txn_id: int) -> None:
        assert ctx.owner_id is not None
        await _after_allocation(bot, ctx, ctx.owner_id, txn_id, None)
        receipt = receipts.of_payment(ctx.conn, txn_id)
        if receipt is not None and receipt.message_id is not None:
            await _refresh_receipt(bot, ctx, receipt.message_id)

    return _in_background(ctx, refresh)


def receipt_listener(bot: Bot, ctx: BotContext) -> Callable[[int], None]:
    """The same for a receipt changed or deleted, by the bot's message about it."""

    async def refresh(message_id: int) -> None:
        await _refresh_receipt(bot, ctx, message_id)

    return _in_background(ctx, refresh)


def _in_background(
    ctx: BotContext, refresh: Callable[[int], Coroutine[None, None, None]]
) -> Callable[[int], None]:
    running: set[asyncio.Task[None]] = set()

    async def attempt(what: int) -> None:
        try:
            await refresh(what)
        except TelegramAPIError as exc:
            log.warning("could not update the chat after a change in the app: %s", exc)

    def changed(what: int) -> None:
        if ctx.owner_id is None:
            return
        task = asyncio.get_running_loop().create_task(attempt(what))
        running.add(task)
        task.add_done_callback(running.discard)

    return changed


@dataclass
class BotContext:
    conn: sqlite3.Connection
    owner_id: int | None
    wake: asyncio.Event = field(default_factory=asyncio.Event)
    # /todo queue messages: message id -> transactions skipped with "later".
    # In memory only: after a restart an old queue message acts like a plain one.
    queues: dict[int, set[int]] = field(default_factory=dict)
    # /todo queue message id -> how the previous item was allocated
    queue_notes: dict[int, str] = field(default_factory=dict)
    # "add this person?" offers: key -> name and the action to repeat once added
    pending: dict[int, PendingName] = field(default_factory=dict)
    pending_ids: Iterator[int] = field(default_factory=itertools.count)
    app_url: str | None = None  # the Mini App, when the service has a public URL
    # Called after queueing a history import; None when there is no monobank token.
    start_import: Callable[[], None] | None = None
    on_receipt: Callable[[], None] = field(default=lambda: None)  # a photo is queued
    llm: LocalModel | None = None  # helps to make out unusual questions


@dataclass(frozen=True, slots=True)
class PendingName:
    name: str
    create: Callable[[], object]  # adds the fund, the person or the category
    retry: Callable[[], Awaitable[None]]
    group: int  # the other choices offered for the same name


def keyboard(conn: sqlite3.Connection, txn_id: int) -> InlineKeyboardMarkup:
    funds = logic.fund_choices(conn)[:MAX_FUND_BUTTONS]
    buttons = [
        InlineKeyboardButton(
            text=("🛟 " if f.emergency else "") + f.name, callback_data=f"a:{txn_id}:{f.id}"
        )
        for f in funds
    ]
    rows = [buttons[i : i + 2] for i in range(0, len(buttons), 2)]
    suggested = settlements.suggested_settlement(conn, txn_id)
    if suggested is not None:
        rows.insert(
            0,
            [
                InlineKeyboardButton(
                    text=f"👤 {suggested.person}",
                    callback_data=f"a:{txn_id}:{suggested.fund_id}",
                )
            ],
        )
    elif (sent := settlements.errand(conn, txn_id)) is not None:
        label = f"👤 {sent.person} (перед цим {format_money(sent.amount, sign=True)})"
        data = f"a:{txn_id}:{sent.fund_id}"
        rows.insert(0, [InlineKeyboardButton(text=label, callback_data=data)])
    proposal = logic.comment_split(conn, txn_id)
    if proposal:
        label = "💬 " + logic.comment_split_label(conn, proposal)
        rows.insert(0, [InlineKeyboardButton(text=label, callback_data=f"c:{txn_id}")])
    if wallet.role(conn, txn_id) == (wallet.CashRole.CAN_LINK, True):
        rows.insert(0, [InlineKeyboardButton(text="💵 У гаманець", callback_data=f"w:{txn_id}")])
    rows.append(
        [
            InlineKeyboardButton(text="✂️ Розбити", callback_data=f"s:{txn_id}"),
            InlineKeyboardButton(text="⏭ Пізніше", callback_data=f"l:{txn_id}"),
        ]
    )
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _markup_for(conn: sqlite3.Connection, view: logic.TxnView) -> InlineKeyboardMarkup | None:
    done = view.status in (AllocationState.BALANCED, AllocationState.CANCELLED)
    return None if done else keyboard(conn, view.id)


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

    ``origin`` is the transaction message the action came from (None when it
    came from the Mini App). Every message announcing the transaction loses
    its buttons and shows the result. Open /todo queues move on, since the
    transaction they show may be the one just allocated; a queue the action
    came from says on top how the item was allocated.
    """
    # Prompts and asides of this transaction are done with, whichever way it was decided.
    await _delete(bot, chat_id, logic.take_asides(ctx.conn, chat_id, txn_id))
    view = logic.load_txn(ctx.conn, txn_id)
    if view is not None:
        if origin is not None and origin in ctx.queues:
            ctx.queue_notes[origin] = logic.result_summary(view)
        shown = {origin, *logic.txn_messages(ctx.conn, chat_id, txn_id)} - {None, *ctx.queues}
        for message_id in sorted(m for m in shown if m is not None):
            with contextlib.suppress(TelegramBadRequest):  # "message is not modified" etc.
                await bot.edit_message_text(
                    text=logic.render(view),
                    chat_id=chat_id,
                    message_id=message_id,
                    reply_markup=_markup_for(ctx.conn, view),
                )
    for queue_id in list(ctx.queues):
        await _show_next(bot, ctx, chat_id, queue_id)


async def _delete(bot: Bot, chat_id: int, message_ids: list[int]) -> None:
    for message_id in sorted(set(message_ids)):
        with contextlib.suppress(TelegramBadRequest):  # too old (48 h) or already gone
            await bot.delete_message(chat_id, message_id)


def _queue_text(ctx: BotContext, message_id: int) -> tuple[str, InlineKeyboardMarkup | None]:
    skipped = ctx.queues[message_id]
    note = ctx.queue_notes.get(message_id)
    top = f"{note}\n\n" if note else ""
    ids, total = logic.todo(ctx.conn, limit=1, skip=skipped)
    if not ids:
        if total:
            return f"{top}Пропущено {total} — /todo, щоб пройтись ще раз.", None
        return f"{top}Усе розподілено ✓{_stale_note(ctx)}", None
    view = logic.load_txn(ctx.conn, ids[0])
    assert view is not None
    header = f"📋 <b>Нерозподілених: {total}</b>"
    return f"{top}{header}\n\n{logic.render(view)}", keyboard(ctx.conn, ids[0])


def _stale_note(ctx: BotContext) -> str:
    stale = logic.stale_count(ctx.conn)
    if not stale:
        return ""
    return (
        f"\n<i>Старіших за {logic.todo_days(ctx.conn)} днів без розподілу: {stale} — я про них"
        " не нагадую. Знайти: /find або в застосунку.</i>"
    )


async def _show_next(bot: Bot, ctx: BotContext, chat_id: int, message_id: int) -> None:
    text, markup = _queue_text(ctx, message_id)
    if markup is None:
        ctx.queues.pop(message_id, None)
        ctx.queue_notes.pop(message_id, None)
    else:
        txn_id = _txn_in(markup)
        logic.remember_message(ctx.conn, chat_id, message_id, txn_id)
    with contextlib.suppress(TelegramBadRequest):
        await bot.edit_message_text(
            text=text, chat_id=chat_id, message_id=message_id, reply_markup=markup
        )


def _split_prompt(conn: sqlite3.Connection, txn_id: int) -> str:
    """Says which transaction is being split and the format; no made-up example,
    which reads like a suggestion for this very payment."""
    view = logic.load_txn(conn, txn_id)
    assert view is not None
    return (
        f"✂️ <b>{html.escape(view.description)} {format_money(view.amount, sign=True)}</b>\n"
        "Частини — через кому, кожна: хто або фонд, сума, коментар."
        " Замість суми можна відсоток (50%)."
        " Частина без суми забирає решту (<code>я</code> — решта ваша)."
    )


def _plain_amount(kop: int) -> str:
    """An amount as typed back into the bot: 2000000 -> "20000", 12350 -> "123,50"."""
    return f"{kop // 100}" + (f",{kop % 100:02d}" if kop % 100 else "")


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

    @owner.message(Command("app"))
    async def on_app(message: Message) -> None:
        if ctx.app_url is None:
            await message.answer("Застосунок не налаштовано: потрібна KALYTA_PUBLIC_URL (https).")
            return
        app = WebAppInfo(url=ctx.app_url)
        button = InlineKeyboardButton(text="📱 Відкрити Калиту", web_app=app)
        await message.answer(
            "Розподіл, баланси, розрахунки й звіти — у застосунку."
            " Він також відкривається кнопкою меню біля поля вводу.",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[[button]]),
        )

    @owner.message(Command("guide"))
    async def on_guide(message: Message) -> None:
        await message.answer(GUIDE)

    @owner.message(Command("hints"))
    async def on_hints(message: Message, command: CommandObject) -> None:
        arg = (command.args or "").strip().casefold()
        if arg not in ("on", "off"):
            state = "увімкнені" if logic.hints_on(ctx.conn) else "вимкнені"
            await message.answer(f"Підказки під операціями {state}. /hints on або /hints off")
            return
        logic.set_hints(ctx.conn, arg == "on")
        await message.answer("Підказки увімкнено" if arg == "on" else "Підказки вимкнено")

    @owner.message(Command("remind"))
    async def on_remind(message: Message, command: CommandObject) -> None:
        arg = (command.args or "").strip().casefold()
        if arg:
            try:
                logic.set_reminder(ctx.conn, None if arg == "off" else arg, now=int(time.time()))
            except ParseError as exc:
                await message.answer(str(exc))
                return
        at = logic.reminder(ctx.conn)
        await message.answer(
            "Нагадування вимкнене. Увімкнути: <code>/remind 20:30</code>"
            if at is None
            else f"Нагадую щодня о {at}, якщо є нерозподілене. Вимкнути: /remind off"
        )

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
        fund = logic.open_fund(ctx.conn, fund_id)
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

    @owner.callback_query(F.data.startswith("c:"))
    async def on_comment_split(query: CallbackQuery, bot: Bot) -> None:
        txn_id = int((query.data or "").split(":")[1])
        parts = logic.comment_split(ctx.conn, txn_id)
        if not parts:
            await query.answer("Коментар чи сума вже змінились", show_alert=True)
            return
        try:
            logic.apply(ctx.conn, txn_id, parts)
        except LedgerError as exc:
            await query.answer(str(exc), show_alert=True)
            return
        await query.answer("✓ Як у коментарі")
        if isinstance(query.message, Message):
            await _after_allocation(
                bot, ctx, query.message.chat.id, txn_id, query.message.message_id
            )

    @owner.callback_query(F.data.startswith("w:"))
    async def on_cash(query: CallbackQuery, bot: Bot) -> None:
        txn_id = int((query.data or "").split(":")[1])
        try:
            wallet.link(ctx.conn, txn_id)
        except LedgerError:
            await query.answer("Операція вже змінилась", show_alert=True)
            return
        await query.answer("✓ Готівка в гаманці")
        if isinstance(query.message, Message):
            await _after_allocation(
                bot, ctx, query.message.chat.id, txn_id, query.message.message_id
            )

    @owner.message(Command("cash"))
    async def on_cash_entry(message: Message, command: CommandObject, bot: Bot) -> None:
        if not command.args:
            await message.answer(logic.cash_report(ctx.conn))
            return
        try:
            txn_id = logic.cash_entry(ctx.conn, command.args, now=int(time.time()))
        except ParseError as exc:
            await message.answer(f"⚠️ {html.escape(str(exc))}")
            return
        await send_txn(bot, ctx, txn_id)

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
        # One prompt at a time, so an answer cannot land under an old one.
        await _delete(bot, ctx.owner_id, logic.take_prompts(ctx.conn, ctx.owner_id))
        prompt = await bot.send_message(
            ctx.owner_id,
            _split_prompt(ctx.conn, txn_id),
            reply_markup=ForceReply(input_field_placeholder="хто або фонд, сума, коментар"),
        )
        origin = query.message.message_id if isinstance(query.message, Message) else None
        logic.remember_message(
            ctx.conn,
            prompt.chat.id,
            prompt.message_id,
            txn_id,
            role=logic.MessageRole.PROMPT,
            origin=origin,
        )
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

    async def offer_new_person(
        message: Message,
        exc: logic.UnknownNameError,
        retry: Callable[[], Awaitable[None]],
        target: logic.MessageTarget | None = None,
    ) -> None:
        name = logic.person_name(exc.name)
        options: list[tuple[str, Callable[[], object]]] = []
        if exc.kind == "category" and target is not None:
            name, txn_id = logic.category_name(exc.name), target.txn_id
            options.append(
                (
                    f"➕ Нова категорія «{name}»",
                    lambda: logic.new_category(ctx.conn, name, txn_id),
                )
            )
            hint = "Якщо це нова категорія — додайте її."
        else:
            if target is not None:  # in an allocation a new name may be a fund, too
                options.append((f"➕ Новий фонд «{name}»", lambda: logic.new_fund(ctx.conn, name)))
                hint = (
                    "Фонд — гроші з певною метою (ваші чи чиїсь). Людина — розрахунок"
                    " «хто кому винен» із нею."
                )
            else:
                hint = "Якщо це людина, з якою ведеться розрахунок, — додайте її."
            options.append(
                (f"➕ Нова людина «{name}»", lambda: get_or_create_person(ctx.conn, name))
            )
        group = next(ctx.pending_ids)
        buttons = []
        for label, create in options:
            key = next(ctx.pending_ids)
            ctx.pending[key] = PendingName(name, create, retry, group)
            buttons.append([InlineKeyboardButton(text=label, callback_data=f"p:{key}")])
        while len(ctx.pending) > MAX_PENDING:  # unanswered offers: keep the newest
            del ctx.pending[next(iter(ctx.pending))]
        markup = InlineKeyboardMarkup(inline_keyboard=buttons)
        sent = await message.reply(f"⚠️ {html.escape(str(exc))}\n{hint}", reply_markup=markup)
        if target is not None:
            remember_aside(sent, target)

    def remember_aside(message: Message, target: logic.MessageTarget) -> None:
        logic.remember_message(
            ctx.conn,
            message.chat.id,
            message.message_id,
            target.txn_id,
            role=logic.MessageRole.ASIDE,
            origin=target.origin,
        )

    async def allocate_reply(
        bot: Bot, message: Message, target: logic.MessageTarget, text: str
    ) -> None:
        """Allocate from a text reply; on success the chat keeps only the transaction message."""
        try:
            logic.allocate_text(ctx.conn, target.txn_id, parse_allocation(text))
        except logic.UnknownNameError as exc:
            remember_aside(message, target)
            await offer_new_person(
                message, exc, lambda: allocate_reply(bot, message, target, text), target
            )
            return
        except (ParseError, LedgerError) as exc:
            remember_aside(message, target)
            remember_aside(await message.reply(f"⚠️ {html.escape(str(exc))}"), target)
            return
        # The prompt, the owner's text and any earlier errors have done their job.
        # Removing the prompt also ends the client's "reply to" mode on it.
        transient = {
            message.message_id,
            *logic.take_asides(ctx.conn, message.chat.id, target.txn_id),
        }
        for message_id in sorted(transient):
            with contextlib.suppress(TelegramBadRequest):  # too old, already gone
                await bot.delete_message(message.chat.id, message_id)
        await _after_allocation(bot, ctx, message.chat.id, target.txn_id, target.origin)

    @owner.message(F.text.func(receipt_link.is_link))
    async def on_receipt_link(message: Message) -> None:
        sent = await message.reply("🧾 Відкриваю посилання…")
        try:
            data = await receipt_link.fetch(message.text or "", limit=receipts.MAX_PHOTO)
        except receipt_link.LinkError:
            await sent.edit_text(
                "⚠️ За цим посиланням немає PDF чи зображення чека. Відкрийте його "
                "самі й надішліть сюди файл або знімок екрана."
            )
            return
        if refusal := await _cannot_read(is_pdf=pdf.is_pdf(data)):
            await sent.edit_text(refusal)
            return
        await sent.edit_text("🧾 Читаю чек…")
        await queue_receipt(message, sent, data)

    @owner.message(F.reply_to_message & F.text)
    async def on_reply(message: Message, bot: Bot) -> None:
        assert message.reply_to_message is not None and message.text is not None
        replied = message.reply_to_message.message_id
        target = logic.message_target(ctx.conn, message.chat.id, replied)
        if target is None:
            await message.answer("Не знаю, до якої операції ця відповідь. Спробуйте /todo.")
            return
        if target.role is logic.MessageRole.PROMPT:
            state = logic.allocation_status(ctx.conn, target.txn_id).state
            if state in (AllocationState.BALANCED, AllocationState.CANCELLED):
                # A leftover prompt the client attached the answer to: applying it
                # would silently redo a transaction that is already decided.
                await _delete(bot, message.chat.id, [replied])
                await message.reply(
                    "⚠️ Відповідь потрапила на стару підказку — до операції, яку вже"
                    " розподілено, тож я нічого не змінив. Відповідайте на потрібну операцію"
                    " (або «✂️ Розбити» ще раз)."
                )
                return
        await allocate_reply(bot, message, target, message.text)

    @owner.callback_query(F.data.startswith("p:"))
    async def on_new_person(query: CallbackQuery) -> None:
        pending = ctx.pending.pop(int((query.data or "").split(":")[1]), None)
        if pending is None:
            await query.answer("Це вже неактуально — напишіть ще раз", show_alert=True)
            return
        for key in [k for k, p in ctx.pending.items() if p.group == pending.group]:
            ctx.pending.pop(key)
        try:
            pending.create()
        except LedgerError as exc:
            await query.answer(str(exc), show_alert=True)
            return
        await query.answer(f"✓ {pending.name}")
        if isinstance(query.message, Message):
            with contextlib.suppress(TelegramBadRequest):
                await query.message.edit_text(f"➕ Додано: {html.escape(pending.name)}")
        await pending.retry()

    @owner.message(Command("debts"))
    async def on_debts(message: Message, command: CommandObject) -> None:
        if not command.args:
            await message.answer(logic.debts_report(ctx.conn))
            return
        try:
            person = logic.find_person(ctx.conn, command.args)
            await message.answer(logic.settlement_history(ctx.conn, person))
        except (ParseError, LedgerError) as exc:
            await message.answer(f"⚠️ {html.escape(str(exc))}")

    @owner.message(Command("month"))
    async def on_month(message: Message, command: CommandObject) -> None:
        try:
            year, month = logic.parse_month(command.args or "", now=int(time.time()))
        except ParseError as exc:
            await message.answer(f"⚠️ {html.escape(str(exc))}")
            return
        await message.answer(logic.month_report(ctx.conn, year, month))

    @owner.message(Command("find"))
    async def on_find(message: Message, command: CommandObject) -> None:
        await message.answer(logic.find_report(ctx.conn, command.args or ""))

    @owner.message(Command("categories"))
    async def on_categories(message: Message) -> None:
        await message.answer(logic.categories_report(ctx.conn))

    @owner.message(Command("tithe"))
    async def on_tithe(message: Message) -> None:
        await message.answer(logic.deduction_report(ctx.conn))

    @owner.message(Command("import"))
    async def on_import(message: Message, command: CommandObject) -> None:
        arg = (command.args or "").strip().casefold()
        if arg == "stop":
            history.stop(ctx.conn)
        elif arg:
            if ctx.start_import is None:
                await message.answer("Імпорт недоступний: на сервері не задано MONO_TOKEN.")
                return
            try:
                logic.start_import(ctx.conn, arg, now=int(time.time()))
            except ParseError as exc:
                await message.answer(f"⚠️ {html.escape(str(exc))}")
                return
            ctx.start_import()
        await message.answer(logic.import_report(ctx.conn))

    @owner.message(Command("owe", "owed"))
    async def on_debt(message: Message, command: CommandObject) -> None:
        i_owe = command.command == "owe"
        args = command.args or ""

        async def run() -> None:
            try:
                parts = parse_allocation(args)
                if len(parts) != 1 or not parts[0].name or parts[0].amount is None:
                    raise ParseError(f"Формат: /{command.command} Ім'я сума [за що]")
                part = parts[0]
                person = logic.find_person(ctx.conn, part.name)
                settlements.record_debt(
                    ctx.conn,
                    person,
                    part.amount,
                    i_owe=i_owe,
                    time=int(time.time()),
                    note=part.note,
                )
            except logic.UnknownNameError as exc:
                await offer_new_person(message, exc, run)
                return
            except (ParseError, LedgerError) as exc:
                await message.reply(f"⚠️ {html.escape(str(exc))}")
                return
            fund = settlements.settlement_fund(ctx.conn, person)
            (state,) = settlements.settlements(ctx.conn, fund_ids={fund})
            meaning = (
                "у вас гроші людини: отримали готівку чи взяли в борг"
                if i_owe
                else "людина винна вам: дали їй готівку чи вона взяла в борг"
            )
            await message.reply(
                f"Записав {format_money(part.amount)} — {meaning}.\n"
                + logic.settlement_line(state)
                + f"\n<i>Помилились — <code>/{'owed' if i_owe else 'owe'}"
                f" {html.escape(state.person)} {_plain_amount(part.amount)}"
                "</code> скасує.</i>"
            )

        await run()

    @owner.message(F.photo)
    @owner.message(_has_picture)
    @owner.message(_has_pdf)
    async def on_receipt_photo(message: Message, bot: Bot) -> None:
        if refusal := await _cannot_read(is_pdf=_has_pdf(message)):
            await message.answer(refusal)
            return
        picture = message.photo[-1] if message.photo else message.document
        assert picture is not None
        if (picture.file_size or 0) > receipts.MAX_PHOTO:
            await message.answer("Завеликий файл, спробуйте менший.")
            return
        photo = io.BytesIO()
        await bot.download(picture, destination=photo)
        sent = await message.reply("🧾 Читаю чек…")
        await queue_receipt(message, sent, photo.getvalue())

    async def queue_receipt(message: Message, sent: Message, data: bytes) -> None:
        """To be read; ``sent`` will then say what was on it."""
        target = None
        if message.reply_to_message is not None:
            replied = message.reply_to_message.message_id
            target = logic.message_target(ctx.conn, message.chat.id, replied)
        try:
            receipts.add_photo(
                ctx.conn,
                data,
                txn_id=None if target is None else target.txn_id,
                message_id=sent.message_id,
                sent_id=message.message_id,
            )
        except LedgerError:
            await sent.edit_text("⚠️ До цієї операції чек не додати: це не витрата.")
            return
        ctx.on_receipt()

    @owner.message(_has_xml)
    async def on_receipt_file(message: Message, bot: Bot) -> None:
        """A receipt from the tax service's site, XML or signed: nothing to recognize."""
        file = message.document
        assert file is not None
        found = None
        data = io.BytesIO()
        if (file.file_size or 0) <= receipt_xml.MAX_XML:
            await bot.download(file, destination=data)
            found = receipt_xml.parse(data.getvalue())
        if found is None and signed.content(data.getvalue()) is None:
            await message.reply(
                "⚠️ Це електронний підпис, але чека в ньому немає або файл пошкоджено."
                " Надішліть файл із кнопки «XML» на сайті ДПС."
            )
            return
        if found is None:
            await message.reply("⚠️ Це не схоже на XML чека про покупку із сайту ДПС.")
            return
        target = None
        if message.reply_to_message is not None:
            replied = message.reply_to_message.message_id
            target = logic.message_target(ctx.conn, message.chat.id, replied)
        try:
            receipt_id = receipts.add_xml(
                ctx.conn, found, txn_id=None if target is None else target.txn_id
            )
        except receipts.MismatchError:
            await message.reply("⚠️ Цей чек на іншу суму, ніж операція.")
            return
        except LedgerError:
            await message.reply("⚠️ До цієї операції чек не додати: це не витрата.")
            return
        receipt = receipts.load(ctx.conn, receipt_id)
        assert receipt is not None
        sent = await message.reply(
            logic.render_receipt(ctx.conn, receipt),
            reply_markup=None if receipt.status == "saved" else _receipt_keyboard(ctx, receipt),
        )
        receipts.set_message(ctx.conn, receipt_id, sent.message_id)
        if receipt.message_id is not None:  # the one about the photo has had its day
            await _refresh_receipt(bot, ctx, receipt.message_id)
        if receipt.status == "saved" and receipt.txn_id is not None:  # it names what was bought
            await _after_allocation(bot, ctx, message.chat.id, receipt.txn_id, None)
        written = await receipt_files.store(ctx.conn, data.getvalue())
        if written is None or not receipt_files.link(ctx.conn, written, [receipt_id]):
            return
        if receipt_files.tidying(ctx.conn):
            await _delete(bot, message.chat.id, [message.message_id])

    @owner.callback_query(F.data.startswith("r:"))
    async def on_receipt_saved(query: CallbackQuery, bot: Bot) -> None:
        """The receipt as it was read belongs to this payment."""
        _, receipt_id, txn_id = (query.data or "").split(":")
        receipt = receipts.load(ctx.conn, int(receipt_id))
        if receipt is None or not receipt.ready:
            await query.answer("Це вже неактуально", show_alert=True)
            return
        try:
            receipts.save(ctx.conn, receipt.id, receipt.items, txn_id=int(txn_id))
        except LedgerError:
            await query.answer("Не вдалося: перевірте чек у застосунку", show_alert=True)
            return
        await query.answer("✓ Чек додано")
        if isinstance(query.message, Message):
            saved = receipts.load(ctx.conn, receipt.id)
            assert saved is not None
            with contextlib.suppress(TelegramBadRequest):
                await query.message.edit_text(logic.render_receipt(ctx.conn, saved))
            await _after_allocation(bot, ctx, query.message.chat.id, int(txn_id), None)

    async def answer_question(message: Message, asked: str) -> None:
        found = await assistant.ask(ctx.conn, ctx.llm, asked, now=int(time.time()))
        await message.answer(assistant.render(asked, found))

    @owner.message(Command("ask"))
    async def on_ask(message: Message, command: CommandObject) -> None:
        asked = " ".join((command.args or "").split())
        if not asked or len(asked) > assistant.MAX_QUESTION:
            await message.answer("Наприклад: <code>/ask скільки я витратив на каву?</code>")
            return
        await answer_question(message, asked)

    @owner.message(F.text)
    async def on_text(message: Message) -> None:
        asked = " ".join((message.text or "").split())
        if asked.endswith("?") and len(asked) <= assistant.MAX_QUESTION:
            await answer_question(message, asked)
            return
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


async def _cannot_read(*, is_pdf: bool) -> str | None:
    """What the server lacks to read this kind of receipt."""
    if is_pdf:
        if not pdf.available():
            return "Читати PDF нічим: на сервері потрібен <code>apt install poppler-utils</code>"
    elif not await asyncio.to_thread(ocr.available):
        return "Читати чеки нічим: на сервері потрібен <code>apt install tesseract-ocr-ukr</code>"
    return None


def _has_picture(message: Message) -> bool:
    file = message.document
    if file is None:
        return False
    # Telegram does not know the type of the newer ones everywhere.
    kinds = (".jpg", ".jpeg", ".png", ".webp", ".avif", ".heic", ".heif", ".qoi")
    known = (file.file_name or "").lower().endswith(kinds)
    return known or (file.mime_type or "").startswith("image/")


def _has_pdf(message: Message) -> bool:
    file = message.document
    if file is None:
        return False
    return (file.file_name or "").lower().endswith(".pdf") or file.mime_type == "application/pdf"


def _has_xml(message: Message) -> bool:
    file = message.document
    if file is None:
        return False
    name = (file.file_name or "").lower()
    return name.endswith((".xml", ".p7s", ".p7m", ".p7b")) or file.mime_type in (
        "text/xml",
        "application/xml",
        "application/pkcs7-signature",
        "application/pkcs7-mime",
    )


def _receipt_keyboard(
    ctx: BotContext, receipt: receipts.StoredReceipt
) -> InlineKeyboardMarkup | None:
    rows = []
    if receipt.ready:
        fixed = receipt.txn_id is not None
        ids = [receipt.txn_id] if fixed else receipts.matches(ctx.conn, receipt)[:5]
        for txn_id in ids:
            view = logic.load_txn(ctx.conn, txn_id)
            if view is not None:
                label = f"✓ {logic.moment(view.time)} {view.description}"[:60]
                data = f"r:{receipt.id}:{txn_id}"
                rows.append([InlineKeyboardButton(text=label, callback_data=data)])
    if ctx.app_url is not None:
        page = WebAppInfo(url=f"{ctx.app_url}?receipt={receipt.id}")
        rows.append([InlineKeyboardButton(text="✏️ Перевірити чи виправити", web_app=page)])
    return InlineKeyboardMarkup(inline_keyboard=rows) if rows else None


async def _refresh_receipt(bot: Bot, ctx: BotContext, message_id: int) -> None:
    """The message says what the receipt is now; that of a deleted one goes away."""
    assert ctx.owner_id is not None
    receipt = receipts.of_message(ctx.conn, message_id)
    if receipt is None:
        try:
            await bot.delete_message(ctx.owner_id, message_id)
        except TelegramBadRequest:  # too old (48 h) to delete, or already gone
            with contextlib.suppress(TelegramBadRequest):
                await bot.edit_message_text(
                    text="🗑 Чек видалено", chat_id=ctx.owner_id, message_id=message_id
                )
        return
    if receipt.status == "queued":
        return  # there will be news once it is read
    with contextlib.suppress(TelegramBadRequest):  # nothing changed, or the message is gone
        await bot.edit_message_text(
            text=logic.render_receipt(ctx.conn, receipt),
            chat_id=ctx.owner_id,
            message_id=message_id,
            reply_markup=None if receipt.status == "saved" else _receipt_keyboard(ctx, receipt),
        )


async def receipt_read(bot: Bot, ctx: BotContext, read: Sequence[receipts.Told]) -> None:
    """A photo sent to the bot is read: its message says what came out of it.

    Other receipts found on the same scan get messages of their own below.
    """
    if ctx.owner_id is None:
        return
    for message_id in [one.instead for one in read if one.instead is not None]:
        try:
            await _refresh_receipt(bot, ctx, message_id)
        except TelegramAPIError as exc:
            log.warning("could not remove the message about a receipt: %s", exc)
    if read[0].message_id is None:
        return
    for one in read:
        receipt = receipts.load(ctx.conn, one.id)
        if receipt is None:
            continue
        text = logic.render_receipt(ctx.conn, receipt)
        keyboard = None if one.again else _receipt_keyboard(ctx, receipt)
        if one.again:
            text += (
                "\n\nТакий чек уже є, удруге не додаю. Щоб перечитати його з цього файлу,"
                " надішліть файл відповіддю на сам платіж."
            )
        try:
            if one.message_id is not None:
                await bot.edit_message_text(
                    text=text,
                    chat_id=ctx.owner_id,
                    message_id=one.message_id,
                    reply_markup=keyboard,
                )
                continue
            sent = await bot.send_message(ctx.owner_id, text, reply_markup=keyboard)
        except TelegramAPIError as exc:
            log.warning("could not tell about a receipt: %s", exc)
            continue
        if not one.again:
            receipts.set_message(ctx.conn, one.id, sent.message_id)
    try:
        await _delete(bot, ctx.owner_id, [one.sent_id for one in read if one.sent_id is not None])
    except TelegramAPIError as exc:
        log.warning("could not remove a message with a receipt: %s", exc)


def file_sender(bot: Bot, ctx: BotContext) -> Callable[[Path, str], Awaitable[None]]:
    """What the Mini App calls to give the owner a kept file under a sensible name."""

    async def send(path: Path, name: str) -> None:
        assert ctx.owner_id is not None
        await bot.send_document(ctx.owner_id, FSInputFile(path, filename=name))

    return send


async def notification_loop(bot: Bot, ctx: BotContext) -> None:
    """Announce new transactions; wakes on webhook deliveries and every 30 s."""
    while True:
        if ctx.owner_id is not None:
            try:
                for txn_id in logic.due_notifications(ctx.conn, now=int(time.time())):
                    await send_txn(bot, ctx, txn_id)
                    logic.mark_notified(ctx.conn, txn_id, at=int(time.time()))
                if waiting := logic.reminder_due(ctx.conn, now=int(time.time())):
                    text = f"🌙 Чекають розподілу: {waiting}. Розібрати: /todo"
                    await bot.send_message(ctx.owner_id, text)
                    logic.mark_reminded(ctx.conn, now=int(time.time()))
            except TelegramAPIError as exc:
                log.warning("could not send a notification, will retry: %s", exc)
            except Exception:
                log.exception("notification loop error")
        ctx.wake.clear()
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(ctx.wake.wait(), timeout=NOTIFY_INTERVAL)


async def import_finished(bot: Bot, ctx: BotContext) -> None:
    if ctx.owner_id is None:
        return
    try:
        await bot.send_message(ctx.owner_id, logic.import_report(ctx.conn))
    except TelegramAPIError as exc:  # the app shows the same
        log.warning("could not report the finished import: %s", exc)


def make_bot(token: str) -> Bot:
    return Bot(token, default=DefaultBotProperties(parse_mode=ParseMode.HTML))


async def run_polling(bot: Bot, dp: Dispatcher, ctx: BotContext | None = None) -> None:
    """Poll Telegram. Waits out outages at start-up; a rejected token disables only the bot.

    Returns normally when the bot cannot work (bad token), so the webhook keeps
    running; any other failure propagates and the service restarts.
    """
    for attempt in itertools.count():
        try:
            me = await bot.me()
            log.info("telegram bot @%s ready", me.username)
            await publish_commands(bot, ctx)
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
