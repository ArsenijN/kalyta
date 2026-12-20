"""Free-text allocation: ``"тітка 720 лампи, я 180"`` -> parts.

Grammar, one part per comma (not a decimal one), semicolon or line:
    [name] amount [note]     name = fund or person, may be empty
    name                     takes the remainder (at most one such part)
The amount is the first token that is a plain number (``720``, ``72,50``,
or with a currency suffix glued on); a separate currency word after it is
ignored. Names may contain digits as long as they are not a plain number.
A trailing ``!`` on a name confirms an emergency fund.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from kalyta.money import parse_amount

# A comma separates parts, except between two digits, where it is a decimal
# mark: "мама 113,50 хліб" is one part of 113.50, "тітка 720, я 180" are two.
_SEPARATORS = re.compile(r"[;\n]|(?<!\d),|,(?!\d)")
_CURRENCY_WORDS = {"грн", "₴", "uah", "гривень", "гривні"}


class ParseError(ValueError):
    """The text is not a valid allocation; the message is shown to the user."""


@dataclass(frozen=True, slots=True)
class TextPart:
    name: str  # "" when omitted
    amount: int | None  # kopiyky; None = remainder
    note: str | None
    confirmed: bool = False  # name ended with "!"


def _amount(token: str) -> int | None:
    """An amount, ignoring a sign: the operation already says which way money went."""
    return parse_amount(token.lstrip("+-−"))


def parse_allocation(text: str) -> list[TextPart]:
    parts: list[TextPart] = []
    for chunk in _SEPARATORS.split(text):
        tokens = chunk.split()
        if not tokens:
            continue
        index = next((i for i, t in enumerate(tokens) if _amount(t) is not None), None)
        if index is None:
            name_tokens, amount, note_tokens = tokens, None, []
        else:
            name_tokens, amount = tokens[:index], _amount(tokens[index])
            note_tokens = tokens[index + 1 :]
            if note_tokens and note_tokens[0].casefold() in _CURRENCY_WORDS:
                note_tokens = note_tokens[1:]
        name = " ".join(name_tokens)
        confirmed = name.endswith("!")
        name = name.rstrip("!").strip()
        if amount == 0:
            raise ParseError(f"«{chunk.strip()}»: сума не може бути нульовою")
        if amount is None and not name:
            continue
        parts.append(TextPart(name, amount, " ".join(note_tokens) or None, confirmed))

    if not parts:
        raise ParseError("Не бачу жодної частини. Приклад: «тітка 720 лампи, я 180»")
    if sum(p.amount is None for p in parts) > 1:
        raise ParseError("Без суми може бути лише одна частина — вона забирає залишок")
    return parts
