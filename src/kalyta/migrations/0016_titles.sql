-- The owner's own name for an operation: shops sign their payments in odd ways.
-- "description" stays what the bank said: categories are learnt from it, and the
-- statement may bring it again. "shown" is what people see.
ALTER TABLE txn ADD COLUMN title TEXT CHECK (title <> '');
ALTER TABLE txn ADD COLUMN shown TEXT GENERATED ALWAYS AS (coalesce(title, description)) VIRTUAL;

-- Given to a receipt before its payment is known; moves to the payment once it is.
ALTER TABLE receipt ADD COLUMN title TEXT CHECK (title <> '');
