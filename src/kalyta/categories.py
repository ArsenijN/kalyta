"""Categories: what money went on, where it came from, and how they are suggested.

A category is suggested for a transaction from, in order:

1. a rule learned from the owner's earlier decisions (same shop, same transfer
   counterparty, or income on the same jar), stored in ``category_rule``;
2. for spending, the merchant category code (MCC) of the operation, mapped to
   one of the starting categories by name.

Learned rules live only in the database: they describe one person's life.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass

from kalyta.db import transaction
from kalyta.ledger import CategoryKind, LedgerError, create_category
from kalyta.settlements import counterparty_key

# ISO 18245 merchant category codes -> starting category names (spending only).
MCC_CATEGORIES: dict[str, tuple[int, ...]] = {
    "Продукти": (5411, 5412, 5422, 5441, 5451, 5462, 5499),
    "Кафе": (5811, 5812, 5813, 5814),
    "Транспорт": (4111, 4112, 4121, 4131, 4784, 4789, 7523),
    "Пальне": (5541, 5542, 5983),
    "Доставка": (4214, 4215),
    "Зв'язок": (4812, 4814, 4899),
    "Підписки": (5815, 5816, 5817, 5818),
    "Здоров'я": (5122, 5912, 8011, 8021, 8031, 8042, 8043, 8049, 8050, 8062, 8071, 8099),
    "Одяг": (5611, 5621, 5631, 5641, 5651, 5655, 5661, 5691, 5699),
    "Дім": (5200, 5211, 5231, 5251, 5261, 5712, 5714, 5719, 5722, 5950),
    "Техніка": (5045, 5732, 5734),
    "Розваги": (7832, 7841, 7922, 7929, 7991, 7994, 7996, 7997, 7999),
    "Освіта": (5942, 8211, 8220, 8241, 8244, 8249, 8299),
    "Благодійність": (8398, 8661),
}
_BY_MCC = {mcc: name for name, codes in MCC_CATEGORIES.items() for mcc in codes}


class CategoryNotFoundError(LookupError):
    def __init__(self, name: str) -> None:
        super().__init__(name)
        self.name = name


class AmbiguousCategoryError(LookupError):
    def __init__(self, name: str, options: list[str]) -> None:
        super().__init__(name)
        self.name = name
        self.options = options


class CategoryExistsError(LedgerError):
    """Another category has this name; the two can be merged."""

    def __init__(self, name: str) -> None:
        super().__init__(name)
        self.name = name


@dataclass(frozen=True, slots=True)
class Category:
    id: int
    name: str
    kind: CategoryKind
    counted: bool  # income that counts towards the deduction
    deduction: bool  # paying the deduction


def _from_row(r: sqlite3.Row) -> Category:
    return Category(
        int(r["id"]), r["name"], CategoryKind(r["kind"]), bool(r["counted"]), bool(r["deduction"])
    )


def categories(conn: sqlite3.Connection) -> list[Category]:
    rows = conn.execute(
        "SELECT id, name, kind, counted, deduction FROM category ORDER BY kind, name"
    ).fetchall()
    return [_from_row(r) for r in rows]


def get_category(conn: sqlite3.Connection, category_id: int) -> Category | None:
    r = conn.execute(
        "SELECT id, name, kind, counted, deduction FROM category WHERE id = ?", (category_id,)
    ).fetchone()
    return None if r is None else _from_row(r)


def set_counted(conn: sqlite3.Connection, category_id: int, counted: bool) -> None:
    """Whether an income category counts towards the deduction, past incomes included."""
    changed = conn.execute(
        "UPDATE category SET counted = ? WHERE id = ? AND kind = 'income'",
        (int(counted), category_id),
    ).rowcount
    if not changed:
        raise LedgerError(f"category {category_id} is not an income category")


def _clean(typed: str) -> str:
    """Hashtag spelling -> name: "_" stands for a space."""
    return " ".join(typed.replace("_", " ").split())


def find_category(
    conn: sqlite3.Connection, typed: str, *, kind: CategoryKind | None = None
) -> Category:
    """By exact, then prefix, then partial name.

    With ``kind``, a category of that kind wins over one of the other kind
    with an equally good match.
    """
    needle = _clean(typed).casefold()
    if not needle:
        raise CategoryNotFoundError(typed)
    every = categories(conn)
    tests = (
        lambda n: n == needle,
        lambda n: n.startswith(needle),
        lambda n: needle in n,
    )
    for test in tests:
        hits = [c for c in every if test(c.name.casefold())]
        if kind is not None and len(hits) > 1:
            hits = [c for c in hits if c.kind is kind] or hits
        if len(hits) > 1:
            raise AmbiguousCategoryError(typed, [c.name for c in hits])
        if hits:
            return hits[0]
    raise CategoryNotFoundError(typed)


def named_exactly(conn: sqlite3.Connection, text: str, kind: CategoryKind) -> Category | None:
    needle = _clean(text).casefold()
    return next(
        (c for c in categories(conn) if c.kind is kind and c.name.casefold() == needle), None
    )


def add_category(conn: sqlite3.Connection, typed: str, kind: CategoryKind) -> int:
    """Create a category from a typed name ("кава_вдома" -> "Кава вдома"); reuse an equal one."""
    name = _clean(typed)
    name = name[:1].upper() + name[1:]
    existing = next((c for c in categories(conn) if c.name.casefold() == name.casefold()), None)
    return existing.id if existing is not None else create_category(conn, name, kind)


def usage(conn: sqlite3.Connection) -> dict[int, int]:
    """Category id -> how many parts of operations are under it."""
    return {
        int(r[0]): int(r[1])
        for r in conn.execute(
            "SELECT category_id, count(*) FROM allocation"
            " WHERE category_id IS NOT NULL GROUP BY category_id"
        )
    }


def _existing(conn: sqlite3.Connection, category_id: int) -> Category:
    found = get_category(conn, category_id)
    if found is None:
        raise CategoryNotFoundError(str(category_id))
    return found


def rename_category(conn: sqlite3.Connection, category_id: int, typed: str) -> None:
    """The deduction is called as its category, so it is renamed along."""
    category = _existing(conn, category_id)
    name = _clean(typed)
    if not name:
        raise LedgerError("category name must not be empty")
    for other in categories(conn):
        if other.id != category_id and other.name.casefold() == name.casefold():
            raise CategoryExistsError(other.name)
    with transaction(conn):
        conn.execute("UPDATE category SET name = ? WHERE id = ?", (name, category_id))
        if category.deduction:
            conn.execute("UPDATE setting SET value = ? WHERE key = 'deduction.name'", (name,))


def merge_category(conn: sqlite3.Connection, category_id: int, into_id: int) -> None:
    """Move everything under one category to another of the same kind and drop the first."""
    category, into = _existing(conn, category_id), _existing(conn, into_id)
    if category_id == into_id or category.kind is not into.kind:
        raise LedgerError("only two different categories of one kind can be merged")
    if category.deduction:
        raise LedgerError("the category of the deduction cannot go")
    with transaction(conn):
        for table in ("allocation", "category_rule"):
            conn.execute(
                f"UPDATE {table} SET category_id = ? WHERE category_id = ?", (into_id, category_id)
            )
        conn.execute("DELETE FROM category WHERE id = ?", (category_id,))


def delete_category(conn: sqlite3.Connection, category_id: int) -> None:
    """What was under it has no category then; the amounts stay as they are."""
    if _existing(conn, category_id).deduction:
        raise LedgerError("the category of the deduction cannot go")
    with transaction(conn):
        conn.execute(
            "UPDATE allocation SET category_id = NULL WHERE category_id = ?", (category_id,)
        )
        conn.execute("DELETE FROM category WHERE id = ?", (category_id,))


# --- rules -------------------------------------------------------------------


def _txn_row(conn: sqlite3.Connection, txn_id: int) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT t.id, t.account_id, t.amount, t.mcc, t.description, t.counter_iban,"
        " t.counter_name, a.is_jar,"
        " EXISTS (SELECT 1 FROM txn_link l"
        "         WHERE l.out_txn_id = t.id OR l.in_txn_id = t.id) AS linked"
        " FROM txn t JOIN account a ON a.id = t.account_id WHERE t.id = ?",
        (txn_id,),
    ).fetchone()


def rule_keys(row: sqlite3.Row) -> list[str]:
    """Keys a decision about this transaction is remembered under, most specific first.

    Own transfers between accounts have none: they are neither income nor spending.
    """
    if row["linked"]:
        return []
    keys: list[str] = []
    counterparty = counterparty_key(row)
    if counterparty is not None:
        keys.append("cp:" + counterparty.split(":", 1)[1])
    else:
        shop = " ".join((row["description"] or "").split()).casefold()
        if shop:
            keys.append("desc:" + shop)
    if row["is_jar"] and row["amount"] > 0:
        # Donations to a jar come from ever new people: the jar says what they are.
        keys.append(f"acct:{row['account_id']}:in")
    return keys


def suggest_category(conn: sqlite3.Connection, txn_id: int) -> int | None:
    row = _txn_row(conn, txn_id)
    if row is None or row["amount"] == 0:
        return None
    kind = CategoryKind.INCOME if row["amount"] > 0 else CategoryKind.EXPENSE
    for key in rule_keys(row):
        rule = conn.execute(
            "SELECT c.id FROM category_rule r JOIN category c ON c.id = r.category_id"
            " WHERE r.key = ? AND c.kind = ?",
            (key, kind.value),
        ).fetchone()
        if rule is not None:
            return int(rule[0])
    if row["linked"] or kind is CategoryKind.INCOME:
        return None
    name = _BY_MCC.get(row["mcc"])
    if name is None:
        return None
    found = conn.execute(
        "SELECT id FROM category WHERE name = ? AND kind = 'expense'", (name,)
    ).fetchone()
    return None if found is None else int(found[0])


def learn_category(conn: sqlite3.Connection, txn_id: int) -> None:
    """Remember the category of a transaction allocated under a single category."""
    row = _txn_row(conn, txn_id)
    if row is None:
        return
    used = {
        r[0] for r in conn.execute("SELECT category_id FROM allocation WHERE txn_id = ?", (txn_id,))
    }
    if len(used) != 1 or None in used:
        return
    (category_id,) = used
    with transaction(conn):
        for key in rule_keys(row):
            conn.execute(
                "INSERT INTO category_rule (key, category_id) VALUES (?, ?)"
                " ON CONFLICT (key) DO UPDATE SET category_id = excluded.category_id,"
                " updated_at = unixepoch()",
                (key, category_id),
            )


def recategorize(
    conn: sqlite3.Connection, txn_id: int, category_id: int, *, part: int | None = None
) -> None:
    """Put every part of an allocated transaction, or only ``part``, under one category."""
    with transaction(conn):
        changed = conn.execute(
            "UPDATE allocation SET category_id = ? WHERE txn_id = ? AND id = coalesce(?, id)",
            (category_id, txn_id, part),
        ).rowcount
        if not changed:
            raise LedgerError(f"transaction {txn_id} is not allocated yet")
        learn_category(conn, txn_id)
