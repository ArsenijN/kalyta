-- The cash wallet: an account of kind 'cash' whose opening balance the owner
-- counted by hand. SQLite cannot change a CHECK, so the table is rebuilt.
DROP VIEW fund_balance;

CREATE TABLE opening_balance_new (
    account_id INTEGER PRIMARY KEY REFERENCES account (id) ON DELETE CASCADE,
    at         INTEGER NOT NULL,
    amount     INTEGER NOT NULL,
    source     TEXT    NOT NULL CHECK (source IN ('statement', 'client_info', 'counted')),
    updated_at INTEGER NOT NULL DEFAULT (unixepoch())
) STRICT;
INSERT INTO opening_balance_new (account_id, at, amount, source, updated_at)
SELECT account_id, at, amount, source, updated_at FROM opening_balance;
DROP TABLE opening_balance;
ALTER TABLE opening_balance_new RENAME TO opening_balance;

-- One wallet for now.
CREATE UNIQUE INDEX account_single_cash ON account (kind) WHERE kind = 'cash';

-- Unchanged, see 0010.
CREATE VIEW fund_balance AS
SELECT
    f.id AS fund_id,
    coalesce((SELECT sum(amount) FROM allocation WHERE fund_id = f.id), 0)
  + coalesce((SELECT sum(amount) FROM fund_transfer WHERE to_fund_id = f.id), 0)
  - coalesce((SELECT sum(amount) FROM fund_transfer WHERE from_fund_id = f.id), 0)
  + coalesce((SELECT sum(o.amount) FROM opening_balance AS o
              JOIN account AS a ON a.id = o.account_id
              WHERE a.fund_id = f.id), 0)
  + coalesce((SELECT sum(t.amount) FROM txn AS t
              JOIN account AS a ON a.id = t.account_id
              WHERE a.fund_id = f.id
                AND t.cancelled_at IS NULL
                AND t.time < (
                    SELECT CASE WHEN d.days = 0 THEN 0 ELSE unixepoch() - d.days * 86400 END
                    FROM (SELECT coalesce((SELECT CAST(value AS INTEGER) FROM setting
                                           WHERE key = 'todo.days'), 31) AS days) AS d)
                AND NOT EXISTS (SELECT 1 FROM allocation AS al WHERE al.txn_id = t.id)), 0)
    AS balance
FROM fund AS f;
