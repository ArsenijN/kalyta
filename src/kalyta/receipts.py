"""Receipts of payments: queued photos and PDFs, what was read, the payment each belongs to.

Reading only proposes. The owner checks the items, says which payment it was
(or that it was paid in cash) and saves. A photo is deleted as soon as it is read,
unless the owner wants the files kept (see ``receipt_files``).
The items describe a payment; they do not touch its allocation.
"""

from __future__ import annotations

import asyncio
import json
import logging
import sqlite3
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import asdict, dataclass, replace
from typing import Any

from kalyta import ocr, pdf, reading, receipt_files, receipt_text, receipt_xml
from kalyta.db import transaction
from kalyta.ledger import FUND_CURRENCY, LedgerError, rename_transaction
from kalyta.reading import Found
from kalyta.receipt_text import MOMENT, Item, Receipt
from kalyta.wallet import add_entry, wallet

log = logging.getLogger(__name__)

MAX_PHOTO = 20 * 1024 * 1024  # a bot cannot download more
MAX_ITEMS = 200
RETRY = 30
MAX_ATTEMPTS = 2  # to read a photo; the service was stopped in the middle of each
DAY = 86400
LATELY = 14 * DAY  # where to look when the receipt's date could not be read
UNREADABLE = "Не вдалося прочитати. Сфотографуйте рівніше, при доброму світлі, або впишіть самі."
TOO_LARGE = "Завелике зображення для сервера. Додайте його в застосунку або скануйте на 300 dpi."
NOT_AMONG = "На зображенні кілька чеків, але жодного на цю суму. Вони серед незавершених."
KEPT = "Нове фото прочиталося гірше, тому позиції лишилися, як були."
TIRESOME = "Сервер не подужав це зображення. Спробуйте інше фото або впишіть самі."
UNREADABLE_PDF = "Не вдалося прочитати цей PDF. Надішліть XML чи знімок чека або впишіть самі."


@dataclass(frozen=True, slots=True)
class StoredReceipt:
    id: int
    txn_id: int | None
    status: str  # "queued", "read", "failed" or "saved"
    total: int | None
    printed_at: int | None
    exact_time: bool
    title: str | None  # the owner's name for it while the payment is not known
    shop: str | None  # that one, or the payment's, or as printed
    qr: str | None
    error: str | None
    message_id: int | None
    created_at: int
    source: str  # of the items: "photo" or "xml", which is exact
    checked: bool  # the owner has saved these items
    fiscal: str | None  # "till/number", if known for certain
    links: tuple[str, ...]  # where it may be on the tax service's site
    items: tuple[Item, ...]

    @property
    def ready(self) -> bool:
        """Can be saved just as it was read."""
        named = bool(self.items) and all(i.name for i in self.items)
        return self.status == "read" and self.missing == 0 and named

    @property
    def missing(self) -> int | None:
        """What the items lack to the total; None when that is not known."""
        return None if self.total is None else self.total - sum(i.amount for i in self.items)


class MismatchError(LedgerError):
    """The items do not add up to the payment."""

    def __init__(self, missing: int) -> None:
        super().__init__("the items do not add up to the payment")
        self.missing = missing


def load(conn: sqlite3.Connection, receipt_id: int) -> StoredReceipt | None:
    r = conn.execute(
        "SELECT r.id, r.txn_id, r.status, coalesce(-t.amount, r.total) AS total, r.printed_at,"
        " r.exact_time, r.title,"
        " coalesce(r.title, nullif(t.shown, ''), r.shop) AS shop, r.qr,"
        " r.error, r.message_id, r.created_at, r.source, r.checked,"
        " r.fiscal, r.links"
        " FROM receipt r LEFT JOIN txn t ON t.id = r.txn_id WHERE r.id = ?",
        (receipt_id,),
    ).fetchone()
    if r is None:
        return None
    items = tuple(
        Item(i["name"], i["amount"], i["quantity"])
        for i in conn.execute(
            "SELECT name, amount, quantity FROM receipt_item WHERE receipt_id = ? ORDER BY id",
            (receipt_id,),
        )
    )
    flags = {key: bool(r[key]) for key in ("exact_time", "checked")}
    links = tuple(json.loads(r["links"] or "[]"))
    return StoredReceipt(**{**dict(r), **flags, "links": links}, items=items)


