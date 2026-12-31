"""The check bytes of QR codes: made, and used to correct the mistakes in what was seen."""

from __future__ import annotations

from collections.abc import Sequence
from functools import cache


def _tables() -> tuple[list[int], list[int]]:
    powers, value = [], 1
    for _ in range(255):
        powers.append(value)
        value = value << 1 ^ (0x11D if value & 0x80 else 0)
    logs = [0] * 256
    for n, power in enumerate(powers):
        logs[power] = n
    return powers * 2, logs


_POWERS, _LOGS = _tables()


@cache
def _steps(count: int) -> list[int]:
    """For each leading byte, what the division takes away: all the check bytes at once."""
    generator = [1]
    for n in range(count):
        longer = [*generator, 0]
        for i, factor in enumerate(generator):
            longer[i + 1] ^= _POWERS[_LOGS[factor] + n]
        generator = longer
    return [
        int.from_bytes(bytes(_POWERS[_LOGS[f] + _LOGS[lead]] if lead else 0 for f in generator[1:]))
        for lead in range(256)
    ]


def check_bytes(data: bytes, count: int) -> bytes:
    """Reed-Solomon."""
    steps, high, low = _steps(count), 8 * (count - 1), (1 << 8 * (count - 1)) - 1
    rest = 0
    for byte in data:
        rest = (rest & low) << 8 ^ steps[rest >> high ^ byte]
    return rest.to_bytes(count)


def corrected(word: bytes, count: int) -> bytes | None:
    """Data with its ``count`` check bytes, up to half as many wrong bytes put right."""
    signs = _signs(word, count)
    if not any(signs):
        return word
    # Berlekamp and Massey: the shortest rule that all the signs follow.
    rule, before = [1], [1]
    size, since, last = 0, 1, 1
    for n in range(count):
        off = 0
        for i, factor in enumerate(rule[: n + 1]):
            off ^= _times(factor, signs[n - i])
        if not off:
            since += 1
            continue
        by = _over(off, last)
        longer = rule + [0] * (len(before) + since - len(rule))
        for i, factor in enumerate(before):
            longer[i + since] ^= _times(by, factor)
        if 2 * size <= n:
            size, before, last, since = n + 1 - size, rule, off, 1
        else:
            since += 1
        rule = longer
    if 2 * size > count:
        return None
    # The rule is zero where a byte is wrong; Forney's formula tells by how much.
    amounts = [0] * count
    for n in range(count):
        for i, factor in enumerate(rule[: n + 1]):
            amounts[n] ^= _times(factor, signs[n - i])
    slope = [0 if i % 2 else factor for i, factor in enumerate(rule[1:])]
    right = bytearray(word)
    wrong = 0
    for place in range(len(word)):
        power = len(word) - 1 - place
        back = _POWERS[-power % 255]
        if _value(rule, back):
            continue
        steep = _value(slope, back)
        if not steep:
            return None
        right[place] ^= _times(_POWERS[power], _over(_value(amounts, back), steep))
        wrong += 1
    if wrong != size or any(_signs(right, count)):
        return None
    return bytes(right)


def _signs(word: bytes | bytearray, count: int) -> list[int]:
    """All zeros if there are no mistakes."""
    return [_value(word[::-1], _POWERS[n]) for n in range(count)]


def _value(factors: Sequence[int], at: int) -> int:
    """Of the polynomial, the lowest power first."""
    value = 0
    for factor in reversed(factors):
        value = _times(value, at) ^ factor
    return value


def _times(a: int, b: int) -> int:
    return _POWERS[_LOGS[a] + _LOGS[b]] if a and b else 0


def _over(a: int, b: int) -> int:
    return _POWERS[_LOGS[a] - _LOGS[b] + 255] if a else 0
