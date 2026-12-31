"""Command line entry point: ``kalyta <command>``.

Settings come from the environment: on the server from /etc/kalyta.env
(``sudo kalyta-admin <command>``), in development via
``uv run --env-file .env kalyta <command>``. See .env.example.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import logging
import signal
import sqlite3
import sys
import time
from collections.abc import Sequence
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from aiohttp import web

from kalyta import db
from kalyta.changes import full_version
from kalyta.config import ConfigError, Settings
from kalyta.ledger import (
    FUND_CURRENCY,
    FundKind,
    LedgerError,
    create_fund,
    ensure_self_person,
    get_or_create_person,
    personal_fund,
    self_person,
    set_account_fund,
)
from kalyta.money import format_money
from kalyta.mono import MonoError, StatementItem
from kalyta.mono.models import currency_alpha
from kalyta.sync import (
    ImportStats,
    SyncError,
    UpsertResult,
    ensure_webhook,
    import_history,
    link_accounts,
    reconcile,
    refresh_all_opening_balances,
    snapshot_opening_balances,
)
from kalyta.transfers import process_own_transfers
from kalyta.webhook import make_app

log = logging.getLogger("kalyta")

LOCAL_TZ = ZoneInfo("Europe/Kyiv")


def _open_db(settings: Settings) -> sqlite3.Connection:
    settings.db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = db.connect(settings.db_path)
    db.migrate(conn)
    return conn


def _day_start(value: str) -> int:
    try:
        day = date.fromisoformat(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"очікується дата РРРР-ММ-ДД, отримано {value!r}") from exc
    return int(datetime(day.year, day.month, day.day, tzinfo=LOCAL_TZ).timestamp())


def _day_end(value: str) -> int:
    return _day_start(value) + int(timedelta(days=1).total_seconds()) - 1


def _fmt_time(ts: int) -> str:
    return datetime.fromtimestamp(ts, LOCAL_TZ).strftime("%Y-%m-%d %H:%M")


def _mask_url(url: str) -> str:
    """Hide the webhook secret when showing a URL."""
    head, sep, tail = url.rpartition("/mono/")
    return f"{head}{sep}{tail[:4]}…" if sep else url


# --- commands ------------------------------------------------------------------


def cmd_migrate(settings: Settings, _: argparse.Namespace) -> int:
    conn = _open_db(settings)
    try:
        print(f"Схема БД: версія {db.schema_version(conn)}")
    finally:
        conn.close()
    return 0


async def cmd_accounts(settings: Settings, _: argparse.Namespace) -> int:
    conn = _open_db(settings)
    try:
        async with settings.mono_client() as client:
            info = await client.client_info()
        linked = link_accounts(conn, (*info.accounts, *info.jars))
        snapshot_opening_balances(conn, linked)
        for acc in linked:
            mark = "новий" if acc.created else "     "
            row = conn.execute("SELECT name FROM account WHERE id = ?", (acc.local_id,)).fetchone()
            currency = currency_alpha(acc.remote.currency_code)
            print(f"{acc.local_id:>3}  {mark}  {row[0]:<34} {currency}")
    finally:
        conn.close()
    return 0


async def cmd_import(settings: Settings, args: argparse.Namespace) -> int:
    from_ = args.since
    to = args.until if args.until is not None else int(time.time())
    if from_ > to:
        raise SystemExit("--since має бути раніше за --until")
    windows = (to - from_) // (31 * 24 * 3600) + 1
    print(f"Імпорт {_fmt_time(from_)} … {_fmt_time(to)}: щонайменше {windows} запит(ів),")
    print("між запитами пауза 60 с (обмеження monobank). Перервати можна будь-коли —")
    print("повторний запуск нічого не дублює.")

    def on_page(page: list[StatementItem], stats: ImportStats) -> None:
        span = (
            f"{_fmt_time(min(i.time for i in page))} … {_fmt_time(max(i.time for i in page))}"
            if page
            else "порожньо"
        )
        print(f"  запит {stats.requests}: {len(page):>3} операцій ({span})", flush=True)

    conn = _open_db(settings)
    try:
        async with settings.mono_client() as client:
            stats = await import_history(conn, client, args.account, from_, to, on_page=on_page)
    finally:
        conn.close()
    c = stats.counts
    print(
        f"Готово: нових {c[UpsertResult.INSERTED]}, оновлених {c[UpsertResult.UPDATED]},"
        f" без змін {c[UpsertResult.UNCHANGED]}."
    )
    print(
        f"Переказів між своїми рахунками: знайдено {stats.linked},"
        f" розподілено автоматично {stats.allocated}."
    )
    if stats.balance_gaps:
        print(
            f"Увага: ланцюжок балансів не сходиться в {stats.balance_gaps} місці(ях) —"
            " схоже, якихось операцій бракує."
        )
    return 0


async def cmd_reconcile(settings: Settings, _: argparse.Namespace) -> int:
    conn = _open_db(settings)
    try:
        webhook = settings.webhook_url()
    except ConfigError:
        webhook = None  # no public URL: this instance runs on reconciliation alone
    try:
        async with settings.mono_client() as client:
            results = await reconcile(conn, client, now=int(time.time()))
            if webhook is not None and await ensure_webhook(client, webhook):
                log.warning("the monobank webhook was off (failed deliveries?): registered again")
    finally:
        conn.close()
    if not results:
        log.warning("no linked monobank accounts: run `accounts` first")
    return 0


async def cmd_webhook(settings: Settings, args: argparse.Namespace) -> int:
    async with settings.mono_client() as client:
        if args.action == "set":
            url = settings.webhook_url()
            await client.set_webhook(url)
            print(f"Вебхук зареєстровано: {_mask_url(url)}")
            return 0
        info = await client.client_info()
    current = info.webhook_url
    print(f"У monobank: {_mask_url(current) if current else 'не задано'}")
    try:
        expected = settings.webhook_url()
    except ConfigError as exc:
        print(f"Локально: не налаштовано ({exc})")
        return 1
    if current == expected:
        print("Збігається з налаштуваннями.")
        return 0
    print(f"Очікується: {_mask_url(expected)} — виконайте `webhook set`.")
    return 1


def cmd_backup(settings: Settings, args: argparse.Namespace) -> int:
    """Consistent snapshot via SQLite online backup; safe while the service runs."""
    dest = Path(args.dest)
    if dest.exists():
        raise SystemExit(f"{dest} вже існує")
    if not settings.db_path.exists():
        raise SystemExit(f"бази {settings.db_path} немає")
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(dest.name + ".partial")
    # As it is, not migrated: a snapshot before an upgrade must suit the version before it.
    src = db.connect(settings.db_path)
    try:
        out = sqlite3.connect(tmp)
        try:
            src.backup(out)
            if out.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                raise SystemExit("знімок не пройшов integrity_check")
        finally:
            out.close()
        tmp.rename(dest)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    finally:
        src.close()
    print(f"Знімок: {dest}")
    return 0


def _report_gaps(gaps: dict[int, int]) -> None:
    for account_id, count in gaps.items():
        if count:
            print(
                f"Увага: рахунок {account_id} — ланцюжок балансів не сходиться"
                f" в {count} місці(ях), схоже, бракує операцій."
            )


def cmd_setup(settings: Settings, args: argparse.Namespace) -> int:
    """Owner, personal fund, and the personal fund as home of the UAH cards."""
    conn = _open_db(settings)
    try:
        me = ensure_self_person(conn, args.me)
        fund = personal_fund(conn)
        cards = conn.execute(
            "SELECT id, name FROM account WHERE kind = 'bank' AND is_jar = 0"
            " AND currency_code = ? AND fund_id IS NULL",
            (FUND_CURRENCY,),
        ).fetchall()
        for card in cards:
            set_account_fund(conn, card["id"], fund)
            print(f"Рахунок {card['id']} ({card['name']}) → фонд «Особисті»")
        _, allocated = process_own_transfers(conn)
        _report_gaps(refresh_all_opening_balances(conn))
        name = conn.execute("SELECT name FROM person WHERE id = ?", (me,)).fetchone()[0]
        print(f"Власник: {name}. Розподілено переказів між своїми рахунками: {allocated}.")
    finally:
        conn.close()
    return 0


def cmd_jar(settings: Settings, args: argparse.Namespace) -> int:
    conn = _open_db(settings)
    try:
        row = conn.execute(
            "SELECT id, name, is_jar, fund_id FROM account WHERE id = ?", (args.account,)
        ).fetchone()
        if row is None or not row["is_jar"]:
            raise SystemExit(f"рахунок {args.account} не є банкою (див. accounts)")
        if row["fund_id"] is not None and not args.force:
            raise SystemExit("банка вже прив'язана до фонду; --force, щоб змінити")
        if self_person(conn) is None:
            raise SystemExit("спершу: kalyta setup --me <ім'я>")

        kind = FundKind(args.kind)
        if kind is FundKind.PERSONAL:
            fund = personal_fund(conn)
        else:
            title = row["name"].removeprefix("Банка «").removesuffix("»")
            name = args.name or title
            if kind is FundKind.EXTERNAL:
                if not args.owner:
                    raise SystemExit("для чужих грошей вкажіть --owner (чиї це гроші)")
                owner = get_or_create_person(conn, args.owner)
            else:
                owner = self_person(conn)
                assert owner is not None
            fund = create_fund(conn, name, owner, kind, emergency=args.emergency)
        set_account_fund(conn, row["id"], fund)
        _, allocated = process_own_transfers(conn)
        _report_gaps(refresh_all_opening_balances(conn))
        fund_name = conn.execute("SELECT name FROM fund WHERE id = ?", (fund,)).fetchone()[0]
        print(f"{row['name']} → фонд «{fund_name}» ({kind.value})")
        print(f"Розподілено переказів між своїми рахунками: {allocated}.")
    finally:
        conn.close()
    return 0


def cmd_funds(settings: Settings, _: argparse.Namespace) -> int:
    conn = _open_db(settings)
    try:
        rows = conn.execute(
            "SELECT f.id, f.name, f.kind, f.is_emergency, p.name AS owner, b.balance"
            " FROM fund f JOIN person p ON p.id = f.owner_id"
            " JOIN fund_balance b ON b.fund_id = f.id"
            " WHERE f.status = 'open' ORDER BY f.kind, f.name"
        ).fetchall()
        for r in rows:
            flag = " (крайній випадок)" if r["is_emergency"] else ""
            print(
                f"{r['id']:>3}  {r['name']:<24} {format_money(r['balance']):>16}  {r['kind']}{flag}"
            )
        counts = dict(
            conn.execute(
                "SELECT s.status, count(*) FROM txn_allocation_status s"
                " JOIN txn t ON t.id = s.txn_id JOIN account a ON a.id = t.account_id"
                " WHERE a.currency_code = ? GROUP BY s.status",
                (FUND_CURRENCY,),
            ).fetchall()
        )
        print(
            f"Операцій без розподілу: {counts.get('unallocated', 0)},"
            f" розподіл не сходиться: {counts.get('unbalanced', 0)}"
        )
    finally:
        conn.close()
    return 0


def cmd_deduction(settings: Settings, args: argparse.Namespace) -> int:
    """Optional deduction (a tithe etc.): show, turn on, turn off."""
    from kalyta import deduction

    conn = _open_db(settings)
    try:
        if args.action == "on":
            try:
                points = deduction.parse_percent(args.percent)
                since = args.since if args.since is not None else int(time.time())
                deduction.enable(conn, args.name, points, since=since, period=args.period)
            except LedgerError as exc:
                raise SystemExit(str(exc)) from None
            print(
                f"Увімкнено: «{args.name}», {args.percent}%. Перезапустіть сервіс, щоб"
                " команда /tithe з'явилась у меню бота."
            )
        elif args.action == "off":
            deduction.disable(conn)
            print("Вимкнено. Категорія та її платежі лишились як були.")
        st = deduction.status(conn)
        if st is None:
            if args.action == "show":
                print("Вимкнено. Увімкнути: deduction on --name Десятина --percent 10")
            return 0
        print(
            f"{st.config.name} {st.config.percent}%: дохід {format_money(st.income)},"
            f" нараховано {format_money(st.accrued)}, сплачено {format_money(st.paid)},"
            f" скинуто переплати {format_money(st.forgiven)},"
            f" до сплати {format_money(st.due)}; надходжень без категорії: {st.uncategorized}"
        )
    finally:
        conn.close()
    return 0


def cmd_categories(settings: Settings, args: argparse.Namespace) -> int:
    """List categories, or change one: rename it, mark income as counted for the deduction."""
    from kalyta.categories import (
        CategoryExistsError,
        CategoryNotFoundError,
        categories,
        find_category,
        rename_category,
    )

    conn = _open_db(settings)
    try:
        if args.name is None:
            for c in categories(conn):
                flags = " ".join(
                    f
                    for f, on in (("враховується", c.counted), ("відрахування", c.deduction))
                    if on
                )
                kind = "дохід" if c.kind == "income" else "витрата"
                print(f"{c.id:>3}  {c.name:<24} {kind:<8} {flags}")
            return 0
        try:
            category = find_category(conn, args.name)
        except CategoryNotFoundError:
            raise SystemExit(f"немає категорії «{args.name}»") from None
        except LookupError as exc:
            raise SystemExit(f"«{args.name}» неоднозначно: {', '.join(exc.options)}") from None
        with db.transaction(conn):
            if args.rename:
                try:
                    rename_category(conn, category.id, args.rename)
                except CategoryExistsError as exc:
                    raise SystemExit(
                        f"«{exc.name}» вже є; об'єднати їх можна в застосунку"
                    ) from None
            if args.counted is not None:
                if category.kind != "income":
                    raise SystemExit("враховуватись для відрахування може лише категорія доходу")
                conn.execute(
                    "UPDATE category SET counted = ? WHERE id = ?",
                    (int(args.counted), category.id),
                )
        print("Готово")
    finally:
        conn.close()
    return 0


def cmd_todo_days(settings: Settings, args: argparse.Namespace) -> int:
    from kalyta.bot import logic

    conn = _open_db(settings)
    try:
        if args.days is not None:
            if args.days < 0:
                raise SystemExit("Кількість днів не може бути від'ємною")
            logic.set_todo_days(conn, args.days)
        days = logic.todo_days(conn)
        stale = logic.stale_count(conn)
    finally:
        conn.close()
    window = "без обмеження" if days == 0 else f"за останні {days} днів"
    print(f"Нерозподілені нагадуються {window}; старіших без розподілу: {stale}")
    return 0


def cmd_fund_from_person(settings: Settings, args: argparse.Namespace) -> int:
    """A name added as a person by mistake becomes the owner's fund, with its history."""
    from kalyta.settlements import convert_to_fund

    conn = _open_db(settings)
    try:
        wanted = " ".join(args.name.split()).casefold()
        rows = conn.execute("SELECT id, name FROM person WHERE is_self = 0").fetchall()
        hits = [r for r in rows if r["name"].casefold() == wanted]
        if not hits:
            raise SystemExit(f"немає людини «{args.name}»")
        try:
            fund_id = convert_to_fund(conn, int(hits[0]["id"]), FundKind(args.kind))
        except LedgerError as exc:
            raise SystemExit(str(exc)) from None
        balance = conn.execute(
            "SELECT balance FROM fund_balance WHERE fund_id = ?", (fund_id,)
        ).fetchone()[0]
        print(f"«{hits[0]['name']}» тепер фонд ({args.kind}), баланс {format_money(balance)}")
    finally:
        conn.close()
    return 0