def current_id(conn: sqlite3.Connection, receipt_id: int) -> int:
    """The same, or the one it was merged into."""
    row = conn.execute(
        "SELECT receipt_id FROM receipt_merged WHERE old_id = ?", (receipt_id,)
    ).fetchone()
    return receipt_id if row is None else int(row[0])


def of_payment(conn: sqlite3.Connection, txn_id: int) -> StoredReceipt | None:
    row = conn.execute("SELECT id FROM receipt WHERE txn_id = ?", (txn_id,)).fetchone()
    return None if row is None else load(conn, row[0])


def unsaved(conn: sqlite3.Connection) -> list[StoredReceipt]:
    """Waiting to be read or checked, latest first."""
    ids = conn.execute("SELECT id FROM receipt WHERE status <> 'saved' ORDER BY id DESC").fetchall()
    return [r for (i,) in ids if (r := load(conn, i)) is not None]


def name(conn: sqlite3.Connection, receipt: StoredReceipt) -> str | None:
    """What to call it: the bank knows the shop better than the photo does."""
    if receipt.txn_id is None and receipt.title is None:
        found = matches(conn, receipt)
        if len(found) == 1:
            shown = conn.execute("SELECT shown FROM txn WHERE id = ?", found).fetchone()[0]
            return shown or receipt.shop
    return receipt.shop


def rename(conn: sqlite3.Connection, receipt_id: int, title: str) -> None:
    """The payment's name when it is known; else it is kept until then. Empty: no own name."""
    with transaction(conn):
        receipt = load(conn, receipt_id)
        if receipt is None:
            raise LedgerError(f"receipt {receipt_id} does not exist")
        own = " ".join(title.split()) or None
        if receipt.txn_id is not None:
            rename_transaction(conn, receipt.txn_id, title)
            own = None
        conn.execute("UPDATE receipt SET title = ? WHERE id = ?", (own, receipt_id))


def _expense(conn: sqlite3.Connection, txn_id: int) -> sqlite3.Row:
    row: sqlite3.Row | None = conn.execute(
        "SELECT amount, time FROM txn WHERE id = ? AND amount < 0 AND cancelled_at IS NULL",
        (txn_id,),
    ).fetchone()
    if row is None:
        raise LedgerError(f"transaction {txn_id} is not a payment")
    return row


def add_photo(
    conn: sqlite3.Connection,
    photo: bytes,
    *,
    txn_id: int | None = None,
    receipt_id: int | None = None,
    message_id: int | None = None,
    sent_id: int | None = None,
) -> int:
    """Queue a photo: of a payment's receipt, another one of the same receipt, or of any."""
    with transaction(conn):
        if txn_id is not None:
            _expense(conn, txn_id)
            row = conn.execute("SELECT id FROM receipt WHERE txn_id = ?", (txn_id,)).fetchone()
            receipt_id = None if row is None else row[0]
        if receipt_id is None:
            added = conn.execute(
                "INSERT INTO receipt (txn_id, status, photo, message_id, sent_id)"
                " VALUES (?, 'queued', ?, ?, ?)",
                (txn_id, photo, message_id, sent_id),
            )
            assert added.lastrowid is not None
            return added.lastrowid
        # Items checked already are kept until there are new ones to put in their place.
        changed = conn.execute(
            "UPDATE receipt SET status = 'queued', photo = ?, error = NULL, attempts = 0,"
            " message_id = coalesce(?, message_id), sent_id = ? WHERE id = ?",
            (photo, message_id, sent_id, receipt_id),
        )
        if not changed.rowcount:
            raise LedgerError(f"receipt {receipt_id} does not exist")
        return receipt_id


