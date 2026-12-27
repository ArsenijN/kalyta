"""Free-text allocation: ``"мама 720 лампи, я 180"`` -> parts.

Grammar, one part per comma (not a decimal one), semicolon or line:
    [name] amount [note]     name = fund or person, may be empty
    [name] 50% [note]        a share of the whole operation
    name                     takes the remainder (at most one such part)
    name: note               the same, with a note
    я note                   the same for the owner: "я подарунок"
    к: note                  a comment: the owner's part, up to ";" or a new line,
                             so commas and numbers in it are just text
The amount is the first token that is a plain number (``720``, ``72,50``,
or with a currency suffix glued on); a separate currency word after it is
ignored. Names may contain digits as long as they are not a plain number.
A trailing ``!`` on a name confirms an emergency fund.
A ``#tag`` anywhere in a part sets its category (``_`` for a space); a part
that is only a tag (``#кафе``) puts the whole transaction under it.
Anything in double quotes is plain text: ``я 100 "2 кави, булочка"``.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, replace

from kalyta.money import parse_amount

# A comma separates parts, except between two digits, where it is a decimal
# mark: "мама 113,50 хліб" is one part of 113.50, "мама 720, я 180" are two.
_SEPARATORS = re.compile(r"[;\n]|(?<!\d),|,(?!\d)")
# "к: ..." at the start of a part (also typed with a Latin k): the rest of the line is a note.
_COMMENT = re.compile(r"(?:^|(?<=[;\n,]))\s*(?:к|k|коментар)\s*:([^;\n]*)", re.IGNORECASE)
_CURRENCY_WORDS = {"грн", "₴", "uah", "гривень", "гривні"}


class ParseError(ValueError):
    """The text is not a valid allocation; the message is shown to the user."""


class MissingPartError(ParseError):
    """The parts do not cover the whole amount."""

    def __init__(self, message: str, missing: int) -> None:
        super().__init__(message)
        self.missing = missing  # kopiyky, positive


@dataclass(frozen=True, slots=True)
class TextPart:
    name: str  # "" when omitted
    amount: int | None  # kopiyky; None = remainder
    note: str | None
    confirmed: bool = False  # name ended with "!"
    tag: str | None = None  # category, without "#"
    percent: int | None = None  # share of the whole in 1/100 %; then amount is None

    @property
    def remainder(self) -> bool:
        """Neither an amount nor a share: takes what is left."""
        return self.amount is None and self.percent is None


def _amount(token: str) -> int | None:
    """An amount, ignoring a sign: the operation already says which way money went."""
    return parse_amount(token.lstrip("+-−"))


_PERCENT = re.compile(r"^(\d{1,3})(?:[.,](\d{1,2}))?%$")


def _percent(token: str) -> int | None:
    """ "50%" / "33,3%" -> 5000 / 3330."""
    match = _PERCENT.match(token)
    if match is None:
        return None
    return int(match[1]) * 100 + int((match[2] or "0").ljust(2, "0"))


def _is_size(token: str) -> bool:
    return _amount(token) is not None or _percent(token) is not None


def _take_tag(chunk: str) -> tuple[list[str], str | None]:
    """The words of a part without its ``#tag``, and the tag."""
    tokens = chunk.split()
    tags = [t[1:] for t in tokens if t.startswith("#") and len(t) > 1]
    if len(tags) > 1:
        raise ParseError(f"«{chunk.strip()}»: одна частина — одна категорія")
    words = [t for t in tokens if not (t.startswith("#") and len(t) > 1)]
    return words, tags[0] if tags else None


def _named_note(tokens: list[str]) -> tuple[list[str], list[str]] | None:
    """``мама: за квитки`` / ``я подарунок`` -> name words, note words."""
    if tokens[0].casefold() == "я" and not _is_size(tokens[1]) and tokens[1] != ":":
        return tokens[:1], tokens[1:]
    for i, token in enumerate(tokens):
        if _is_size(token):
            return None  # an amount first: the colon belongs to the note
        if token.endswith(":"):
            name, rest = [*tokens[:i], token[:-1]], tokens[i + 1 :]
            if not rest or _is_size(rest[0]):
                return None  # "мама: 120 хліб" is an ordinary part
            return name, rest
    return None


_QUOTED = re.compile(r'["“”„]([^"“”„\n]*)["“”„]')
_HELD = re.compile("\ue000(\\d+)\ue001")


