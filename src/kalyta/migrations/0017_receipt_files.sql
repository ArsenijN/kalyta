-- The files receipts were read from, kept if the owner wants that. Only the record is
-- here: the files lie in receipts/ next to the database, so its snapshots stay small.
CREATE TABLE receipt_file (
    id         INTEGER PRIMARY KEY,
    sha256     TEXT    NOT NULL UNIQUE CHECK (length(sha256) = 64),
    kind       TEXT    NOT NULL,    -- the extension: jpg, pdf, xml...
    size       INTEGER NOT NULL,
    created_at INTEGER NOT NULL DEFAULT (unixepoch()),
    deleted_at INTEGER,             -- since when it is in the trash
    was        TEXT                 -- JSON: what it belonged to, to put it back
) STRICT;

-- Several receipts may lie on one scan, and one receipt may have been photographed twice.
CREATE TABLE receipt_file_of (
    receipt_id INTEGER NOT NULL REFERENCES receipt (id) ON DELETE CASCADE,
    file_id    INTEGER NOT NULL REFERENCES receipt_file (id) ON DELETE CASCADE,
    PRIMARY KEY (receipt_id, file_id)
) STRICT, WITHOUT ROWID;
CREATE INDEX receipt_file_of_file ON receipt_file_of (file_id);

-- The owner's message with the file, to be removed from the chat once the file is kept.
ALTER TABLE receipt ADD COLUMN sent_id INTEGER;
