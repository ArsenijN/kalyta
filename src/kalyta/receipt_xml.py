"""A fiscal receipt out of the XML file that the tax service's site gives.

Two formats: of classic cash registers (``<RQ><DAT><C>``, sums in kopiyky) and of
software ones (``<CHECK>``, sums in hryvnias). Everything in it is exact, so
unlike a photo it needs no guessing; the owner still confirms the payment. The file with
its electronic signature has the same XML inside and is read just as well.
"""

from __future__ import annotations

import re
from datetime import datetime
from decimal import Decimal, InvalidOperation
from xml.etree import ElementTree

from kalyta import signed
from kalyta.receipt_text import LOCAL_TZ, MAX_NAME, Item, Receipt, numbers

MAX_XML = 1024 * 1024

_WORD = re.compile(r"[^\W\d_]+")
_CYRILLIC = re.compile(r"[а-яіїєґ]", re.I)
_LATIN_I = str.maketrans("iI", "іІ")


def parse(data: bytes) -> Receipt | None:
    """The receipt; None when the file is anything but one of a purchase."""
    if len(data) > MAX_XML:
        return None
    text = signed.content(data)
    # Receipts declare no document type; entities are of no use here but to do harm.
    if text is None or b"<!DOCTYPE" in text:
        return None
    try:
        root = ElementTree.fromstring(text)
        found = _software(root) if root.tag == "CHECK" else _classic(root)
    except (ElementTree.ParseError, LookupError, ValueError, InvalidOperation):
        return None
    if found is None or not found.items or not found.total or found.total < 0:
        return None
    return found


def _classic(root: ElementTree.Element) -> Receipt | None:
    checks = list(root.iter("C"))
    if len(checks) != 1 or checks[0].get("T") != "0":  # 1: goods returned
        return None
    end = checks[0].find("E")
    if end is None:
        return None
    items = []
    for line in checks[0]:
        if line.tag == "P":
            quantity = None
            if "Q" in line.attrib and "PRC" in line.attrib:
                quantity = _quantity(Decimal(line.attrib["Q"]) / 1000, int(line.attrib["PRC"]))
            items.append(Item(_name(line.get("NM")), int(line.attrib["SM"]), quantity))
        elif line.tag == "D" and (amount := int(line.get("SM", "0"))):
            more = line.get("TR") == "1"
            items.append(Item("Надбавка" if more else "Знижка", amount if more else -amount))
    dat = root.find(".//DAT")
    till = end.get("FN") or (None if dat is None else dat.get("FN"))
    return Receipt(
        int(end.attrib["SM"]),
        _moment(end.attrib["TS"]),
        True,
        None,
        tuple(items),
        fiscal=numbers(till, end.get("NO")),
    )


def _software(root: ElementTree.Element) -> Receipt | None:
    def text(path: str) -> str:
        return (root.findtext(path) or "").strip()

    if text("CHECKHEAD/DOCTYPE") != "0" or text("CHECKHEAD/DOCSUBTYPE") not in ("", "0"):
        return None
    total = _kopiyky(text("CHECKTOTAL/SUM"))
    items = []
    discounts = 0
    for row in root.iterfind("CHECKBODY/ROW"):
        quantity = None
        if (count := row.findtext("AMOUNT")) and (price := row.findtext("PRICE")):
            quantity = _quantity(Decimal(count), _kopiyky(price))
        items.append(
            Item(_name(row.findtext("NAME")), _kopiyky(row.findtext("COST") or ""), quantity)
        )
        discounts += _kopiyky(row.findtext("DISCOUNTSUM") or "0")
    # Tills differ in whether the cost of a row is before its discount or after.
    if discounts and sum(i.amount for i in items) - discounts == total:
        items.append(Item("Знижка", -discounts))
    # The day comes first here: 31122026 and 235959.
    day, time = text("CHECKHEAD/ORDERDATE"), text("CHECKHEAD/ORDERTIME").zfill(6)
    at = _moment(day[4:] + day[2:4] + day[:2] + time)
    shop = _name(text("CHECKHEAD/POINTNM") or text("CHECKHEAD/ORGNM")) or None
    known = numbers(text("CHECKHEAD/CASHREGISTERNUM"), text("CHECKHEAD/ORDERTAXNUM"))
    return Receipt(total, at, True, shop, tuple(items), fiscal=known)


def _kopiyky(hryvnias: str) -> int:
    amount = Decimal(hryvnias) * 100
    if amount != int(amount):
        raise ValueError("a fraction of a kopiyka")
    return int(amount)


def _moment(stamp: str) -> int:
    """To the minute, as the QR code gives it."""
    at = datetime.strptime(stamp, "%Y%m%d%H%M%S").replace(second=0, tzinfo=LOCAL_TZ)
    return int(at.timestamp())


def _quantity(count: Decimal, price: int) -> str | None:
    if count == 1:
        return None
    return f"{count.normalize():f} × {price // 100}.{price % 100:02}".replace(".", ",")


def _name(text: str | None) -> str:
    """Tills print a Latin "i" in Ukrainian words; the search would never find them."""

    def fix(word: re.Match[str]) -> str:
        return word[0].translate(_LATIN_I) if _CYRILLIC.search(word[0]) else word[0]

    return _WORD.sub(fix, " ".join((text or "").split()))[:MAX_NAME].strip()
