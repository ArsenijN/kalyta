-- Categories: what money was spent on or where it came from.
--   kind:      expense or income;
--   counted:   income that counts towards the optional deduction (e.g. a tithe);
--   deduction: paying the deduction itself.
ALTER TABLE category ADD COLUMN kind TEXT NOT NULL DEFAULT 'expense'
    CHECK (kind IN ('expense', 'income'));
ALTER TABLE category ADD COLUMN counted INTEGER NOT NULL DEFAULT 0 CHECK (counted IN (0, 1));
ALTER TABLE category ADD COLUMN deduction INTEGER NOT NULL DEFAULT 0
    CHECK (deduction IN (0, 1));

-- A general starting set; the owner adds, renames and removes their own.
INSERT OR IGNORE INTO category (name, kind, counted) VALUES
    ('Продукти', 'expense', 0),
    ('Кафе', 'expense', 0),
    ('Транспорт', 'expense', 0),
    ('Пальне', 'expense', 0),
    ('Доставка', 'expense', 0),
    ('Зв''язок', 'expense', 0),
    ('Підписки', 'expense', 0),
    ('Здоров''я', 'expense', 0),
    ('Одяг', 'expense', 0),
    ('Дім', 'expense', 0),
    ('Техніка', 'expense', 0),
    ('Розваги', 'expense', 0),
    ('Освіта', 'expense', 0),
    ('Подарунки', 'expense', 0),
    ('Благодійність', 'expense', 0),
    ('Комісії', 'expense', 0),
    ('Інше', 'expense', 0),
    ('Робота', 'income', 1),
    ('Донати', 'income', 1),
    ('Подаровані гроші', 'income', 1),
    ('Кешбек', 'income', 0),
    ('Обмін готівки', 'income', 0),
    ('Повернення', 'income', 0);

-- Categories learned from the owner's decisions.
-- key: 'desc:<shop>', 'cp:<transfer counterparty>' or 'acct:<account id>:in'.
CREATE TABLE category_rule (
    key         TEXT    PRIMARY KEY,
    category_id INTEGER NOT NULL REFERENCES category (id) ON DELETE CASCADE,
    updated_at  INTEGER NOT NULL DEFAULT (unixepoch())
) STRICT;

CREATE INDEX category_rule_category ON category_rule (category_id);

-- Instance settings changed at run time (optional features).
CREATE TABLE setting (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
) STRICT;

-- A hold the bank dropped without booking it (a cancelled order, a declined
-- attempt): it vanished from the statement and is kept only for the record.
ALTER TABLE txn ADD COLUMN cancelled_at INTEGER;

DROP VIEW txn_allocation_status;
CREATE VIEW txn_allocation_status AS
SELECT
    t.id                         AS txn_id,
    t.amount                     AS amount,
    coalesce(sum(a.amount), 0)   AS allocated,
    CASE
        WHEN t.cancelled_at IS NOT NULL THEN 'cancelled'
        WHEN count(a.id) = 0 THEN 'unallocated'
        WHEN sum(a.amount) = t.amount THEN 'balanced'
        ELSE 'unbalanced'
    END                          AS status
FROM txn AS t
LEFT JOIN allocation AS a ON a.txn_id = t.id
GROUP BY t.id;
