-- One receipt may come several times: a photo, its QR code, the tax service's XML.

-- How many times reading it was begun; one that never ends must not hold the queue.
ALTER TABLE receipt ADD COLUMN attempts INTEGER NOT NULL DEFAULT 0;
-- Where the items are from: those of an XML are exact, a photo does not replace them.
ALTER TABLE receipt ADD COLUMN source TEXT NOT NULL DEFAULT 'photo'
    CHECK (source IN ('photo', 'xml'));
-- The owner has checked these items.
ALTER TABLE receipt ADD COLUMN checked INTEGER NOT NULL DEFAULT 0 CHECK (checked IN (0, 1));
UPDATE receipt SET checked = 1 WHERE status = 'saved';
UPDATE receipt SET source = 'xml' WHERE id IN (
    SELECT o.receipt_id FROM receipt_file_of o JOIN receipt_file f ON f.id = o.file_id
    WHERE f.kind = 'xml');

-- What became of a record that turned out to be of a receipt already here: the app may
-- still have its page open.
CREATE TABLE receipt_merged (
    old_id     INTEGER PRIMARY KEY,
    receipt_id INTEGER NOT NULL REFERENCES receipt (id) ON DELETE CASCADE
) STRICT;
CREATE INDEX receipt_merged_into ON receipt_merged (receipt_id);
-- SQLite may give the number of a deleted record to a new one.
CREATE TRIGGER receipt_number_taken AFTER INSERT ON receipt BEGIN
    DELETE FROM receipt_merged WHERE old_id = NEW.id;
END;

-- Look alike, but the owner said they are two different ones.
CREATE TABLE receipt_distinct (
    first_id  INTEGER NOT NULL REFERENCES receipt (id) ON DELETE CASCADE,
    second_id INTEGER NOT NULL REFERENCES receipt (id) ON DELETE CASCADE,
    PRIMARY KEY (first_id, second_id),
    CHECK (first_id < second_id)
) STRICT, WITHOUT ROWID;
CREATE INDEX receipt_distinct_second ON receipt_distinct (second_id);

-- "till/receipt": the numbers the tax service knows it by, from its XML or the code.
ALTER TABLE receipt ADD COLUMN fiscal TEXT;
-- JSON: where it may be on the tax service's site when there is no code to tell for certain.
ALTER TABLE receipt ADD COLUMN links TEXT;
