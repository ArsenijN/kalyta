"""What a fiscal receipt says, out of the text read from its photo and its QR code.

The text is full of misread letters and digits, so nothing is taken on trust:
the prices chosen are those that add up to the total, and the total is known
from the bank or the QR code whenever possible. The owner corrects the rest.
"""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from itertools import combinations, takewhile
from urllib.parse import parse_qs, urlsplit
from zoneinfo import ZoneInfo

LOCAL_TZ = ZoneInfo("Europe/Kyiv")
MAX_CHOICE = 14  # prices to try all the combinations of
MAX_NAME = 100

_DATE = re.compile(r"(\d{2})\s?[.,/-]\s?(\d{2})[.,/ -]\s?(2\d{3})(?:\D{1,6}(\d{2})[-:. ](\d{2}))?")
_AMOUNT = re.compile(r"(?<![\d.,])(\d{1,6}|\d{1,3} \d{3})[.,] ?(\d{2})(?!\d*[.,:]?\d*%)")
# At the end of a line; the tax letter after it is often read as a digit or a sign.
_PRICE = re.compile(
    r"(?<![\d.,])(\d{1,6}|\d{1,3} \d{3})[.,] ?(\d{2})(?:\d|\s?[^\d\s]{1,2}|\s\d)?\s*$"
)
_NO_COMMA = re.compile(r"(\d{1,4})(\d{2})(?: \S)?")  # a price whose comma was not seen
_QUANTITY = re.compile(
    r"(\d{1,4}(?:[.,]\d{1,3})?)\s*(?:шт|кг)?\s*[xх*×]\s*(\d{1,6}[.,] ?\d{2})", re.I
)
_TOTAL = re.compile(r"\bсум[аи]\b|до\s*сплати|зго[тr][іi][вb]к|\bразом\b|\bвсього\b|\bгрн\b", re.I)
_EACH = re.compile(r"\bціна\b", re.I)  # of one piece or kilogram: not what was paid
_DISCOUNT = re.compile(r"знижк", re.I)
# After the goods: payment details, taxes, the total.
_AFTER = re.compile(
    r"\bсума\b|до\s*сплати|зготівк|готівка|\bбанк|еква[йи]р|терм[іи]нал|торговець|\bпродаж\b"
    r"|вид операц|\bоплата\b|платіжн|\bепз\b|\brrn\b|транзакц|\bкартка",
    re.I,
)
_SERVICE = re.compile(r"уктз|штрих|[- ]код\b|\bпдв\b|\bакциз|\bкасир|\bчек\b|\bек[: ]|знижка", re.I)
_CODES = re.compile(r"^\W*(?:(?:арт|дрт|код|ко|no|n|мо|№)\b\W*)*(?:\d{3,}\W+)?", re.I)


@dataclass(frozen=True, slots=True)
class Item:
    name: str
    amount: int
    quantity: str | None = None  # "1.250 x 64.00", as printed


@dataclass(frozen=True, slots=True)
class Receipt:
    total: int | None = None
    printed_at: int | None = None
    exact_time: bool = False  # with hours and minutes, not only the day
    shop: str | None = None
    items: tuple[Item, ...] = ()

    @property
    def missing(self) -> int:
        """What the items lack to the total; below zero: they come to more."""
        return (self.total or 0) - sum(i.amount for i in self.items)

    @property
    def adds_up(self) -> bool:
        return self.total is not None and self.missing == 0

    @property
    def clean(self) -> bool:
        """Adds up, and not by chance: a price with nothing bought for it is a stray one."""
        return self.adds_up and all(i.name for i in self.items)


def parse_qr(text: str) -> Receipt | None:
    """The tax service's link on a fiscal receipt: the sum and the moment, exactly."""
    url = urlsplit(text.strip())
    if url.scheme != "https" or url.hostname != "cabinet.tax.gov.ua":
        return None
    query = {k: v[0].strip() for k, v in parse_qs(url.query).items()}
    total = re.fullmatch(r"(\d{1,7})(?:[.,](\d{2}))?", query.get("sm", ""))
    moment = re.sub(r"\D", "", query.get("date", "") + query.get("time", ""))[:12]
    if total is None or len(moment) != 12:
        return None
    try:
        at = datetime.strptime(moment, "%Y%m%d%H%M").replace(tzinfo=LOCAL_TZ)
    except ValueError:
        return None
    return Receipt(
        total=_kopiyky(total[1], total[2] or "00"), printed_at=int(at.timestamp()), exact_time=True
    )


def read(texts: Iterable[str], *, now: int, total: int | None = None) -> Receipt:
    """Read the same receipt until its prices add up; else what came closest.

    ``total`` is what it must come to, when that is known already.
    """
    seen: list[list[str]] = []
    readings: list[Receipt] = []
    for text in texts:
        # A wide gap is kept as two spaces: "lamp 1   146.00" is not 1 146.00.
        seen.append([line for raw in text.splitlines() if (line := _spaced(raw))])
        agreed = total or _total(line for lines in seen for line in lines)
        readings = [_parse(lines, now, agreed) for lines in seen]
        if any(r.clean and (r.printed_at or total) for r in readings):
            break
    if not readings:
        return Receipt(total=total)
    chosen = min(readings, key=lambda r: (not r.clean, abs(r.missing), -len(r.items)))
    # Another reading may have made out the date or the shop.
    dated = max(readings, key=lambda r: (r.exact_time, r.printed_at is not None))
    shop = next((r.shop for r in (chosen, *readings) if r.shop), None)
    return replace(chosen, printed_at=dated.printed_at, exact_time=dated.exact_time, shop=shop)


def _spaced(line: str) -> str:
    return "  ".join(" ".join(part.split()) for part in re.split(r"\s{3,}", line.strip()))