async def cmd_serve(settings: Settings, _: argparse.Namespace) -> int:
    """Webhook receiver and, when TG_BOT_TOKEN is set, the Telegram bot, in one process."""
    from kalyta import history
    from kalyta.bot.app import (
        BotContext,
        app_listener,
        build_dispatcher,
        file_sender,
        import_finished,
        make_bot,
        notification_loop,
        receipt_listener,
        receipt_read,
        run_polling,
    )
    from kalyta.local_model import unload_loop
    from kalyta.receipt_files import sweep_loop
    from kalyta.receipts import Told, receipt_loop
    from kalyta.suggestions import suggestion_loop
    from kalyta.webapp.api import WebApp
    from kalyta.webapp.api import add_routes as add_webapp_routes

    secret = settings.require_webhook_secret()
    conn = _open_db(settings)
    import_wake = asyncio.Event()
    start_import = import_wake.set if settings.mono_token else None
    receipt_wake = asyncio.Event()
    llm = settings.local_model()
    ctx = BotContext(
        conn,
        settings.tg_owner_id,
        app_url=settings.app_url(),
        start_import=start_import,
        on_receipt=receipt_wake.set,
        llm=llm,
    )
    bot = make_bot(settings.tg_bot_token) if settings.tg_bot_token else None
    app = make_app(conn, secret, on_change=ctx.wake.set)
    add_webapp_routes(
        app,
        WebApp(
            conn,
            settings.tg_bot_token,
            settings.tg_owner_id,
            on_allocated=app_listener(bot, ctx) if bot is not None else lambda _: None,
            on_receipt_changed=receipt_listener(bot, ctx) if bot is not None else lambda _: None,
            start_import=start_import,
            llm=llm,
            on_receipt=receipt_wake.set,
            send_file=file_sender(bot, ctx) if bot is not None else None,
        ),
    )
    runner = web.AppRunner(app, access_log=None)
    await runner.setup()
    tasks: list[asyncio.Task[None]] = []
    dp = None
    exit_code = 0
    try:
        await web.TCPSite(runner, settings.host, settings.port).start()
        log.info("kalyta %s listening on %s:%d", full_version(), settings.host, settings.port)
        if bot is not None:
            dp = build_dispatcher(ctx)
            if settings.tg_owner_id is None:
                log.warning(
                    "TG_OWNER_ID is empty: the bot answers nobody. Message the bot once and"
                    " take your id from this log."
                )
            tasks.append(asyncio.create_task(run_polling(bot, dp, ctx)))
            tasks.append(asyncio.create_task(notification_loop(bot, ctx)))
        else:
            log.info("TG_BOT_TOKEN is empty: running without the Telegram bot")
        if start_import is not None:

            async def finished() -> None:
                if bot is not None:
                    await import_finished(bot, ctx)

            tasks.append(
                asyncio.create_task(
                    history.import_loop(conn, settings.mono_client, import_wake, finished)
                )
            )

        async def receipt_ready(read: list[Told]) -> None:
            if bot is not None:
                await receipt_read(bot, ctx, read)

        tasks.append(asyncio.create_task(receipt_loop(conn, receipt_wake, receipt_ready)))
        tasks.append(asyncio.create_task(sweep_loop(conn)))

        if llm is not None:
            tasks.append(asyncio.create_task(unload_loop(llm)))
            tasks.append(asyncio.create_task(suggestion_loop(conn, llm)))

        stop = asyncio.Event()
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGTERM, signal.SIGINT):
            loop.add_signal_handler(sig, stop.set)
        stopper = asyncio.create_task(stop.wait())
        running = set(tasks)
        while not stop.is_set():
            done, _ = await asyncio.wait({stopper, *running}, return_when=asyncio.FIRST_COMPLETED)
            for task in done - {stopper}:
                running.discard(task)
                if task.exception() is not None:
                    # Let systemd restart the whole service rather than run half of it.
                    log.error("background task failed", exc_info=task.exception())
                    exit_code = 1
                    stop.set()
        log.info("stopping")
    finally:
        if dp is not None:
            with contextlib.suppress(RuntimeError):  # polling already stopped
                await dp.stop_polling()
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        if bot is not None:
            await bot.session.close()
        await runner.cleanup()
        conn.close()
    return exit_code