def add_qr(
    conn: sqlite3.Connection,
    text: str,
    *,
    txn_id: int | None = None,
    receipt_id: int | None = None,
) -> int:
    """A scanned code: the exact sum and moment, but no items.

    Of a payment's receipt, of the one given, or of one found here by the sum and the minute.
    """
    found = receipt_text.parse_qr(text)
    if found is None:
        raise LedgerError("not a fiscal receipt's QR code")
    with transaction(conn):
        if receipt_id is not None:
            one = load(conn, receipt_id)
            if one is None:
                raise LedgerError(f"receipt {receipt_id} does not exist")
            txn_id = one.txn_id
        if txn_id is not None and -_expense(conn, txn_id)["amount"] != found.total:
            raise LedgerError("the receipt is of another sum")
        if receipt_id is None and txn_id is not None and (of := of_payment(conn, txn_id)):
            receipt_id = of.id
        same = _same(conn, found, text, receipt_id)
        if same is not None and same.txn_id is not None and txn_id not in (None, same.txn_id):
            same = None  # of another payment: for the owner to sort out
        if receipt_id is None:
            receipt_id = same.id if same else None
            same = None
        if receipt_id is None:
            receipt_id = conn.execute(
                "INSERT INTO receipt (status) VALUES ('read') RETURNING id"
            ).fetchone()[0]
        conn.execute(
            "UPDATE receipt SET qr = ?, fiscal = coalesce(?, fiscal), links = NULL, exact_time = 1,"
            " txn_id = coalesce(txn_id, ?),"
            " total = iif(source = 'xml', total, ?),"
            " printed_at = iif(source = 'xml', printed_at, ?),"
            " error = NULL, status = iif(status = 'failed', 'read', status) WHERE id = ?",
            (text, found.fiscal, txn_id, found.total, found.printed_at, receipt_id),
        )
        now = load(conn, receipt_id)
        assert now is not None
        if same is None or now.status == "queued":  # merged once it is read
            return receipt_id
        return merge(conn, receipt_id, same.id)


def add_xml(conn: sqlite3.Connection, found: Receipt, *, txn_id: int | None = None) -> int:
    """The tax service's file: exact items, in place of any others."""
    with transaction(conn):
        if txn_id is not None:
            missing = -_expense(conn, txn_id)["amount"] - (found.total or 0)
            if missing:
                raise MismatchError(missing)
        of = None if txn_id is None else of_payment(conn, txn_id)
        if of is None:
            of = _same(conn, replace(found, exact_time=True), None, source="xml")
            if of is not None and None not in (txn_id, of.txn_id):
                of = None  # of another payment: for the owner to sort out
        receipt_id = (
            conn.execute("INSERT INTO receipt (status) VALUES ('read') RETURNING id").fetchone()[0]
            if of is None
            else of.id
        )
        before = load(conn, receipt_id)
        assert before is not None
        # One that is saved stays so if the payment comes to the same.
        settled = before.status == "saved" and before.total == sum(i.amount for i in found.items)
        conn.execute(
            "UPDATE receipt SET status = ?, photo = NULL, error = NULL, total = ?,"
            " printed_at = ?, exact_time = 1, shop = coalesce(?, shop), source = 'xml',"
            " fiscal = coalesce(?, fiscal), links = NULL,"
            " checked = ?, txn_id = coalesce(txn_id, ?) WHERE id = ?",
            (
                "saved" if settled else "read",
                found.total,
                found.printed_at,
                found.shop,
                found.fiscal,
                int(settled),
                txn_id,
                receipt_id,
            ),
        )
        _put_items(conn, receipt_id, found.items)
        return receipt_id


def similar(conn: sqlite3.Connection, receipt: StoredReceipt) -> list[StoredReceipt]:
    """Perhaps the same receipt: the sum is, but the time was not made out or is a bit off.

    Those certainly the same are merged at once, and different codes are different receipts.
    """
    if receipt.total is None or receipt.status == "queued":
        return []
    rows = conn.execute(
        "SELECT r.id FROM receipt r LEFT JOIN txn t ON t.id = r.txn_id"
        " WHERE r.id <> :id AND r.status IN ('read', 'saved')"
        "   AND coalesce(-t.amount, r.total) = :total"
        "   AND (r.qr IS NULL OR :qr IS NULL) AND (r.txn_id IS NULL OR :txn IS NULL)"
        "   AND iif(r.printed_at IS NULL OR :at IS NULL, abs(r.created_at - :created) <= :day,"
        "         abs(r.printed_at - :at) <= iif(r.exact_time AND :exact, :moment, :day))"
        "   AND NOT EXISTS (SELECT 1 FROM receipt_distinct d"
        "     WHERE d.first_id = min(r.id, :id) AND d.second_id = max(r.id, :id))"
        " ORDER BY r.id DESC LIMIT 5",
        {
            "id": receipt.id,
            "total": receipt.total,
            "qr": receipt.qr,
            "txn": receipt.txn_id,
            "at": receipt.printed_at,
            "created": receipt.created_at,
            "exact": receipt.exact_time,
            "moment": MOMENT,
            "day": DAY,
        },
    ).fetchall()
    found = [r for (i,) in rows if (r := load(conn, i)) is not None]
    return [r for r in found if not _differ(r, receipt.fiscal, receipt.source)]


