-- Unallocated operations older than the to-do window (setting todo.days, 31 by
-- default, 0 = no limit) are not asked about any more, so until somebody
-- allocates one it counts towards its account's home fund. Without this,
-- importing old history would put the whole of it out of the balances: the
-- opening balance moves back in time, the spending since then would be missing.
DROP VIEW fund_balance;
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
