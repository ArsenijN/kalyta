"""Recognise transfers between the owner's own accounts (card <-> jar).

On the card side such a transfer is an ordinary MCC 4829 operation whose
description keeps the jar's *original* name, so it cannot be recognised by
itself. The jar's statement holds the mirror operation: the same amount with
the opposite sign, booked within seconds (rarely in the same second).

A pair is accepted only when each operation is the other's unique nearest
candidate; anything ambiguous is left alone for the owner to resolve.
"""

from __future__ import annotations

import logging
import sqlite3
from collections import defaultdict

from kalyta.db import transaction
from kalyta.ledger import AllocationPart, FundKind, LedgerError, set_allocations

log = logging.getLogger(__name__)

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


# Moving money out of a jar of these kinds keeps it in the same fund: e.g. money
# taken from the subscriptions jar to the card is still subscription money.
# Withdrawals from savings or someone else's money need the owner's decision.
_WITHDRAWAL_KEEPS_FUND = {FundKind.PERSONAL, FundKind.TARGET, FundKind.ALLOWANCE}

_UNALLOCATED_LINKS = """
SELECT l.out_txn_id, l.in_txn_id, o.amount AS amount,
       oa.is_jar AS out_is_jar, oa.fund_id AS out_fund, fo.kind AS out_kind,
       ia.is_jar AS in_is_jar, ia.fund_id AS in_fund, fi.kind AS in_kind
FROM txn_link AS l
JOIN txn AS o ON o.id = l.out_txn_id
JOIN account AS oa ON oa.id = o.account_id
JOIN txn AS i ON i.id = l.in_txn_id
JOIN account AS ia ON ia.id = i.account_id
LEFT JOIN fund AS fo ON fo.id = oa.fund_id AND fo.status = 'open'
LEFT JOIN fund AS fi ON fi.id = ia.fund_id AND fi.status = 'open'
WHERE NOT EXISTS (SELECT 1 FROM allocation WHERE txn_id IN (l.out_txn_id, l.in_txn_id))
"""


def allocate_own_transfers(conn: sqlite3.Connection) -> int:
    """Allocate linked card <-> jar pairs whose funds follow from the setup.

    * into a jar: from the card's home fund to the jar's fund;
    * out of a jar of a personal/target/allowance fund: stays in that fund;
    * anything else (savings, someone else's money, no fund set) is left
      for the owner to decide.
    Pairs that already have allocations are never touched.
    """
    done = 0
    with transaction(conn):
        for r in conn.execute(_UNALLOCATED_LINKS).fetchall():
            amount = int(r["amount"])  # negative: the outgoing side
            if r["in_is_jar"] and not r["out_is_jar"]:
                if r["out_fund"] is None or r["in_fund"] is None:
                    continue
                if r["in_kind"] == FundKind.EXTERNAL:
                    continue
                out_fund, in_fund = r["out_fund"], r["in_fund"]
            elif r["out_is_jar"] and not r["in_is_jar"]:
                if r["out_fund"] is None or r["out_kind"] not in _WITHDRAWAL_KEEPS_FUND:
                    continue
                out_fund = in_fund = r["out_fund"]
            else:
                continue
            try:
                set_allocations(conn, r["out_txn_id"], [AllocationPart(amount, out_fund)])
                set_allocations(conn, r["in_txn_id"], [AllocationPart(-amount, in_fund)])
            except LedgerError as exc:
                log.warning("own transfer %d not allocated: %s", r["out_txn_id"], exc)
                continue
            done += 1
    return done


def process_own_transfers(conn: sqlite3.Connection) -> tuple[int, int]:
    """Link new pairs, then allocate what can be allocated. Returns (linked, allocated)."""
    with transaction(conn):
        return link_own_transfers(conn), allocate_own_transfers(conn)