def _differ(one: StoredReceipt, fiscal: str | None, source: str) -> bool:
    """Their numbers say they are two receipts.

    Whether an XML and a code always give the number alike is not known, the till's they do.
    """
    if one.fiscal is None or fiscal is None or one.fiscal == fiscal:
        return False
    alike = one.fiscal.split("/")[0] == fiscal.split("/")[0]
    return not alike or one.source == source


def tell_apart(conn: sqlite3.Connection, one: int, other: int) -> None:
    """The owner said these two are different receipts."""
    if one == other or load(conn, one) is None or load(conn, other) is None:
        raise LedgerError("there are no two receipts")
    conn.execute(
        "INSERT OR IGNORE INTO receipt_distinct (first_id, second_id) VALUES (?, ?)",
        (min(one, other), max(one, other)),
    )


def merge(conn: sqlite3.Connection, one: int, other: int) -> int:
    """Two records of the same receipt become one; returns which, ``one`` if all the same.

    The record with a payment stays, and the best of what both know: the items of an XML,
    then those the owner has checked, then those that add up.
    """
    with transaction(conn):
        keep, gone = load(conn, one), load(conn, other)
        if keep is None or gone is None or one == other:
            raise LedgerError("there are no two receipts")
        if "queued" in (keep.status, gone.status):
            raise LedgerError("one of them is being read")
        if gone.txn_id is not None:
            if keep.txn_id is not None:
                raise LedgerError("each belongs to a payment of its own")
            keep, gone = gone, keep

        def worth(r: StoredReceipt) -> tuple[bool, ...]:
            return (r.source == "xml" and bool(r.items), r.checked, r.ready, bool(r.items))

        def exact(r: StoredReceipt) -> tuple[bool, ...]:
            return (r.source == "xml", r.qr is not None, r.exact_time, r.printed_at is not None)

        # At equal worth ``one`` is the later reading.
        items = max((r for r in (keep, gone)), key=lambda r: (worth(r), r.id == one))
        timed = max((r for r in (keep, gone)), key=lambda r: (exact(r), r.id == one))
        total = timed.total if timed.total is not None else keep.total or gone.total
        comes_to = sum(i.amount for i in items.items)
        settled = keep.status == "saved" and (items is keep or comes_to == keep.total)
        conn.execute(
            "UPDATE receipt SET status = ?, error = NULL, total = ?, printed_at = ?,"
            " exact_time = ?, qr = coalesce(qr, ?), fiscal = coalesce(fiscal, ?),"
            " title = coalesce(title, ?),"
            " shop = coalesce(shop, (SELECT shop FROM receipt WHERE id = ?)),"
            " message_id = coalesce(message_id, ?), source = ?, checked = ? WHERE id = ?",
            (
                "saved" if settled else "read",
                total,
                timed.printed_at,
                int(timed.exact_time),
                gone.qr,
                gone.fiscal,
                gone.title if keep.txn_id is None else None,
                gone.id,
                gone.message_id,
                items.source,
                int(settled),
                keep.id,
            ),
        )
        if items is gone:
            _put_items(conn, keep.id, gone.items)
        conn.execute(
            "UPDATE receipt SET links = iif(qr IS NULL, coalesce(links, ?), NULL) WHERE id = ?",
            (json.dumps(gone.links) if gone.links else None, keep.id),
        )
        conn.execute(
            "UPDATE receipt_merged SET receipt_id = ? WHERE receipt_id = ?", (keep.id, gone.id)
        )
        delete(conn, gone.id, into=keep.id)
        conn.execute("INSERT INTO receipt_merged VALUES (?, ?)", (gone.id, keep.id))
        return keep.id


