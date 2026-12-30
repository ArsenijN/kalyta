"""A payment service's statement («КВИТАНЦІЯ»), as marketplaces send for a deal.

It has no goods but several operations, each with its purpose: the seller's money,
the commission, the delivery. Those with the same authorization code were one charge
on the card, so together they are one receipt. Who was paid is not kept, unless it is
a company: then it is the shop.
"""

from __future__ import annotations

import re

from kalyta.receipt_text import MAX_NAME, Item, Receipt, moment

_START = re.compile(r"^.*Дата та час здійснення операції", re.M)
# Older statements have it after the sums, and call the terminal a device.
_PURPOSE = re.compile(
    r"Призначення платіжної операції:\s*(\S.*?)\s*(?:Сума та валюта|\n\s*\n|\Z)", re.S
)
_PAID = re.compile(r"Всього сплачено:\s*(\d[\d ]*),(\d{2})\s*грн")
_CODE = re.compile(r"Код авторизації:\s*(\w+)")
_TERMINAL = re.compile(r"Ідентифікатор платіжного (?:термінала|пристрою):[ ]*(\S+(?: \S+)*)")
_DEAL = re.compile(r",?\s*(?:за угодою|ідентифікатор угоди:?)\s*№?\s*\w+.*$", re.S)
_SERVICE = re.compile(r"^(?:Переказ коштів )?за послугу [\"«“](.+)[\"»”]$", re.I)

# NovaPay's, for what was paid for at Nova Poshta. A fiscal receipt of the same payment follows.
_NOVAPAY = re.compile(r"Загальна сплачена сума:\s*(\d[\d ]*),(\d{2})\s*грн")
_TRANSFER = re.compile(r"Сума переказу:\s*(\d[\d ]*),(\d{2})\s*грн")
_FEE = re.compile(r"Сума комісії:\s*(\d[\d ]*),(\d{2})\s*грн")
_PARCEL = re.compile(r"Номер ЕН/товарного\s+(\d+)")
_COMPANY = re.compile(r"ПІБ/Назва\s+\S[^\n]*?[\"«“]([^\"»”\n]+)[\"»”]")
# The card was charged when the order was taken; the receipt may be printed hours later.
_ORDERED = re.compile(r"^.*Дата і час отримання.*$", re.M)


def parse(text: str, *, now: int) -> list[Receipt]:
    """The charges on the statement; empty when the text is something else."""
    if paid := _NOVAPAY.search(text):
        return _novapay(text, _sum(paid), now)
    starts = [m.start() for m in _START.finditer(text)]
    charges: dict[str, list[tuple[str, Item]]] = {}
    for start, end in zip(starts, [*starts, len(text)][1:], strict=True):
        operation = text[start:end]
        purpose, paid = _PURPOSE.search(operation), _PAID.search(operation)
        if purpose is None or paid is None:
            return []  # better nothing than a part of the sum
        amount = _sum(paid)
        code = _CODE.search(operation)
        item = Item(_name(purpose[1]), amount)
        charges.setdefault(code[1] if code else "", []).append((operation, item))
    found = []
    for operations in charges.values():
        first = operations[0][0]
        items = tuple(item for _, item in operations if item.amount)
        at, exact = moment(first.splitlines()[:1], now)
        terminal = _TERMINAL.search(first)
        shop = terminal[1][:MAX_NAME] if terminal else None
        found.append(Receipt(sum(i.amount for i in items), at, exact, shop, items))
    return [r for r in found if r.items]


def _novapay(text: str, total: int, now: int) -> list[Receipt]:
    moved, fees = [[_sum(m) for m in p.finditer(text)] for p in (_TRANSFER, _FEE)]
    if not total or sum(moved) + sum(fees) != total:
        return []
    parcels = _PARCEL.findall(text)
    if len(parcels) != len(moved):
        parcels = [""] * len(moved)
    items = [
        Item(f"Оплата за ЕН/замовлення {parcel}".strip(), amount)
        for parcel, amount in zip(parcels, moved, strict=True)
    ]
    items += [Item("Комісія за переказ", sum(fees))] if sum(fees) else []
    ordered = _ORDERED.search(text)
    at, exact = moment([ordered[0]] if ordered else text.splitlines()[:3], now)
    company = _COMPANY.search(text)
    shop = company[1].strip()[:MAX_NAME] if company else "НоваПей"
    return [Receipt(total, at, exact, shop, tuple(items))]


def _sum(match: re.Match[str]) -> int:
    return int(match[1].replace(" ", "")) * 100 + int(match[2])


def _name(purpose: str) -> str:
    text = _DEAL.sub("", " ".join(purpose.split()))
    service = _SERVICE.match(text)
    name = (service[1] if service else text)[:MAX_NAME].strip() or "Платіж"
    return name[0].upper() + name[1:]
