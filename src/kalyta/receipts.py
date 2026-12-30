"""Receipts of payments: queued photos and PDFs, what was read, the payment each belongs to.

Reading only proposes. The owner checks the items, says which payment it was
(or that it was paid in cash) and saves. A photo is deleted as soon as it is read,
unless the owner wants the files kept (see ``receipt_files``).
The items describe a payment; they do not touch its allocation.
"""

from __future__ import annotations

import asyncio
import io
import logging
import sqlite3
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import asdict, dataclass, replace
from itertools import chain
from typing import Any

from PIL import Image

from kalyta import (
    ocr,
    paddle,
    payment_slip,
    pdf,
    pile,
    receipt_files,
    receipt_text,
    receipt_xml,
)
from kalyta.db import transaction
from kalyta.ledger import FUND_CURRENCY, LedgerError, rename_transaction
from kalyta.receipt_text import Item, Receipt
from kalyta.wallet import add_entry, wallet

log = logging.getLogger(__name__)

MAX_PHOTO = 20 * 1024 * 1024  # a bot cannot download more
MAX_ITEMS = 200
MOMENT = 15 * 60  # the till's clock and the bank's differ by this at most
DAY = 86400
LATELY = 14 * DAY  # where to look when the receipt's date could not be read
MAX_SHOWN = 3 * 1024 * 1024  # shown as it is; a larger picture is made smaller first
_SHOWN = {"jpg": "image/jpeg", "png": "image/png", "webp": "image/webp"}
UNREADABLE = "Не вдалося прочитати. Сфотографуйте рівніше, при доброму світлі, або впишіть самі."
TOO_LARGE = "Завелике зображення для сервера. Додайте його в застосунку або скануйте на 300 dpi."
ALREADY = "Цей чек уже додано до платежу. Цей другий можна видалити."
NOT_AMONG = "На зображенні кілька чеків, але жодного на цю суму. Вони серед незавершених."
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
        " r.error, r.message_id, r.created_at"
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
    return StoredReceipt(**{**dict(r), "exact_time": bool(r["exact_time"])}, items=items)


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
            "UPDATE receipt SET status = 'queued', photo = ?, error = NULL,"
            " message_id = coalesce(?, message_id), sent_id = ? WHERE id = ?",
            (photo, message_id, sent_id, receipt_id),
        )
        if not changed.rowcount:
            raise LedgerError(f"receipt {receipt_id} does not exist")
        return receipt_id


def add_qr(conn: sqlite3.Connection, text: str, *, txn_id: int | None = None) -> int:
    """A scanned code: the exact sum and moment, but no items."""
    found = receipt_text.parse_qr(text)
    if found is None:
        raise LedgerError("not a fiscal receipt's QR code")
    with transaction(conn):
        if txn_id is not None and -_expense(conn, txn_id)["amount"] != found.total:
            raise LedgerError("the receipt is of another sum")
        same = "SELECT id FROM receipt WHERE qr = ? OR txn_id = ? ORDER BY txn_id IS NULL"
        row = conn.execute(same, (text, txn_id)).fetchone()
        if row is None:
            row = conn.execute(
                "INSERT INTO receipt (txn_id, status) VALUES (?, 'read') RETURNING id", (txn_id,)
            ).fetchone()
        conn.execute(
            "UPDATE receipt SET qr = ?, total = ?, printed_at = ?, exact_time = 1 WHERE id = ?",
            (text, found.total, found.printed_at, row[0]),
        )
        return int(row[0])