def matches(conn: sqlite3.Connection, receipt: StoredReceipt) -> list[int]:
    """Payments of exactly this sum near the printed moment, the nearest first.

    When one was made within minutes of it, those of other days are left out.
    """
    if receipt.total is None:
        return []
    at = receipt.printed_at
    since, until = (at - DAY, at + DAY) if at else (receipt.created_at - LATELY, receipt.created_at)
    near = receipt.created_at if at is None else at
    rows = conn.execute(
        "SELECT t.id, abs(t.time - ?) AS away FROM txn t JOIN account a ON a.id = t.account_id"
        " WHERE t.amount = ? AND t.time BETWEEN ? AND ? AND t.cancelled_at IS NULL"
        "   AND a.is_jar = 0 AND a.currency_code = ?"
        "   AND NOT EXISTS (SELECT 1 FROM receipt r WHERE r.txn_id = t.id AND r.id <> ?)"
        "   AND NOT EXISTS (SELECT 1 FROM txn_link l"
        "     WHERE l.out_txn_id = t.id OR l.in_txn_id = t.id)"
        " ORDER BY away, t.id",
        (near, -receipt.total, since, until, FUND_CURRENCY, receipt.id),
    ).fetchall()
    if receipt.exact_time and (close := [r for r in rows if r["away"] <= MOMENT]):
        rows = close
    return [int(r["id"]) for r in rows]


def save(
    conn: sqlite3.Connection,
    receipt_id: int,
    items: Sequence[Item],
    *,
    txn_id: int | None = None,
    anyway: bool = False,
) -> int:
    """The owner checked it. Without a payment it was paid in cash, out of the wallet.

    Returns the payment. Items that do not add up to it are refused unless ``anyway``.
    """
    if not items or len(items) > MAX_ITEMS or any(not i.name.strip() for i in items):
        raise LedgerError("a receipt needs items, each with a name")
    with transaction(conn):
        receipt = load(conn, receipt_id)
        if receipt is None:
            raise LedgerError(f"receipt {receipt_id} does not exist")
        txn_id = txn_id or receipt.txn_id
        come_to = sum(i.amount for i in items)
        if txn_id is None:
            found = wallet(conn)
            if found is None:
                raise LedgerError("the cash wallet is off")
            if come_to <= 0:
                raise LedgerError("nothing was paid")
            if receipt.missing is not None and come_to != receipt.total and not anyway:
                raise MismatchError((receipt.total or 0) - come_to)
            # Printed before the wallet was opened: not its cash; add_entry refuses it.
            at = receipt.printed_at or receipt.created_at
            txn_id = add_entry(conn, -come_to, receipt.shop or "Готівка", time=at)
        elif receipt.title is not None:
            rename_transaction(conn, txn_id, receipt.title)
        missing = -_expense(conn, txn_id)["amount"] - come_to
        if missing and not anyway:
            raise MismatchError(missing)
        if conn.execute(
            "SELECT 1 FROM receipt WHERE txn_id = ? AND id <> ?", (txn_id, receipt_id)
        ).fetchone():
            raise LedgerError("the payment has another receipt")
        conn.execute(
            "UPDATE receipt SET txn_id = ?, status = 'saved', photo = NULL, error = NULL,"
            " title = NULL, checked = 1"
            " WHERE id = ?",
            (txn_id, receipt_id),
        )
        _put_items(conn, receipt_id, items)
    return txn_id


def delete(conn: sqlite3.Connection, receipt_id: int, *, into: int | None = None) -> None:
    """Its files go to the trash, or to ``into``: another record of the same receipt."""
    with transaction(conn):
        receipt = load(conn, receipt_id)
        if receipt is None:
            return
        if into is not None:
            receipt_files.move(conn, receipt_id, into)
        for file in receipt_files.of_receipt(conn, receipt_id):
            if receipt_files.receipts_of(conn, file.id) == [receipt_id]:
                receipt_files.throw(conn, file.id, _was(conn, receipt, whole=True))
        conn.execute("DELETE FROM receipt WHERE id = ?", (receipt_id,))


def _was(conn: sqlite3.Connection, receipt: StoredReceipt, *, whole: bool) -> dict[str, Any]:
    """What to call a file in the trash and, for a deleted receipt, how to make it again."""
    called = {"name": name(conn, receipt), "total": receipt.total, "at": receipt.printed_at}
    if not whole or receipt.status not in ("read", "saved"):
        return called
    keys = (
        "txn_id",
        "status",
        "total",
        "printed_at",
        "exact_time",
        "title",
        "qr",
        "source",
        "fiscal",
    )
    kept = {key: getattr(receipt, key) for key in keys}
    return {**called, "receipt": {**kept, "items": [asdict(i) for i in receipt.items]}}


def throw_file(conn: sqlite3.Connection, file_id: int) -> None:
    """The file alone; the receipts read from it stay."""
    of = receipt_files.receipts_of(conn, file_id)
    first = load(conn, of[0]) if of else None
    was = {} if first is None else _was(conn, first, whole=False)
    receipt_files.throw(conn, file_id, {**was, "receipts": of})