# --- wiring --------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="kalyta", description="Калита — облік особистих фінансів")
    parser.add_argument("--version", action="version", version=f"kalyta {full_version()}")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("migrate", help="створити/оновити схему БД").set_defaults(func=cmd_migrate)
    sub.add_parser(
        "accounts", help="отримати рахунки з monobank і зв'язати з локальними"
    ).set_defaults(func=cmd_accounts)

    imp = sub.add_parser("import", help="імпортувати виписку monobank за період")
    imp.add_argument(
        "--account", type=int, required=True, help="локальний id рахунку (див. accounts)"
    )
    imp.add_argument("--since", type=_day_start, required=True, help="початок, РРРР-ММ-ДД")
    imp.add_argument("--until", type=_day_end, help="кінець включно, РРРР-ММ-ДД (типово: зараз)")
    imp.set_defaults(func=cmd_import)

    sub.add_parser(
        "reconcile", help="звірити останні дні виписки всіх рахунків (щоденно, за таймером)"
    ).set_defaults(func=cmd_reconcile)

    hook = sub.add_parser("webhook", help="вебхук monobank: перевірити або зареєструвати")
    hook.add_argument("action", choices=["status", "set"])
    hook.set_defaults(func=cmd_webhook)

    backup = sub.add_parser("backup", help="узгоджений знімок БД у файл")
    backup.add_argument("dest", help="шлях до нового файлу знімка")
    backup.set_defaults(func=cmd_backup)

    setup = sub.add_parser("setup", help="власник і фонд «Особисті» для гривневих карток")
    setup.add_argument("--me", required=True, help="ваше ім'я (як показувати в боті)")
    setup.set_defaults(func=cmd_setup)

    jar = sub.add_parser("jar", help="прив'язати банку до фонду")
    jar.add_argument("account", type=int, help="локальний id банки (див. accounts)")
    jar.add_argument("--kind", required=True, choices=[k.value for k in FundKind])
    jar.add_argument("--name", help="назва фонду (типово — назва банки)")
    jar.add_argument("--owner", help="для --kind external: чиї це гроші")
    jar.add_argument("--emergency", action="store_true", help="лише на крайній випадок")
    jar.add_argument("--force", action="store_true", help="змінити наявну прив'язку")
    jar.set_defaults(func=cmd_jar)

    sub.add_parser("funds", help="баланси фондів").set_defaults(func=cmd_funds)

    ded = sub.add_parser("deduction", help="відрахування з доходу (десятина), типово вимкнене")
    ded.add_argument("action", choices=("show", "on", "off"))
    ded.add_argument("--name", default="Десятина", help="назва й категорія сплати")
    ded.add_argument("--percent", default="10", help="відсоток, напр. 10 або 2,5")
    ded.add_argument(
        "--period",
        choices=("day", "week", "month", "quarter", "year", "payment"),
        help="як часто сплачуєте (типово month); payment — від сплати до сплати",
    )
    ded.add_argument("--since", type=_day_start, help="з якого дня враховувати, РРРР-ММ-ДД")
    ded.set_defaults(func=cmd_deduction)

    cat = sub.add_parser("categories", help="категорії: список або зміна однієї")
    cat.add_argument("name", nargs="?", help="категорія, яку змінити")
    cat.add_argument("--rename", help="нова назва")
    counted = cat.add_mutually_exclusive_group()
    counted.add_argument(
        "--counted",
        dest="counted",
        action="store_true",
        default=None,
        help="дохід враховується для відрахування",
    )
    counted.add_argument("--not-counted", dest="counted", action="store_false")
    cat.set_defaults(func=cmd_categories)

    fp = sub.add_parser("fund-from-person", help="«людину», додану помилково, зробити вашим фондом")
    fp.add_argument("name", help="ім'я, як його показує /debts")
    fp.add_argument(
        "--kind",
        default="target",
        choices=("target", "allowance", "personal", "savings"),
        help="тип фонду (типово target — цільовий)",
    )
    fp.set_defaults(func=cmd_fund_from_person)

    td = sub.add_parser("todo-days", help="за скільки днів нагадувати про нерозподілене")
    td.add_argument("days", nargs="?", type=int, help="кількість днів; 0 — без обмеження")
    td.set_defaults(func=cmd_todo_days)

    sub.add_parser("serve", help="сервіс: вебхук monobank і Telegram-бот").set_defaults(
        func=cmd_serve
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    # httpx logs every request URL at INFO; statement URLs carry account ids.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    # aiogram logs every handled update at INFO.
    logging.getLogger("aiogram.event").setLevel(logging.WARNING)
    args = build_parser().parse_args(argv)
    try:
        settings = Settings.from_env()
        result = args.func(settings, args)
        if asyncio.iscoroutine(result):
            result = asyncio.run(result)
        return int(result)
    except (MonoError, SyncError, ConfigError, LedgerError) as exc:
        print(f"Помилка: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("\nПерервано. Збережене лишається; можна запустити повторно.", file=sys.stderr)
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
