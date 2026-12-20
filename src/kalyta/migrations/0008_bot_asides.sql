-- What a bot message is, so the chat can be tidied up after a decision:
--   txn:    a transaction message (stays, shows the result);
--   prompt: a "write the split" prompt, origin_id = the transaction message;
--   aside:  anything transient around a decision (the owner's reply, an error,
--           an "add this person?" offer), removed once the decision is made.
-- Kept in the database so a restart between the prompt and the answer does
-- not leave the prompt behind.
ALTER TABLE bot_message ADD COLUMN role TEXT NOT NULL DEFAULT 'txn'
    CHECK (role IN ('txn', 'prompt', 'aside'));
ALTER TABLE bot_message ADD COLUMN origin_id INTEGER;

CREATE INDEX bot_message_asides ON bot_message (chat_id, txn_id) WHERE role <> 'txn';