def restore(conn: sqlite3.Connection, file: receipt_files.File) -> tuple[int, bool]:
    """Out of the trash: with the receipt it was thrown away with, or to be read anew.

    Returns the receipt, and whether it is queued for reading.
    """
    with transaction(conn):
        there = [r for r in file.was.get("receipts", ()) if load(conn, r) is not None]
        if there:
            receipt_files.take_back(conn, file.id, there)
            return there[0], False
        if (was := file.was.get("receipt")) is not None:
            receipt_id = _make_again(conn, was, file.was.get("name"))
            receipt_files.take_back(conn, file.id, [receipt_id])
            return receipt_id, False
        data = receipt_files.path(conn, file).read_bytes()
        if file.kind in receipt_files.EXACT:
            found = receipt_xml.parse(data)
            if found is None:
                raise LedgerError("not a receipt's XML")
            receipt_id = add_xml(conn, found)
        else:
            receipt_id = add_photo(conn, data)
        receipt_files.take_back(conn, file.id, [receipt_id])
        return receipt_id, file.kind not in receipt_files.EXACT


def _make_again(conn: sqlite3.Connection, was: dict[str, Any], shop: str | None) -> int:
    """The payment may be gone since, or have another receipt: then it is to be checked."""
    txn_id = was["txn_id"]
    if txn_id is not None:
        free = conn.execute(
            "SELECT 1 FROM txn t WHERE t.id = ? AND t.amount < 0 AND t.cancelled_at IS NULL"
            " AND NOT EXISTS (SELECT 1 FROM receipt r WHERE r.txn_id = t.id)",
            (txn_id,),
        ).fetchone()
        txn_id = txn_id if free else None
    status = was["status"] if txn_id is not None else "read"
    row = conn.execute(
        "INSERT INTO receipt (txn_id, status, total, printed_at, exact_time, title, qr, shop,"
        "  source, checked, fiscal) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) RETURNING id",
        (
            txn_id,
            status,
            was["total"],
            was["printed_at"],
            int(was["exact_time"]),
            was["title"],
            was["qr"],
            shop,
            was.get("source", "photo"),
            int(status == "saved"),
            was.get("fiscal"),
        ),
    ).fetchone()
    _put_items(conn, int(row[0]), [Item(**i) for i in was["items"]])
    return int(row[0])


def read_again(conn: sqlite3.Connection, file: receipt_files.File, receipt_id: int) -> None:
    """Queue a kept file as if it was just sent."""
    if file.kind in receipt_files.EXACT:
        raise LedgerError("there is nothing to recognize in an XML")
    add_photo(conn, receipt_files.path(conn, file).read_bytes(), receipt_id=receipt_id)


def of_message(conn: sqlite3.Connection, message_id: int) -> StoredReceipt | None:
    """What the bot's message is about."""
    row = conn.execute("SELECT id FROM receipt WHERE message_id = ?", (message_id,)).fetchone()
    return None if row is None else load(conn, row[0])


def set_message(conn: sqlite3.Connection, receipt_id: int, message_id: int) -> None:
    """The bot's message about it."""
    conn.execute("UPDATE receipt SET message_id = ? WHERE id = ?", (message_id, receipt_id))


def _put_items(conn: sqlite3.Connection, receipt_id: int, items: Sequence[Item]) -> None:
    conn.execute("DELETE FROM receipt_item WHERE receipt_id = ?", (receipt_id,))
    conn.executemany(
        "INSERT INTO receipt_item (receipt_id, name, amount, quantity) VALUES (?, ?, ?, ?)",
        [(receipt_id, " ".join(i.name.split()), i.amount, i.quantity) for i in items],
    )


# --- reading in the background -------------------------------------------------


@dataclass(frozen=True, slots=True)
class Told:
    """A receipt read, to tell the owner about."""

    id: int
    message_id: int | None = None  # the bot's message waiting for it
    again: bool = False  # it was saved before; nothing was added
    instead: int | None = None  # the bot's message about the same one read before, now gone
    sent_id: int | None = None  # the owner's message with the file, which is kept: to remove


