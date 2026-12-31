"""Several receipts on one scan: which lines belong to which.

White paper on a white lid has no edges to speak of, but there are clear strips
between the receipts, while in a receipt some line always reaches across.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from statistics import median

from kalyta.paddle import Box

ACROSS = 1.5  # clear strips this wide, in heights of a line, are between receipts
DOWN = 3.5
FEW = 5  # fewer lines than that are not a receipt
MANY = 12  # and so many are one even if its total cannot be made out from afar


@dataclass(frozen=True, slots=True)
class Part:
    boxes: tuple[Box, ...]

    @property
    def area(self) -> tuple[float, float, float, float]:
        return (
            min(b.left for b in self.boxes),
            min(b.top for b in self.boxes),
            max(b.right for b in self.boxes),
            max(b.bottom for b in self.boxes),
        )

    @property
    def sideways(self) -> bool:
        return sideways(self.boxes)


def sideways(boxes: Sequence[Box]) -> bool:
    """Most of the lines go up or down."""
    words = [b for b in boxes if len(b.text) > 2]
    return sum(b.tall for b in words) * 2 > len(words)


def parts(boxes: Sequence[Box], is_receipt: Callable[[Sequence[Box]], bool]) -> list[Part]:
    """The receipts, from the top; what does not look like one goes to the nearest."""
    if not boxes:
        return []
    line = median(min(b.height, b.right - b.left) if b.tall else b.height for b in boxes)
    pieces = [Part(tuple(p)) for p in _cut(list(boxes), line)]
    found, rest = [], []
    for piece in pieces:
        size = len(piece.boxes)
        whole = size >= MANY or (size >= FEW and (piece.sideways or is_receipt(piece.boxes)))
        (found if whole else rest).append(piece)
    if len(found) < 2:
        return found
    added: list[list[Box]] = [list(p.boxes) for p in found]
    for piece in rest:
        close = [
            i for i, one in enumerate(found) if not one.sideways and _apart(one, piece) < 12 * line
        ]
        if close:
            # What is under a QR code is further from its receipt than from the next one.
            near = min(
                close, key=lambda i: (not _in_column(found[i], piece), _apart(found[i], piece))
            )
            added[near] += piece.boxes
    joined = [Part(tuple(b)) for b in added]
    return sorted(joined, key=lambda p: (p.area[1], p.area[0]))


def _cut(boxes: list[Box], line: float) -> list[list[Box]]:
    for start, end, gap in (
        (lambda b: b.left, lambda b: b.right, ACROSS * line),
        (lambda b: b.top, lambda b: b.bottom, DOWN * line),
    ):
        ordered = sorted(boxes, key=start)
        reached = end(ordered[0])
        for i, box in enumerate(ordered[1:], 1):
            if start(box) - reached > gap:
                return _cut(ordered[:i], line) + _cut(ordered[i:], line)
            reached = max(reached, end(box))
    return [boxes]


def _in_column(whole: Part, piece: Part) -> bool:
    """The piece is right above or below, by most of its width."""
    (l1, _, r1, _), (l2, _, r2, _) = whole.area, piece.area
    return min(r1, r2) - max(l1, l2) > (r2 - l2) / 2


def _apart(a: Part, b: Part) -> float:
    (l1, t1, r1, b1), (l2, t2, r2, b2) = a.area, b.area
    return max(l2 - r1, l1 - r2, 0) + max(t2 - b1, t1 - b2, 0)
