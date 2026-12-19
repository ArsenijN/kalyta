-- account.fund_id is the account's "home" fund: it receives the account's
-- opening balance and, for jars, money moved into the jar. Several accounts may
-- share one (e.g. two donation jars feeding the personal fund).
DROP INDEX account_fund;
CREATE INDEX account_fund ON account (fund_id);

-- Funds offered only as a last resort, with explicit confirmation.
ALTER TABLE fund ADD COLUMN is_emergency INTEGER NOT NULL DEFAULT 0
    CHECK (is_emergency IN (0, 1));

-- Money that was on an account before its first imported operation.
--   statement:   derived from the balance field of the imported operations;
--   client_info: snapshot of an account that has no imported operations yet.
CREATE TABLE opening_balance (
    account_id INTEGER PRIMARY KEY REFERENCES account (id) ON DELETE CASCADE,
    at         INTEGER NOT NULL,
    amount     INTEGER NOT NULL,
    source     TEXT    NOT NULL CHECK (source IN ('statement', 'client_info')),
    updated_at INTEGER NOT NULL DEFAULT (unixepoch())
) STRICT;

DROP VIEW fund_balance;
CREATE VIEW fund_balance AS
SELECT
    f.id AS fund_id,
    coalesce((SELECT sum(amount) FROM allocation WHERE fund_id = f.id), 0)
  + coalesce((SELECT sum(amount) FROM fund_transfer WHERE to_fund_id = f.id), 0)
  - coalesce((SELECT sum(amount) FROM fund_transfer WHERE from_fund_id = f.id), 0)
  + coalesce((SELECT sum(o.amount) FROM opening_balance AS o
              JOIN account AS a ON a.id = o.account_id
              WHERE a.fund_id = f.id), 0) AS balance
FROM fund AS f;