def has_total(text: str) -> bool:
    return _total(text.splitlines()) is not None


def _parse(lines: list[str], now: int, total: int | None) -> Receipt:
    after = (i for i, line in enumerate(lines) if i > 2 and _AFTER.search(line))
    goods = lines[: next(after, None)]
    printed_at, exact = _moment(lines, now)
    return Receipt(total, printed_at, exact, _shop(lines), _named(goods, _choose(goods, total)))


def _kopiyky(whole: str, frac: str) -> int:
    return int(whole.replace(" ", "")) * 100 + int(frac)


def _total(lines: Iterable[str]) -> int | None:
    """The amount that the lines about the total agree on."""
    votes: Counter[int] = Counter()
    for line in lines:
        if _TOTAL.search(line) and not _SERVICE.search(line):
            votes.update({_kopiyky(m[1], m[2]) for m in _AMOUNT.finditer(line)})
    votes.pop(0, None)
    return max(votes, key=lambda amount: (votes[amount], amount), default=None)


def _moment(lines: list[str], now: int) -> tuple[int | None, bool]:
    """The latest moment printed that is not in the future, the exact ones first."""
    today = datetime.fromtimestamp(now, LOCAL_TZ)
    found = []
    for line in lines:
        for m in _DATE.finditer(line):
            day, month, year = int(m[1]), int(m[2]), int(m[3])
            if not today.year - 3 <= year <= today.year:  # one digit misread
                year = today.year
            hour, minute = int(m[4] or 12), int(m[5] or 0)
            try:
                at = datetime(year, month, day, hour, minute, tzinfo=LOCAL_TZ)
                if at > today + timedelta(days=1):
                    at = at.replace(year=year - 1)
            except ValueError:
                continue
            found.append((m[4] is not None, int(at.timestamp())))
    if not found:
        return None, False
    exact, at = max(found)
    return at, exact


def _prices(goods: list[str]) -> list[tuple[int, int]]:
    """(line, amount) of everything at the end of a line that looks like a price."""
    result = []
    for i, line in enumerate(goods):
        if _QUANTITY.search(line) and not _PRICE.search(_QUANTITY.sub("", line)):
            continue  # "1.250 x 64.00" is not what was paid
        if _DATE.search(line) or _EACH.search(line):
            continue
        if (m := _PRICE.search(line)) and (amount := _kopiyky(m[1], m[2])):
            # The minus is printed right before the sum; the word may be misread.
            minus = line[: m.start()].endswith(("-", "−")) or _DISCOUNT.search(line)
            result.append((i, -amount if minus else amount))
    return result


def _choose(goods: list[str], total: int | None) -> list[tuple[int, int]]:
    """The prices that add up to the total: as many as possible, the later ones of equals
    (the price of one piece is printed above what was paid for all)."""
    prices = _prices(goods)
    if total is not None and sum(a for _, a in prices) != total:
        bare = ((i, _NO_COMMA.fullmatch(line)) for i, line in enumerate(goods))
        prices = sorted([*prices, *((i, _kopiyky(m[1], m[2])) for i, m in bare if m)])
    if total is None or sum(a for _, a in prices) == total:
        return prices
    most = total - sum(a for _, a in prices if a < 0)  # before the discounts
    fitting = [p for p in prices if p[1] <= most][-MAX_CHOICE:]
    for size in range(len(fitting), 0, -1):
        hits = [c for c in combinations(fitting, size) if sum(a for _, a in c) == total]
        if hits:
            return list(max(hits, key=lambda c: [i for i, _ in c]))
    return fitting


def _named(goods: list[str], prices: list[tuple[int, int]]) -> tuple[Item, ...]:
    items = []
    start = 0
    for i, amount in prices:
        same = _words(_PRICE.sub("", goods[i]), least=3)
        above = goods[start:i]
        counted = (m for line in reversed(goods[start : i + 1]) if (m := _QUANTITY.search(line)))
        quantity = next(counted, None)
        parts = [same] if same else []
        # Between the bar code and the price there is nothing but the name.
        coded = any(_is_code(line) for line in above)
        for line in reversed(above):
            if _QUANTITY.search(line):
                continue
            # Enough of a name, unless it begins in the middle of one.
            enough = sum(map(str.isalpha, "".join(parts))) >= 12 and not parts[0][0].islower()
            if enough and not coded:
                break
            words = _words(line)
            if not words:
                if parts:
                    break
                continue
            parts.insert(0, words)
        name = "Знижка" if amount < 0 else " ".join(parts)[:MAX_NAME].strip()
        printed = f"{quantity[1]} × {quantity[2]}" if quantity else None
        items.append(Item(name, amount, printed))
        start = i + 1
    return tuple(items)


def _is_code(line: str) -> bool:
    return not _words(line) and re.search(r"\d{4,}", line) is not None


def _words(line: str, least: int = 4) -> str:
    """The line if it can be a part of a name; codes and service lines are not."""
    if _SERVICE.search(line) or _PRICE.search(line):
        return ""
    line = re.sub(r"^\d{1,2}  ", "", line)  # the number of the item, in a column of its own
    text = _CODES.sub("", " ".join(line.split())).strip(" -—.,:;|/\\_=~*'`")
    letters, digits = sum(map(str.isalpha, text)), sum(map(str.isdigit, text))
    return text if letters >= least and letters > digits else ""


def _shop(lines: list[str]) -> str | None:
    # Printed above the goods; a photo may begin right with them, and then there is none.
    head = list(takewhile(lambda line: not _SERVICE.search(line), lines[:6]))
    for line in head:
        if m := re.search(r"[\"«“”](.{3,}?)[\"»“”]", line):
            return m[1].strip()[:MAX_NAME]
    return next((line[:MAX_NAME] for line in head if sum(map(str.isalpha, line)) >= 6), None)
