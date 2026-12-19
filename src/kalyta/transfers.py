"""Recognise transfers between the owner's own accounts (card <-> jar).

On the card side such a transfer is an ordinary MCC 4829 operation whose
description keeps the jar's *original* name, so it cannot be recognised by
itself. The jar's statement holds the mirror operation: the same amount with
the opposite sign, booked within seconds (rarely in the same second).

A pair is accepted only when each operation is the other's unique nearest
candidate; anything ambiguous is left alone for the owner to resolve.
"""

from __future__ import annotations

import sqlite3
from collections import defaultdict

from kalyta.db import transaction

# Observed offsets are well under a minute; leave headroom.
MATCH_WINDOW = 120

_CANDIDATES = """
SELECT j.id AS jar_txn, c.id AS card_txn, abs(c.time - j.time) AS dt
FROM txn AS j
JOIN account AS ja ON ja.id = j.account_id AND ja.is_jar = 1
JOIN txn AS c ON c.amount = -j.amount AND c.time BETWEEN j.time - :w AND j.time + :w
JOIN account AS ca
  ON ca.id = c.account_id AND ca.is_jar = 0 AND ca.currency_code = ja.currency_code
WHERE j.amount <> 0
  AND NOT EXISTS (SELECT 1 FROM txn_link WHERE out_txn_id = j.id OR in_txn_id = j.id)
  AND NOT EXISTS (SELECT 1 FROM txn_link WHERE out_txn_id = c.id OR in_txn_id = c.id)
"""


def _unique_best(pairs: list[tuple[int, int, int]], side: int) -> dict[int, int]:
    """For each txn on ``side`` (0 = jar, 1 = card): its partner if the nearest one is unique."""
    best: dict[int, int] = {}
    partners: defaultdict[int, list[int]] = defaultdict(list)
    for pair in pairs:
        key, other, dt = pair[side], pair[1 - side], pair[2]
        if key not in best or dt < best[key]:
            best[key] = dt
            partners[key] = [other]
        elif dt == best[key]:
            partners[key].append(other)
    return {key: found[0] for key, found in partners.items() if len(found) == 1}


def link_own_transfers(conn: sqlite3.Connection) -> int:
    """Link every unambiguous card <-> jar pair not linked yet. Returns how many were added."""
    added = 0
    with transaction(conn):
        while True:
            pairs = [
                (r["jar_txn"], r["card_txn"], r["dt"])
                for r in conn.execute(_CANDIDATES, {"w": MATCH_WINDOW})
            ]
            jar_best = _unique_best(pairs, 0)
            card_best = _unique_best(pairs, 1)
            mutual = [(j, c) for j, c in jar_best.items() if card_best.get(c) == j]
            if not mutual:
                return added
            for jar_txn, card_txn in mutual:
                (jar_amount,) = conn.execute(
                    "SELECT amount FROM txn WHERE id = ?", (jar_txn,)
                ).fetchone()
                out_txn, in_txn = (card_txn, jar_txn) if jar_amount > 0 else (jar_txn, card_txn)
                conn.execute(
                    "INSERT INTO txn_link (out_txn_id, in_txn_id) VALUES (?, ?)", (out_txn, in_txn)
                )
            added += len(mutual)
            # Linking may have resolved ties for the remaining operations; look again.