def add_xml(conn: sqlite3.Connection, found: Receipt, *, txn_id: int | None = None) -> int:
    """The tax service's file: exact items, in place of those read from a photo of it."""
    with transaction(conn):
        if txn_id is not None:
            missing = -_expense(conn, txn_id)["amount"] - (found.total or 0)
            if missing:
                raise MismatchError(missing)
        row = conn.execute(
            "SELECT id FROM receipt WHERE txn_id = :txn"
            " OR (total = :total AND exact_time = 1 AND abs(printed_at - :at) <= 60"
            "     AND (:txn IS NULL OR txn_id IS NULL))"
            " ORDER BY txn_id IS NULL, id DESC",
            {"txn": txn_id, "total": found.total, "at": found.printed_at},
        ).fetchone()
        if row is None:
            row = conn.execute(
                "INSERT INTO receipt (status) VALUES ('read') RETURNING id"
            ).fetchone()
        receipt_id = int(row[0])
        before = load(conn, receipt_id)
        assert before is not None
        if before.status == "saved" and before.items == found.items:
            return receipt_id  # the same file once more
        conn.execute(
            "UPDATE receipt SET status = 'read', photo = NULL, error = NULL, total = ?,"
            " printed_at = ?, exact_time = 1, shop = coalesce(?, shop),"
            " txn_id = coalesce(txn_id, ?) WHERE id = ?",
            (found.total, found.printed_at, found.shop, txn_id, receipt_id),
        )
        _put_items(conn, receipt_id, found.items)
        return receipt_id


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
            " title = NULL"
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
    keys = ("txn_id", "status", "total", "printed_at", "exact_time", "title", "qr")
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
        if file.kind == "xml":
            found = receipt_xml.parse(data)
            if found is None:
                raise LedgerError("not a receipt's XML")
            receipt_id = add_xml(conn, found)
        else:
            receipt_id = add_photo(conn, data)
        receipt_files.take_back(conn, file.id, [receipt_id])
        return receipt_id, file.kind != "xml"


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
    row = conn.execute(
        "INSERT INTO receipt (txn_id, status, total, printed_at, exact_time, title, qr, shop)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?) RETURNING id",
        (
            txn_id,
            was["status"] if txn_id is not None else "read",
            was["total"],
            was["printed_at"],
            int(was["exact_time"]),
            was["title"],
            was["qr"],
            shop,
        ),
    ).fetchone()
    _put_items(conn, int(row[0]), [Item(**i) for i in was["items"]])
    return int(row[0])


def read_again(conn: sqlite3.Connection, file: receipt_files.File, receipt_id: int) -> None:
    """Queue a kept file as if it was just sent."""
    if file.kind == "xml":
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


def preview(data: bytes, kind: str) -> tuple[bytes, str]:
    """A picture of the file any phone can show, and its type; blocking."""
    if kind in _SHOWN and len(data) <= MAX_SHOWN:
        return data, _SHOWN[kind]
    pages = [ocr.open_photo(p) for p in (pdf.pages(data) if kind == "pdf" else [data])]
    whole = Image.new("L", (max(p.width for p in pages), sum(p.height for p in pages)), 255)
    top = 0
    for page in pages:
        whole.paste(page, (0, top))
        top += page.height
    out = io.BytesIO()
    whole.save(out, "JPEG", quality=80)
    return out.getvalue(), "image/jpeg"


# --- reading in the background -------------------------------------------------


Found = tuple[Receipt, str | None]  # and the QR code's text


@dataclass(frozen=True, slots=True)
class Told:
    """A receipt read, to tell the owner about."""

    id: int
    message_id: int | None = None  # the bot's message waiting for it
    again: bool = False  # it was saved before; nothing was added
    instead: int | None = None  # the bot's message about the same one read before, now gone
    sent_id: int | None = None  # the owner's message with the file, which is kept: to remove


def read_photo(photo: bytes, *, now: int, total: int | None) -> list[Found]:
    """What the photo or the PDF says, for each receipt on it; blocking and slow.

    ``total`` is what the receipt must come to, when it is known to be the only one.
    """
    if pdf.is_pdf(photo):
        text = paddle.unmixed(pdf.text(photo))
        if charges := payment_slip.parse(text, now=now):
            return [(charge, None) for charge in charges]
        images = [ocr.open_photo(page) for page in pdf.pages(photo)]
        if receipt_text.read([text], now=now, total=total).items:
            return [_read_one(images, text, now, total)]
        # Only pictures: a scanner's file, each page with receipts of its own.
        known = total if len(images) == 1 else None
        on_pages = [_read_picture(image, now, known) for image in images]
        # An empty page is not a receipt; one of several that could not be read is.
        told = [f for f in on_pages if len(f) > 1 or f[0][0].total is not None]
        return list(chain(*told)) or on_pages[0]
    return _read_picture(ocr.open_photo(photo), now, total)


