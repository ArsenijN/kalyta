-- When the owner was told about a transaction in Telegram. Existing history is
-- marked as announced so that enabling the bot does not replay it.
ALTER TABLE txn ADD COLUMN notified_at INTEGER;
UPDATE txn SET notified_at = unixepoch();
CREATE INDEX txn_pending_notification ON txn (created_at) WHERE notified_at IS NULL;

-- Bot messages that stand for a transaction, so a reply to one can allocate it.
CREATE TABLE bot_message (
    chat_id    INTEGER NOT NULL,
    message_id INTEGER NOT NULL,
    txn_id     INTEGER NOT NULL REFERENCES txn (id) ON DELETE CASCADE,
    created_at INTEGER NOT NULL DEFAULT (unixepoch()),
    PRIMARY KEY (chat_id, message_id)
) STRICT;
