-- Per-account progress of the daily reconciliation with the bank statement.
CREATE TABLE sync_state (
    account_id     INTEGER PRIMARY KEY REFERENCES account (id) ON DELETE CASCADE,
    reconciled_to  INTEGER NOT NULL,  -- statement covered up to this time
    reconciled_at  INTEGER NOT NULL DEFAULT (unixepoch())
) STRICT;
