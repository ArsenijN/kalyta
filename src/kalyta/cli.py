"""Command line entry point: ``kalyta <command>``.

Configuration comes from the environment (for development:
``uv run --env-file .env kalyta ...``):
  KALYTA_DB   path to the SQLite database (default: data/kalyta.db)
  MONO_TOKEN  monobank personal API token (for commands that call monobank)
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import sqlite3
import sys
import time
from collections.abc import Sequence
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from kalyta import db
from kalyta.mono import MonoClient, MonoError, StatementItem
from kalyta.mono.models import currency_alpha
from kalyta.sync import ImportStats, SyncError, UpsertResult, import_history, link_accounts

LOCAL_TZ = ZoneInfo("Europe/Kyiv")
DEFAULT_DB = "data/kalyta.db"


def _open_db() -> sqlite3.Connection:
    path = Path(os.environ.get("KALYTA_DB", "").strip() or DEFAULT_DB)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = db.connect(path)
    db.migrate(conn)
    return conn


def _token() -> str:
    token = os.environ.get("MONO_TOKEN", "").strip()
    if not token:
        raise SystemExit("MONO_TOKEN не задано (див. .env.example)")
    return token


def _day_start(value: str) -> int:
    try:
        day = date.fromisoformat(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"очікується дата РРРР-ММ-ДД, отримано {value!r}") from exc
    return int(datetime(day.year, day.month, day.day, tzinfo=LOCAL_TZ).timestamp())


def _fmt_time(ts: int) -> str:
    return datetime.fromtimestamp(ts, LOCAL_TZ).strftime("%Y-%m-%d %H:%M")


def cmd_migrate(_: argparse.Namespace) -> int:
    conn = _open_db()
    try:
        print(f"Схема БД: версія {db.schema_version(conn)}")
    finally:
        conn.close()
    return 0


async def _accounts() -> int:
    conn = _open_db()
    try:
        async with MonoClient(_token()) as client:
            remote = await client.client_info()
        for acc in link_accounts(conn, remote):
            mark = "новий" if acc.created else "      "
            row = conn.execute("SELECT name FROM account WHERE id = ?", (acc.local_id,)).fetchone()
            currency = currency_alpha(acc.remote.currency_code)
            print(f"{acc.local_id:>3}  {mark}  {row[0]:<28} {currency}")
    finally:
        conn.close()
    return 0


def cmd_accounts(_: argparse.Namespace) -> int:
    return asyncio.run(_accounts())


async def _import(args: argparse.Namespace) -> int:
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

    conn = _open_db()
    try:
        async with MonoClient(_token()) as client:
            stats = await import_history(conn, client, args.account, from_, to, on_page=on_page)
    finally:
        conn.close()
    c = stats.counts
    print(
        f"Готово: нових {c[UpsertResult.INSERTED]}, оновлених {c[UpsertResult.UPDATED]},"
        f" без змін {c[UpsertResult.UNCHANGED]}."
    )
    return 0


def cmd_import(args: argparse.Namespace) -> int:
    return asyncio.run(_import(args))


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="kalyta", description="Калита — облік особистих фінансів")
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
    imp.add_argument(
        "--until",
        type=lambda v: _day_start(v) + int(timedelta(days=1).total_seconds()) - 1,
        help="кінець включно, РРРР-ММ-ДД (типово: зараз)",
    )
    imp.set_defaults(func=cmd_import)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    args = build_parser().parse_args(argv)
    try:
        return int(args.func(args))
    except (MonoError, SyncError) as exc:
        print(f"Помилка: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("\nПерервано. Імпортоване збережено; можна запустити повторно.", file=sys.stderr)
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
