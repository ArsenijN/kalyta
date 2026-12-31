"""A file of a receipt to what it says, away from the service.

Pictures come from anywhere and are opened by native libraries, one of which may crash,
hang or take all the memory. So it is done by a program of its own
(``python -m kalyta.reading read``): whatever happens to it, the service goes on.
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import signal
import subprocess
import sys
from collections.abc import Sequence
from dataclasses import asdict, replace
from itertools import chain
from typing import Any

from PIL import Image

from kalyta import fiscal, ocr, paddle, payment_slip, pdf, pile, receipt_text
from kalyta.receipt_text import MOMENT, Item, Receipt

TIMEOUT = 15 * 60.0  # a scan of many receipts on an old server
PREVIEW_TIMEOUT = 90.0
MAX_SHOWN = 3 * 1024 * 1024  # shown as it is; a larger picture is made smaller first
_SHOWN = {"jpg": "image/jpeg", "png": "image/png", "webp": "image/webp"}

Found = tuple[Receipt, str | None]  # and the QR code's text


# --- in the service --------------------------------------------------------------


def read_apart(photo: bytes, *, now: int, total: int | None) -> list[Found]:
    """``read_photo`` in a process of its own; blocking and slow."""
    known = "" if total is None else str(total)
    said = json.loads(_program(photo, TIMEOUT, "read", str(now), known))
    if (error := said.get("error")) is not None:
        raise (ocr.TooLargeError if said["large"] else ocr.OcrError)(error)
    return [
        (
            Receipt(
                **{
                    **found,
                    "items": tuple(Item(**i) for i in found["items"]),
                    "links": tuple(found["links"]),
                }
            ),
            code,
        )
        for found, code in said["found"]
    ]


def preview(data: bytes, kind: str) -> tuple[bytes, str]:
    """A picture of the file any phone can show, and its type; blocking."""
    if kind in _SHOWN and len(data) <= MAX_SHOWN:
        return data, _SHOWN[kind]
    return _program(data, PREVIEW_TIMEOUT, "draw", kind), "image/jpeg"


def _program(data: bytes, timeout: float, *arguments: str) -> bytes:
    with subprocess.Popen(
        [sys.executable, "-I", "-m", "kalyta.reading", *arguments],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        start_new_session=True,  # to be stopped together with what it has started
    ) as process:
        try:
            out, _ = process.communicate(data, timeout)
        except BaseException as exc:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(process.pid, signal.SIGKILL)
            if isinstance(exc, subprocess.TimeoutExpired):
                raise ocr.OcrError("reading took too long") from exc
            raise
    if process.returncode:  # below zero: the signal that stopped it
        raise ocr.OcrError(f"the reading process ended with code {process.returncode}")
    return out


# --- in the process of its own ---------------------------------------------------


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
    seen = [text] if text.strip() else []
    told = None
    if code is None:
        told = fiscal.printed(text, total or receipt_text.total_of(text))
        link = next((c for i in images if (c := fiscal.confirmed(i, told))), None) if told else None
        if link is not None:
            code, exact = link, receipt_text.parse_qr(link)
            assert exact is not None
    if exact is not None:
        total = total or exact.total
    found = receipt_text.read(seen, now=now, total=total)
    # Without goods but with a total it is a card terminal's slip: nothing more to look for.
    slip = exact is None and not found.items and receipt_text.has_total(text)
    if not found.clean and not slip:
        found = receipt_text.read(
            chain(seen, ocr.texts(images[0])), now=now, total=total, first_best=bool(seen)
        )
    if exact is not None:
        found = Receipt(total, exact.printed_at, True, found.shop, found.items, fiscal=exact.fiscal)
    elif told is not None:
        found = replace(found, links=tuple(fiscal.links(told)))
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


def draw(data: bytes, kind: str) -> bytes:
    """All the pages one under another, as a JPEG."""
    pages = [ocr.open_photo(p) for p in (pdf.pages(data) if kind == "pdf" else [data])]
    whole = Image.new("L", (max(p.width for p in pages), sum(p.height for p in pages)), 255)
    top = 0
    for page in pages:
        whole.paste(page, (0, top))
        top += page.height
    out = io.BytesIO()
    whole.save(out, "JPEG", quality=80)
    return out.getvalue()


def _told(photo: bytes, now: int, total: int | None) -> dict[str, Any]:
    try:
        found = read_photo(photo, now=now, total=total)
    except ocr.OcrError as exc:
        return {"error": str(exc), "large": isinstance(exc, ocr.TooLargeError)}
    return {"found": [(asdict(receipt), code) for receipt, code in found]}


def main() -> None:
    paddle.step_back()
    what, *arguments = sys.argv[1:]
    given = sys.stdin.buffer.read()
    if what == "read":
        now, total = arguments
        said = _told(given, int(now), int(total) if total else None)
        sys.stdout.buffer.write(json.dumps(said).encode())
    else:
        sys.stdout.buffer.write(draw(given, *arguments))


if __name__ == "__main__":
    main()
