-- What the local model suggested, asked in the background. "digest" covers what
-- the question was made of: another one means the answer is out of date.
CREATE TABLE suggestion (
    txn_id     INTEGER PRIMARY KEY REFERENCES txn (id) ON DELETE CASCADE,
    digest     TEXT    NOT NULL,
    fund_id    INTEGER REFERENCES fund (id) ON DELETE CASCADE,
    category   TEXT,
    created_at INTEGER NOT NULL DEFAULT (unixepoch())
) STRICT;
