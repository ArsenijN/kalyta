"""Confirms what a QR code says when it is too damaged to be read.

A receipt's code is a link made of what is also printed: the moment, the sum, the numbers of
the till and of the receipt. The latter is mixed letters, and one misread leads nowhere. But
the check bytes of a code depend on every letter: those of a wrong guess differ from the seen
ones in half of the bits, those of the right one only where the paper is damaged.

``restore`` needs less: with everything but the numbers put right from the print, there are
often few enough mistakes left for the check bytes to correct, as in any code.
"""

from __future__ import annotations

import heapq
from collections.abc import Sequence
from dataclasses import dataclass
from functools import cache
from itertools import combinations

import zxingcpp
from PIL import Image

from kalyta.reed_solomon import check_bytes, corrected

MAX_VERSION = 15
MAX_RESTORED = 12
MAX_GUESSES = 4  # the best of the ways a till may write its link
DIGITS = "0123456789"
LETTERS = DIGITS + "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ-_"
_LEVELS = "LMQH"
_TOTAL = (26, 44, 70, 100, 134, 172, 196, 242, 292, 346, 404, 466, 532, 581, 655)
_CHECK = {  # check bytes in each block, by version
    "L": (7, 10, 15, 20, 26, 18, 20, 24, 30, 18, 20, 24, 26, 30, 22),
    "M": (10, 16, 26, 18, 24, 16, 18, 22, 22, 26, 30, 22, 22, 24, 24),
    "Q": (13, 22, 18, 26, 18, 24, 18, 22, 20, 24, 28, 26, 24, 20, 30),
    "H": (17, 28, 22, 16, 22, 28, 26, 26, 24, 28, 24, 28, 22, 24, 24),
}
_BLOCKS = {
    "L": (1, 1, 1, 1, 1, 2, 2, 2, 2, 4, 4, 4, 4, 4, 6),
    "M": (1, 1, 1, 2, 2, 4, 4, 4, 5, 5, 5, 8, 9, 9, 10),
    "Q": (1, 1, 2, 2, 4, 4, 6, 6, 8, 8, 8, 10, 12, 16, 12),
    "H": (1, 1, 2, 4, 4, 4, 5, 6, 8, 8, 11, 11, 16, 16, 18),
}
_MASKS = (
    lambda y, x: (y + x) % 2 == 0,
    lambda y, x: y % 2 == 0,
    lambda y, x: x % 3 == 0,
    lambda y, x: (y + x) % 3 == 0,
    lambda y, x: (y // 2 + x // 3) % 2 == 0,
    lambda y, x: y * x % 2 + y * x % 3 == 0,
    lambda y, x: (y * x % 2 + y * x % 3) % 2 == 0,
    lambda y, x: ((y + x) % 2 + y * x % 3) % 2 == 0,
)
# What reading a photo confuses; the likeliest mistakes go first.
CONFUSED = ("l1IiJj", "0OoQD", "9gq", "6bG", "8B", "5Ss", "2Zz", "CcGe", "Kk")
CONFUSED += ("UuVvNn", "Ww", "Xx", "Pp", "Mm", "_-", "Tt7", "4A", "hbnHN", "Yy", "3E")


@dataclass(frozen=True, slots=True)
class Shape:
    version: int
    level: str
    mask: int

    @property
    def check(self) -> int:
        return _CHECK[self.level][self.version - 1]

    @property
    def sizes(self) -> tuple[int, ...]:
        """Data bytes in each block; the later ones may be a byte longer."""
        count = _BLOCKS[self.level][self.version - 1]
        size, longer = divmod(_TOTAL[self.version - 1], count)
        return tuple(size - self.check + (n >= count - longer) for n in range(count))


# --- the code as it was printed ----------------------------------------------------


def encode(text: bytes, shape: Shape) -> tuple[bytes, ...] | None:
    """The data of each block, all of it in the byte mode as tills do; None if too long."""
    room = sum(shape.sizes)
    wide = 16 if shape.version > 9 else 8
    bits = (0b0100 << wide | len(text)) << 8 * len(text) | int.from_bytes(text)
    size = 4 + wide + 8 * len(text)
    if size > 8 * room:
        return None
    end = min(4, 8 * room - size)
    size, bits = size + end, bits << end
    bits <<= -size % 8
    data = bits.to_bytes((size + 7) // 8)
    data += bytes(0xEC if n % 2 == 0 else 0x11 for n in range(room - len(data)))
    blocks, start = [], 0
    for one in shape.sizes:
        blocks.append(data[start : start + one])
        start += one
    return tuple(blocks)


@cache
def _path(version: int) -> tuple[tuple[int, int], ...]:
    """(row, column) of the modules with data, in their order."""
    side = 17 + 4 * version
    fixed = {(6, n) for n in range(side)} | {(n, 6) for n in range(side)}
    fixed |= {(y, x) for y in range(9) for x in range(9)}
    fixed |= {(y, x) for y in range(9) for x in range(side - 8, side)}
    fixed |= {(x, y) for y, x in fixed}
    if version > 6:
        corner = {(y, x) for y in range(6) for x in range(side - 11, side - 8)}
        fixed |= corner | {(x, y) for y, x in corner}
    if version > 1:
        count = version // 7 + 2
        step = (version * 4 + count * 2 + 1) // (count * 2 - 2) * 2
        at = [6, *sorted(side - 7 - n * step for n in range(count - 1))]
        last = at[-1]
        for y in at:
            for x in at:
                if (y, x) not in ((6, 6), (6, last), (last, 6)):
                    fixed |= {(y + i, x + j) for i in range(-2, 3) for j in range(-2, 3)}
    path = []
    up = True
    for right in (*range(side - 1, 6, -2), 5, 3, 1):
        for n in range(side):
            y = side - 1 - n if up else n
            path += [(y, x) for x in (right, right - 1) if (y, x) not in fixed]
        up = not up
    return tuple(path)


# --- what was seen of it ---------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Seen:
    shape: Shape
    data: tuple[bytes, ...]  # by blocks, with mistakes
    check: tuple[bytes, ...]


def look(image: Image.Image) -> list[Seen]:
    """The codes that were found but could not be read, each as most of the attempts saw it."""
    attempts: dict[Shape, list[list[bool]]] = {}
    for scale in (1.0, 1.5, 0.7):
        size = (round(image.width * scale), round(image.height * scale))
        at_scale = image if scale == 1.0 else image.resize(size, Image.Resampling.BICUBIC)
        for way in (
            zxingcpp.Binarizer.LocalAverage,
            zxingcpp.Binarizer.GlobalHistogram,
        ):
            for code in zxingcpp.read_barcodes(
                at_scale,
                formats=zxingcpp.BarcodeFormat.QRCode,
                binarizer=way,
                return_errors=True,
            ):
                if (taken := _modules(code)) is not None:
                    attempts.setdefault(taken[0], []).append(taken[1])
    return [_seen(shape, bits) for shape, bits in attempts.items()]


def _modules(code: zxingcpp.Barcode) -> tuple[Shape, list[bool]] | None:
    extra = code.extra or {}
    version = str(extra.get("Version", ""))
    if not version.isdigit() or not 1 <= int(version) <= MAX_VERSION:
        return None
    shape = Shape(int(version), str(code.ec_level), int(extra.get("DataMask", 0)))
    picture = Image.fromarray(code.to_image(scale=1, add_quiet_zones=False)).convert("L")
    if picture.width != 17 + 4 * shape.version or shape.level not in _LEVELS:
        return None
    dark, masked = picture.load(), _MASKS[shape.mask]
    assert dark is not None
    return shape, [
        (dark[x, y] < 128) != masked(y, x)  # type: ignore[operator]
        for y, x in _path(shape.version)
    ]


def _seen(shape: Shape, attempts: Sequence[Sequence[bool]]) -> Seen:
    bits = [2 * sum(votes) > len(votes) for votes in zip(*attempts, strict=True)]
    stream = bytes(
        sum(bit << 7 - k for k, bit in enumerate(bits[n * 8 : n * 8 + 8]))
        for n in range(_TOTAL[shape.version - 1])
    )
    data: list[bytearray] = [bytearray() for _ in shape.sizes]
    given = iter(stream)
    for n in range(max(shape.sizes)):
        for block, size in zip(data, shape.sizes, strict=True):
            if n < size:
                block.append(next(given))
    check: list[bytearray] = [bytearray() for _ in shape.sizes]
    for _ in range(shape.check):
        for block in check:
            block.append(next(given))
    return Seen(shape, tuple(map(bytes, data)), tuple(map(bytes, check)))


# --- which of the guesses it is ----------------------------------------------------


def _apart(one: bytes, other: bytes) -> int:
    return (int.from_bytes(one) ^ int.from_bytes(other)).bit_count()


def restore(seen: Seen, guesses: Sequence[tuple[str, Sequence[int]]]) -> str | None:
    """The text of the code when all but the given places of a guess is known; else None.

    Letters there are taken from the code, not from the guess: only their count matters.
    By chance it fits once in many millions.
    """
    told = []
    for text, unknown in guesses:
        zeros, ones = bytearray(text.encode()), bytearray(text.encode())
        for place in unknown:
            zeros[place], ones[place] = 0, 0xFF
        known, other = encode(bytes(zeros), seen.shape), encode(bytes(ones), seen.shape)
        if known is None or other is None:
            continue
        free = [
            bytes(a ^ b for a, b in zip(*pair, strict=True))
            for pair in zip(known, other, strict=True)
        ]
        filled = [
            bytes(k | s & f for k, s, f in zip(*three, strict=True))
            for three in zip(known, seen.data, free, strict=True)
        ]
        told.append((sum(map(_apart, filled, seen.data)), text, unknown, known, free, filled))
    told.sort(key=lambda t: t[0])
    for _, text, unknown, known, free, filled in told[:MAX_RESTORED]:
        blocks = []
        for data, check in zip(filled, seen.check, strict=True):
            right = corrected(data + check, len(check))
            if right is None:
                break
            blocks.append(right[: len(data)])
        else:
            if any(
                (r ^ k) & ~f
                for three in zip(blocks, known, free, strict=True)
                for r, k, f in zip(*three, strict=True)
            ):
                continue  # what is known for certain would have to change
            found = _text(blocks, seen.shape, len(text))
            if all(chr(found[place]) in LETTERS for place in unknown):
                return found.decode()
    return None


def _text(blocks: Sequence[bytes], shape: Shape, length: int) -> bytes:
    """Back from ``encode``."""
    data = b"".join(blocks)
    start = 4 + (16 if shape.version > 9 else 8)
    bits = int.from_bytes(data) >> 8 * len(data) - start - 8 * length
    return (bits & (1 << 8 * length) - 1).to_bytes(length)


def confirm(seen: Seen, guesses: Sequence[tuple[str, Sequence[int]]]) -> str | None:
    """The text of the code, or None if that is not certain.

    Each guess is a text and the places in it where a letter may have been misread.
    """
    told = []
    for text, doubtful in guesses:
        blocks = encode(text.encode(), seen.shape)
        if blocks is not None:
            told.append((sum(map(_apart, blocks, seen.data)), text, doubtful))
    told.sort(key=lambda t: t[0])
    results: list[tuple[int, str]] = []
    for _, text, doubtful in told[:MAX_GUESSES]:
        results = sorted({*results, *_closest(seen, text, doubtful)})[:2]
    if not results:
        return None
    bits = 8 * seen.shape.check
    best, found = results[0]
    # A wrong letter spoils half of the bits of its block, whatever it is.
    blocks = encode(found.encode(), seen.shape)
    assert blocks is not None
    checks = [check_bytes(b, seen.shape.check) for b in blocks]
    if any(_apart(c, s) > 0.25 * bits for c, s in zip(checks, seen.check, strict=True)):
        return None
    if len(results) > 1 and results[1][0] - best < 0.1 * bits:
        return None
    return found


def _closest(seen: Seen, text: str, doubtful: Sequence[int]) -> list[tuple[int, str]]:
    """The two texts nearest to what was seen, with up to three letters changed.

    The check bytes of a change are the same in any text, so they are only added up.
    """
    base = encode(text.encode(), seen.shape)
    assert base is not None
    wrong = _check(base, seen.shape.check) ^ int.from_bytes(b"".join(seen.check))
    nothing = encode(bytes(len(text)), seen.shape)
    assert nothing is not None
    empty = _check(nothing, seen.shape.check)

    def change(place: int, by: int) -> int:
        one = bytearray(len(text))
        one[place] = by
        blocks = encode(bytes(one), seen.shape)
        assert blocks is not None
        return _check(blocks, seen.shape.check) ^ empty

    changes = []  # (place, letter, what it does to the check bytes)
    likely = []
    for place in doubtful:
        bits = [change(place, 1 << k) for k in range(8)]
        for letter in DIGITS if text[place].isdigit() and _numeric(text, doubtful) else LETTERS:
            by = ord(letter) ^ ord(text[place])
            if not by:
                continue
            does = 0
            for k in range(8):
                if by >> k & 1:
                    does ^= bits[k]
            changes.append((place, letter, does))
            if any(letter in alike and text[place] in alike for alike in CONFUSED):
                likely.append((place, letter, does))

    found: list[tuple[int, tuple[tuple[int, str, int], ...]]] = [(wrong.bit_count(), ())]
    found += [((wrong ^ c[2]).bit_count(), (c,)) for c in changes]
    for n, one in enumerate(changes):
        so_far = wrong ^ one[2]
        pairs = (
            ((so_far ^ c[2]).bit_count(), k)
            for k, c in enumerate(changes[n + 1 :], n + 1)
            if c[0] != one[0]
        )
        found += [(left, (one, changes[k])) for left, k in heapq.nsmallest(2, pairs)]
    for three in combinations(likely, 3):
        if len({c[0] for c in three}) == 3:
            left = (wrong ^ three[0][2] ^ three[1][2] ^ three[2][2]).bit_count()
            found.append((left, three))
    results = []
    for left, made in heapq.nsmallest(2, found, key=lambda f: f[0]):
        letters = list(text)
        for place, letter, _ in made:
            letters[place] = letter
        results.append((left, "".join(letters)))
    return results


def _numeric(text: str, places: Sequence[int]) -> bool:
    return sum(text[n].isdigit() for n in places) * 10 >= len(places) * 8


def _check(blocks: Sequence[bytes], count: int) -> int:
    return int.from_bytes(b"".join(check_bytes(b, count) for b in blocks))
