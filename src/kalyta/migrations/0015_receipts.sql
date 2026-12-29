-- A receipt of a payment: read from a photo or found by its QR code, corrected and
-- saved by the owner. The photo is kept only until it is read: the backups stay small.
CREATE TABLE receipt (
    id         INTEGER PRIMARY KEY,
    txn_id     INTEGER UNIQUE REFERENCES txn (id) ON DELETE CASCADE,
    status     TEXT    NOT NULL CHECK (status IN ('queued', 'read', 'failed', 'saved')),
    photo      BLOB,
    qr         TEXT,                -- the tax service's link
    total      INTEGER,
    printed_at INTEGER,
    exact_time INTEGER NOT NULL DEFAULT 0 CHECK (exact_time IN (0, 1)),
    shop       TEXT,
    error      TEXT,
    message_id INTEGER,             -- the bot's message about it, when sent to the bot
    created_at INTEGER NOT NULL DEFAULT (unixepoch()),
    CHECK (status <> 'queued' OR photo IS NOT NULL),
    CHECK (status <> 'saved' OR txn_id IS NOT NULL)
) STRICT;

CREATE TABLE receipt_item (
    id         INTEGER PRIMARY KEY,
    receipt_id INTEGER NOT NULL REFERENCES receipt (id) ON DELETE CASCADE,
    name       TEXT    NOT NULL,
    amount     INTEGER NOT NULL,    -- below zero: a discount
    quantity   TEXT
) STRICT;
CREATE INDEX receipt_item_receipt ON receipt_item (receipt_id);
