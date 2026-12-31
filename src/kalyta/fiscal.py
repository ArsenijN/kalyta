"""The tax service's link to a receipt, put together from what is printed on it.

For receipts whose QR code could not be read. The numbers are easy to take for others:
the receipt's own is after "ЧЕК №", the till's after "ФН ПРРО"; those after "ПН" and "ІД"
are the seller's and find nothing.
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import datetime
from itertools import product
from urllib.parse import quote

from PIL import Image

from kalyta import qr_check

SITE = "https://cabinet.tax.gov.ua/cashregs/check?"
MAX_LINKS = 3

# A letter of the number may be read as one of the other alphabet.
_TO_LATIN = str.maketrans("АВСЕНІКМОРТХУЗЈабсеікморхуѕј", "ABCEHIKMOPTXY3Ja6ceikmopxysj")
_NUMBER = re.compile(
    r"\b[чy4][еe][кk]\s*[:№#]?\s*(?:№|ФН\b|N[oо°]?(?=\s)|N(?=\d{4}))?\s*(\w.*)$", re.I
)
_TILL = re.compile(r"(?:ПР+[ОO0]|(?<!\w)[ФΦ][НHN])\D{0,12}?([34]\d{9})(?!\d)", re.I)
_MOMENT = re.compile(
    r"(\d{2})[.,/-](\d{2})[.,/-](2\d{3})\D{1,6}(\d{2})[-:. ]{1,2}(\d{2})"
    r"(?:[-:. ]{1,2}(\d{2}))?(?!\d)"
)
# What a letter really is most often when it is a wrong one, the commonest mistakes first.
_USUAL = ("Jl", "Il", "1l", "0O", "O0", "o0", "qg", "9g", "Vv", "Cc", "Ss", "Uu", "Zz", "lI")
_ORDERS = (  # of what is in the link; every till has its own
    ("date", "time", "id", "sm", "fn"),
    ("id", "date", "time", "fn", "sm"),
    ("id", "fn", "sm", "date", "time"),
    ("fn", "id", "sm", "date", "time"),
    ("id", "date", "time", "sm", "fn"),
)


@dataclass(frozen=True, slots=True)
class Printed:
    """What is needed to find a receipt on the site."""

    number: str
    till: str
    at: datetime
    seconds: bool
    total: int

    def link(self, number: str | None = None) -> str:
        time = f"{self.at:%H:%M:%S}" if self.seconds else f"{self.at:%H:%M}"
        return (
            f"{SITE}id={number or self.number}&date={self.at:%Y%m%d}&time={quote(time)}"
            f"&fn={self.till}&sm={self.total // 100}.{self.total % 100:02}"
        )


def printed(text: str, total: int | None) -> Printed | None:
    """None if something of it is not there."""
    lines = text.splitlines()
    number = next((n for line in reversed(lines) if (n := _number(line))), None)
    till = _TILL.search(text)
    moments = [m for line in lines if (m := _MOMENT.search(line))]
    if number is None or till is None or not moments or total is None:
        return None
    day, month, year, hour, minute, second = max(moments, key=lambda m: m[6] is not None).groups()
    try:
        at = datetime(*map(int, (year, month, day, hour, minute, second or 0)))
    except ValueError:
        return None
    return Printed(number, till[1], at, second is not None, total)


def _number(line: str) -> str | None:
    found = _NUMBER.search(line)
    if found is None:
        return None
    number = found[1].strip().translate(_TO_LATIN)
    # "_" is often too faint; the numbers of software tills are of eleven letters.
    number = re.sub(r"\s+", "_" if len(re.sub(r"\s+", " ", number)) == 11 else "", number)
    good = re.fullmatch(r"[\w-]{4,20}", number, re.A) and any(map(str.isdigit, number))
    return number if good or re.fullmatch(r"[\w-]{11}", number, re.A) else None


def links(told: Printed) -> list[str]:
    """Where the receipt probably is: as it was read, then with the likeliest corrections."""
    numbers = [told.number]
    if sum(map(str.isdigit, told.number)) < 0.8 * len(told.number):
        for seen, meant in _USUAL:
            for n, letter in enumerate(told.number):
                if letter == seen:
                    numbers.append(told.number[:n] + meant + told.number[n + 1 :])
    return [told.link(number) for number in numbers[:MAX_LINKS]]


def confirmed(image: Image.Image, told: Printed) -> str | None:
    """The link out of a QR code that is there but too damaged to be read by itself."""
    printed = list(_written(told, told.number))
    # Any number of letters may be misread, but there must be as many of them.
    guesses = printed + (list(_written(told, "?" * 11)) if len(told.number) != 11 else [])
    only_number = [(text, places[: -len(told.till)]) for text, places in guesses]
    for seen in qr_check.look(image):
        link = (
            qr_check.restore(seen, only_number)
            or qr_check.restore(seen, guesses)
            or qr_check.confirm(seen, printed)
        )
        if link is not None:
            return link
    return None


def _written(told: Printed, number: str) -> Iterator[tuple[str, list[int]]]:
    """All the ways tills are known to write it, with where the numbers are: its own first."""
    whole, rest = divmod(told.total, 100)
    sums = {f"{whole}.{rest:02}", f"{whole}.{rest:02}".removesuffix("0")}
    if not rest:
        sums.add(str(whole))
    times = {f"{told.at:{form}}" for form in ("%H%M", "%H:%M", " %H:%M")}
    if told.seconds:
        times |= {f"{told.at:{form}}" for form in ("%H%M%S", "%H:%M:%S", " %H:%M:%S")}
    for order, time, total in product(_ORDERS, sorted(times), sorted(sums)):
        parts = {
            "id": number,
            "fn": told.till,
            "date": f"{told.at:%Y%m%d}",
            "time": time,
            "sm": total,
        }
        text = SITE + "&".join(f"{key}={parts[key]}" for key in order)
        places = []
        for key in ("id", "fn"):
            start = re.search(rf"[?&]{key}=", text)
            assert start is not None
            places += range(start.end(), start.end() + len(parts[key]))
        yield text, places