def _read_picture(picture: Image.Image, now: int, total: int | None) -> list[Found]:
    image, boxes = ocr.look(picture)
    pieces = pile.parts(boxes, lambda some: receipt_text.has_total(paddle.lines(some)))
    if len(pieces) > 1:
        found = []
        for piece in pieces:
            cut, lines = ocr.look(ocr.cut_out(image, piece))
            found.append(_read_one([cut], paddle.lines(lines), now, None))
        found = _without_slips(found)
        if sum(receipt.total is not None for receipt, _ in found) > 1:
            return found
    return [_read_one([image], paddle.lines(boxes), now, total)]


def _read_one(images: Sequence[Image.Image], text: str, now: int, total: int | None) -> Found:
    """One receipt; ``text`` is what is known to be written on it, if anything."""
    codes = (c for image in images for c in ocr.qr_codes(image))
    code = next((c for c in codes if receipt_text.parse_qr(c)), None)
    exact = receipt_text.parse_qr(code) if code else None
    if exact is not None:
        total = total or exact.total
    seen = [text] if text.strip() else []
    found = receipt_text.read(seen, now=now, total=total)
    # Without goods but with a total it is a card terminal's slip: nothing more to look for.
    slip = exact is None and not found.items and receipt_text.has_total(text)
    if not found.clean and not slip:
        found = receipt_text.read(chain(seen, ocr.texts(images[0])), now=now, total=total)
    if exact is not None:
        found = Receipt(total, exact.printed_at, True, found.shop, found.items)
    return found, code


def _without_slips(found: Sequence[Found]) -> list[Found]:
    """A terminal's slip says nothing new when the receipt of the same payment is here."""

    def told(slip: Receipt) -> bool:
        return not slip.items and any(
            r.items
            and r.total == slip.total
            and r.printed_at is not None
            and slip.printed_at is not None
            and abs(r.printed_at - slip.printed_at) <= MOMENT
            for r, _ in found
        )

    return [f for f in found if not told(f[0])]