async def read_next(conn: sqlite3.Connection) -> list[Told] | None:
    """Read one queued photo; None when there is none.

    The first is the one queued; the others are more receipts found on the scan.
    One that is here already gets the file, not a second record.
    """
    row = conn.execute(
        "SELECT id, photo, created_at, sent_id, attempts FROM receipt WHERE status = 'queued'"
        " ORDER BY id LIMIT 1"
    ).fetchone()
    if row is None:
        return None
    receipt_id, photo = int(row["id"]), row["photo"]
    before = load(conn, receipt_id)
    assert before is not None
    found: list[Found] = []
    if row["attempts"] >= MAX_ATTEMPTS:
        log.error("reading receipt %d was interrupted too many times", receipt_id)
        error = TIRESOME
    elif before.source == "xml" and before.items:
        error = None  # there is nothing better to learn
    else:
        conn.execute("UPDATE receipt SET attempts = attempts + 1 WHERE id = ?", (receipt_id,))
        found, error = await _read(before, photo, now=row["created_at"])
    if len(found) > 1 and before.total is not None:
        mine = next((f for f in found if f[0].total == before.total), None)
        others = [f for f in found if f is not mine]
        if mine is None:
            error = NOT_AMONG
        found = [mine or (Receipt(), None), *others]
    written = await receipt_files.store(conn, photo)
    try:
        with transaction(conn):
            told = _put_read(conn, before, photo, found, error)
            ids = [one.id for one in told if load(conn, one.id) is not None]
            if written is not None and ids and receipt_files.link(conn, written, ids):
                ok = all((r := load(conn, i)) and r.status != "failed" for i in ids)
                if ok and receipt_files.tidying(conn):
                    told[0] = replace(told[0], sent_id=row["sent_id"])
    except (LedgerError, sqlite3.IntegrityError):
        # Left in the queue, it would be read again, forever.
        log.exception("what was read of receipt %d could not be written down", receipt_id)
        conn.execute(
            "UPDATE receipt SET status = 'failed', photo = NULL, error = ?"
            " WHERE id = ? AND status = 'queued'",
            (UNREADABLE, receipt_id),
        )
        told = [Told(receipt_id, before.message_id)]
    return told


async def _read(before: StoredReceipt, photo: bytes, *, now: int) -> tuple[list[Found], str | None]:
    """And what to tell the owner if nothing could be read."""
    error = UNREADABLE_PDF if pdf.is_pdf(photo) else UNREADABLE
    try:
        # Known: the payment it was attached to, or the code scanned before.
        return await asyncio.to_thread(
            reading.read_apart, photo, now=now, total=before.total
        ), error
    except ocr.TooLargeError as exc:
        log.warning("receipt %d could not be read: %s", before.id, exc)
        error = TOO_LARGE
    except ocr.OcrError as exc:
        log.warning("receipt %d could not be read: %s", before.id, exc)
    except Exception:  # whatever a strange photo does, the queue must go on
        log.exception("receipt %d could not be read", before.id)
    return [], error


def _put_read(
    conn: sqlite3.Connection,
    before: StoredReceipt,
    photo: bytes,
    found: Sequence[Found],
    error: str | None,
) -> list[Told]:
    first, code = found[0] if found else (Receipt(), None)
    receipt_id = before.id
    # The owner may have deleted it, sent a better photo or the XML meanwhile.
    waiting = conn.execute(
        "SELECT 1 FROM receipt WHERE id = ? AND status = 'queued' AND photo = ?",
        (receipt_id, photo),
    ).fetchone()
    if waiting is None:
        now = load(conn, current_id(conn, receipt_id))
        return [Told(receipt_id if now is None else now.id, before.message_id)]
    exact = before.source == "xml" and bool(before.items)
    # A worse photo does not spoil what is good already.
    good = before.checked or before.missing == 0
    keep = exact or (good and bool(before.items) and not first.adds_up)
    if keep:
        conn.execute(
            "UPDATE receipt SET status = ?, photo = NULL, error = ?, qr = coalesce(qr, ?),"
            " fiscal = coalesce(fiscal, ?) WHERE id = ?",
            (
                "saved" if before.checked and before.txn_id is not None else "read",
                None if exact else KEPT,
                code,
                first.fiscal,
                receipt_id,
            ),
        )
    else:
        read = bool(first.items) or first.total is not None
        conn.execute(
            "UPDATE receipt SET status = ?, photo = NULL, error = ?, total = coalesce(total, ?),"
            " printed_at = CASE WHEN qr IS NULL THEN coalesce(?, printed_at) ELSE printed_at END,"
            " exact_time = CASE WHEN qr IS NULL THEN ? ELSE 1 END,"
            " qr = coalesce(qr, ?), shop = coalesce(?, shop), fiscal = coalesce(fiscal, ?),"
            " links = iif(coalesce(qr, ?) IS NULL, ?, NULL) WHERE id = ?",
            (
                "read" if read else "failed",
                None if read else error,
                first.total,
                first.printed_at,
                int(first.exact_time),
                code,
                first.shop,
                first.fiscal,
                code,
                json.dumps(first.links) if first.links else None,
                receipt_id,
            ),
        )
        if first.items:
            _put_items(conn, receipt_id, first.items)
            conn.execute("UPDATE receipt SET checked = 0 WHERE id = ?", (receipt_id,))
    told = [Told(receipt_id, before.message_id)]
    same = _same(conn, first, code, receipt_id)
    if same is not None and (before.txn_id is None or same.txn_id is None):
        told[0] = _joined(conn, receipt_id, same, before.message_id)
    for another in found[1:]:
        one = _add_read(conn, *another, told={t.id for t in told})
        if one is not None:
            told.append(one)
    return told


