"""Formatting and parsing of UAH amounts (stored as integer kopiyky)."""

from __future__ import annotations

import re

_AMOUNT = re.compile(r"^(\d{1,9})(?:[.,](\d{1,2}))?(?:грн|₴)?$", re.IGNORECASE)


def format_money(kop: int, *, sign: bool = False) -> str:
    """Kopiyky to text with a typographic minus; with ``sign`` positives get a plus."""
    prefix = "−" if kop < 0 else ("+" if sign and kop > 0 else "")
    whole, frac = divmod(abs(kop), 100)
    return f"{prefix}{whole:,}".replace(",", " ") + f",{frac:02d} ₴"


def parse_amount(token: str) -> int | None:
    """``"156"``, ``"156,5"``, ``"156.50"`` (optionally with a currency suffix) -> kopiyky."""
    match = _AMOUNT.match(token.strip())
    if match is None:
        return None
    whole, frac = match.groups()
    return int(whole) * 100 + int((frac or "0").ljust(2, "0"))
