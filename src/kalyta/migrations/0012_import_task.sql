-- Importing old history from the app or the bot: one row per account, worked
-- off by the service one month at a time, latest first. Kept in the database
-- so that a restart or a deploy continues where it stopped.
CREATE TABLE import_task (
    id           INTEGER PRIMARY KEY,
    batch        INTEGER NOT NULL,             -- the accounts asked for together
    account_id   INTEGER NOT NULL REFERENCES account (id),
    since        INTEGER NOT NULL,             -- the goal
    started_from INTEGER NOT NULL,
    done_to      INTEGER NOT NULL,             -- everything from here on is imported
    operations   INTEGER NOT NULL DEFAULT 0,   -- new ones
    status       TEXT    NOT NULL DEFAULT 'queued'
                 CHECK (status IN ('queued', 'done', 'failed', 'stopped')),
    error        TEXT,
    created_at   INTEGER NOT NULL DEFAULT (unixepoch())
) STRICT;

CREATE UNIQUE INDEX import_task_queued ON import_task (account_id) WHERE status = 'queued';
CREATE INDEX import_task_batch ON import_task (batch);
