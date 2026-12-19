-- Pairs of transactions that are one movement between the owner's own accounts
-- (card -> jar, jar -> card): not spending and not income.
CREATE TABLE txn_link (
    out_txn_id INTEGER PRIMARY KEY REFERENCES txn (id) ON DELETE CASCADE,
    in_txn_id  INTEGER NOT NULL UNIQUE REFERENCES txn (id) ON DELETE CASCADE,
    kind       TEXT    NOT NULL DEFAULT 'own_transfer' CHECK (kind IN ('own_transfer')),
    created_at INTEGER NOT NULL DEFAULT (unixepoch()),
    CHECK (out_txn_id <> in_txn_id)
) STRICT;

-- A transaction takes part in at most one link, on either side.
CREATE TRIGGER txn_link_single_side
BEFORE INSERT ON txn_link
WHEN EXISTS (SELECT 1 FROM txn_link WHERE in_txn_id = NEW.out_txn_id OR out_txn_id = NEW.in_txn_id)
BEGIN
    SELECT RAISE(ABORT, 'transaction is already linked');
END;

CREATE INDEX txn_amount_time ON txn (amount, time);