def quote(text: str, *, name: bool = False) -> str:
    """Text for one place of an allocation, in quotes if it would be read as syntax."""
    text = " ".join(text.split()).replace('"', "'")
    words = text.split()
    special = any(c in text for c in ",;#“”„") or (
        name and (text.endswith(("!", ":")) or any(_is_size(w) or w.endswith(":") for w in words))
    )
    if not name and words and words[0].casefold() in _CURRENCY_WORDS:
        special = True
    return f'"{text}"' if special else text


def parse_allocation(text: str) -> list[TextPart]:
    held: list[str] = []

    def hold(match: re.Match[str]) -> str:
        held.append(" ".join(match[1].split()))
        return f"\ue000{len(held) - 1}\ue001"

    def release(value: str) -> str:
        return _HELD.sub(lambda m: held[int(m[1])], value)

    text = _QUOTED.sub(hold, re.sub("[\ue000\ue001]", "", text))
    try:
        parts = _parse(text)
    except ParseError as exc:
        raise ParseError(release(str(exc))) from None
    return [
        replace(p, name=release(p.name), note=release(p.note) or None if p.note else None)
        for p in parts
    ]


def _parse(text: str) -> list[TextPart]:
    parts: list[TextPart] = []

    def comment(match: re.Match[str]) -> str:
        words, tag = _take_tag(match[1])
        if words or tag:
            parts.append(TextPart("", None, " ".join(words) or None, tag=tag))
        return ""

    text = re.sub(r"(?<=\d)\s+%", "%", text)  # "50 %"
    for chunk in _SEPARATORS.split(_COMMENT.sub(comment, text)):
        tokens, tag = _take_tag(chunk)
        if len(tokens) > 1 and (named := _named_note(tokens)) is not None:
            name = " ".join(named[0]).strip()
            confirmed = name.endswith("!")
            parts.append(
                TextPart(name.rstrip("!").strip(), None, " ".join(named[1]), confirmed, tag)
            )
            continue
        tokens = [t.rstrip(":") for t in tokens[:1]] + tokens[1:]
        if not tokens and tag is None:
            continue
        index = next((i for i, t in enumerate(tokens) if _is_size(t)), None)
        percent = None
        if index is None:
            name_tokens, amount, note_tokens = tokens, None, []
        else:
            name_tokens, amount = tokens[:index], _amount(tokens[index])
            percent = _percent(tokens[index])
            note_tokens = tokens[index + 1 :]
            if note_tokens and note_tokens[0].casefold() in _CURRENCY_WORDS:
                note_tokens = note_tokens[1:]
        name = " ".join(name_tokens)
        confirmed = name.endswith("!")
        name = name.rstrip("!").strip()
        if amount == 0:
            raise ParseError(f"«{chunk.strip()}»: сума не може бути нульовою")
        if percent is not None and not 0 < percent <= 10_000:
            raise ParseError(f"«{chunk.strip()}»: відсоток має бути від 0 до 100")
        if amount is None and percent is None and not name and tag is None:
            continue
        parts.append(TextPart(name, amount, " ".join(note_tokens) or None, confirmed, tag, percent))

    if not parts:
        raise ParseError(
            "Не бачу жодної частини. Формат: хто або фонд, сума, коментар; частини — через кому"
        )
    if sum(p.remainder for p in parts) > 1:
        raise ParseError("Без суми може бути лише одна частина — вона забирає залишок")
    return parts


_THOUSANDS = re.compile(r"(?<=\d)[ \u00a0](?=\d{3}(?!\d))")
_COMMENT_SEPARATORS = re.compile(r"[+;\n]|(?<!\d),|,(?!\d)")


def parse_comment(text: str) -> list[tuple[str, int]]:
    """A payment's own comment that says what it consists of: names with amounts.

    "Десятина 1 200,50₴ + Цдака (100 грн)" -> both; [] if it is any other text.
    """
    text = _THOUSANDS.sub("", text.replace("(", " ").replace(")", " "))
    parts = []
    for chunk in _COMMENT_SEPARATORS.split(text):
        words = chunk.split()
        if len(words) > 2 and words[-1].casefold().rstrip(".") in _CURRENCY_WORDS:
            words.pop()
        if len(words) < 2:
            return []
        amount = parse_amount(words[-1].rstrip("."))
        name = " ".join(words[:-1]).strip(" :—–-")
        if not amount or not name:
            return []
        parts.append((name, amount))
    return parts