def _joined(
    conn: sqlite3.Connection, receipt_id: int, same: StoredReceipt, message_id: int | None
) -> Told:
    """What was just read is of a receipt that is here."""
    kept = merge(conn, receipt_id, same.id)
    if same.status == "saved":
        return Told(kept, message_id, again=True)
    if message_id is None:
        return Told(kept)
    set_message(conn, kept, message_id)  # the later message tells about it from now on
    return Told(kept, message_id, instead=same.message_id)


def _same(
    conn: sqlite3.Connection,
    found: Receipt,
    code: str | None,
    but: int | None = None,
    *,
    source: str = "photo",
) -> StoredReceipt | None:
    """The same receipt here already, a saved one first: by the code or the numbers, or by
    the sum and the minute unless the codes or the numbers say otherwise."""
    rows = conn.execute(
        "SELECT id, qr = :qr OR fiscal = :fiscal AS sure FROM receipt"
        " WHERE status IN ('read', 'saved') AND id IS NOT :but"
        " AND (sure OR ((qr IS NULL OR :qr IS NULL) AND :exact AND exact_time = 1"
        "   AND total = :total AND abs(printed_at - :at) <= 60))"
        " ORDER BY sure DESC, status = 'saved' DESC, id DESC",
        {
            "but": but,
            "qr": code,
            "fiscal": found.fiscal,
            "exact": found.exact_time,
            "total": found.total,
            "at": found.printed_at,
        },
    )
    for row in rows.fetchall():
        one = load(conn, row["id"])
        assert one is not None
        if row["sure"] or not _differ(one, found.fiscal, source):
            return one
    return None


def _add_read(
    conn: sqlite3.Connection, found: Receipt, code: str | None, *, told: set[int]
) -> Told | None:
    """One more receipt off the same scan; None if it is one of those told about."""
    read = bool(found.items) or found.total is not None
    row = conn.execute(
        "INSERT INTO receipt"
        " (status, error, total, printed_at, exact_time, qr, shop, fiscal, links)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?) RETURNING id",
        (
            "read" if read else "failed",
            None if read else UNREADABLE,
            found.total,
            found.printed_at,
            int(found.exact_time),
            code,
            found.shop,
            found.fiscal,
            json.dumps(found.links) if found.links else None,
        ),
    ).fetchone()
    receipt_id = int(row[0])
    _put_items(conn, receipt_id, found.items)
    same = _same(conn, found, code, receipt_id)
    if same is None:
        return Told(receipt_id)
    if same.id in told:
        merge(conn, same.id, receipt_id)
        return None
    joined = _joined(conn, receipt_id, same, None)
    return replace(joined, instead=None if joined.again else same.message_id)


async def receipt_loop(
    conn: sqlite3.Connection,
    wake: asyncio.Event,
    on_read: Callable[[list[Told]], Awaitable[None]],
) -> None:
    """Read queued photos one after another, those left from before a restart too."""
    while True:
        wake.clear()
        try:
            while (told := await read_next(conn)) is not None:
                await on_read(told)
        except Exception:  # the bank's payments matter more than a receipt
            log.exception("receipts are not being read, will retry")
            await asyncio.sleep(RETRY)
            continue
        await wake.wait()