async def read_next(conn: sqlite3.Connection) -> list[Told] | None:
    """Read one queued photo; None when there is none.

    The first is the one queued; the others are more receipts found on the scan.
    One that is saved already is not added again.
    """
    row = conn.execute(
        "SELECT id, photo, created_at, sent_id FROM receipt WHERE status = 'queued'"
        " ORDER BY id LIMIT 1"
    ).fetchone()
    if row is None:
        return None
    receipt_id, photo = int(row["id"]), row["photo"]
    before = load(conn, receipt_id)
    assert before is not None
    found: list[Found] = []
    error = UNREADABLE_PDF if pdf.is_pdf(photo) else UNREADABLE
    try:
        # Known: the payment it was attached to, or the code scanned before.
        found = await asyncio.to_thread(
            read_photo, photo, now=row["created_at"], total=before.total
        )
    except ocr.TooLargeError as exc:
        log.warning("receipt %d could not be read: %s", receipt_id, exc)
        error = TOO_LARGE
    except ocr.OcrError as exc:
        log.warning("receipt %d could not be read: %s", receipt_id, exc)
    except Exception:  # whatever a strange photo does, the queue must go on
        log.exception("receipt %d could not be read", receipt_id)
    if len(found) > 1 and before.total is not None:
        mine = next((f for f in found if f[0].total == before.total), None)
        others = [f for f in found if f is not mine]
        if mine is None:
            error = NOT_AMONG
        found = [mine or (Receipt(), None), *others]
    first, code = found[0] if found else (Receipt(), None)
    read = bool(first.items) or first.total is not None
    told = [Told(receipt_id, before.message_id)]
    written = await receipt_files.store(conn, photo)
    with transaction(conn):
        # The owner may have deleted it or sent a better photo meanwhile.
        changed = conn.execute(
            "UPDATE receipt SET status = ?, photo = NULL, error = ?, total = coalesce(total, ?),"
            " printed_at = CASE WHEN qr IS NULL THEN coalesce(?, printed_at) ELSE printed_at END,"
            " exact_time = CASE WHEN qr IS NULL THEN ? ELSE 1 END,"
            " qr = coalesce(qr, ?), shop = coalesce(?, shop)"
            " WHERE id = ? AND status = 'queued' AND photo = ?",
            (
                "read" if read else "failed",
                None if read else error,
                first.total,
                first.printed_at,
                int(first.exact_time),
                code,
                first.shop,
                receipt_id,
                photo,
            ),
        )
        if changed.rowcount:
            if first.items:
                _put_items(conn, receipt_id, first.items)
            told += [_add_read(conn, *another) for another in found[1:]]
            if before.txn_id is None and (same := _same(conn, first, code, receipt_id)):
                if same.status != "saved":
                    delete(conn, same.id, into=receipt_id)  # read anew
                    told[0] = replace(told[0], instead=same.message_id)
                elif before.message_id is not None:
                    delete(conn, receipt_id, into=same.id)
                    told[0] = Told(same.id, before.message_id, again=True)
                else:  # the app is showing it
                    conn.execute(
                        "UPDATE receipt SET status = 'failed', error = ? WHERE id = ?",
                        (ALREADY, receipt_id),
                    )
                    if written is not None:
                        receipt_files.link(conn, written, [same.id])
            ids = [one.id for one in told]
            if written is not None and receipt_files.link(conn, written, ids):
                ok = all((r := load(conn, i)) and r.status != "failed" for i in ids)
                if ok and receipt_files.tidying(conn):
                    told[0] = replace(told[0], sent_id=row["sent_id"])
    return told


def _same(
    conn: sqlite3.Connection, found: Receipt, code: str | None, but: int | None = None
) -> StoredReceipt | None:
    """The same receipt read before: its code, or the sum and the minute, a saved one first."""
    row = conn.execute(
        "SELECT id FROM receipt WHERE status IN ('read', 'saved') AND id IS NOT :but"
        " AND (qr = :qr OR ((qr IS NULL OR :qr IS NULL) AND :exact AND exact_time = 1"
        "   AND total = :total AND abs(printed_at - :at) < 60))"
        " ORDER BY status = 'saved' DESC, id DESC LIMIT 1",
        {
            "but": but,
            "qr": code,
            "exact": found.exact_time,
            "total": found.total,
            "at": found.printed_at,
        },
    ).fetchone()
    return None if row is None else load(conn, row[0])


def _add_read(conn: sqlite3.Connection, found: Receipt, code: str | None) -> Told:
    """One more receipt off the same scan."""
    same = _same(conn, found, code)
    if same is not None and same.status == "saved":
        return Told(same.id, again=True)
    read = bool(found.items) or found.total is not None
    row = conn.execute(
        "INSERT INTO receipt (status, error, total, printed_at, exact_time, qr, shop)"
        " VALUES (?, ?, ?, ?, ?, ?, ?) RETURNING id",
        (
            "read" if read else "failed",
            None if read else UNREADABLE,
            found.total,
            found.printed_at,
            int(found.exact_time),
            code,
            found.shop,
        ),
    ).fetchone()
    _put_items(conn, int(row[0]), found.items)
    if same is not None:
        delete(conn, same.id, into=int(row[0]))
    return Told(int(row[0]), instead=None if same is None else same.message_id)


async def receipt_loop(
    conn: sqlite3.Connection,
    wake: asyncio.Event,
    on_read: Callable[[list[Told]], Awaitable[None]],
) -> None:
    """Read queued photos one after another, those left from before a restart too."""
    while True:
        wake.clear()
        while (told := await read_next(conn)) is not None:
            await on_read(told)
        await wake.wait()
