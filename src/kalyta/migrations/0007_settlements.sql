-- Settlements: a running account with a person ("who owes whom").
--
-- A settlement is an external fund owned by that person. Its balance is money
-- of theirs that sits on my accounts: > 0 means I owe them, < 0 means they owe
-- me. Money they send, purchases made for them and transfers back to them are
-- all allocated to it, so it nets out by itself.
ALTER TABLE fund ADD COLUMN is_settlement INTEGER NOT NULL DEFAULT 0
    CHECK (is_settlement IN (0, 1));

-- One open settlement per person.
CREATE UNIQUE INDEX fund_settlement ON fund (owner_id) WHERE is_settlement = 1 AND status = 'open';

CREATE TRIGGER fund_settlement_kind_insert
BEFORE INSERT ON fund
WHEN NEW.is_settlement = 1 AND NEW.kind <> 'external'
BEGIN
    SELECT RAISE(ABORT, 'a settlement fund must be external');
END;

CREATE TRIGGER fund_settlement_kind_update
BEFORE UPDATE OF is_settlement, kind ON fund
WHEN NEW.is_settlement = 1 AND NEW.kind <> 'external'
BEGIN
    SELECT RAISE(ABORT, 'a settlement fund must be external');
END;

-- Transfer counterparties learned from the owner's decisions, so the next
-- transfer to or from the same person suggests their settlement.
-- key: 'iban:<iban>' or 'name:<casefolded name>'.
CREATE TABLE counterparty (
    key        TEXT    PRIMARY KEY,
    person_id  INTEGER NOT NULL REFERENCES person (id) ON DELETE CASCADE,
    updated_at INTEGER NOT NULL DEFAULT (unixepoch())
) STRICT;

CREATE INDEX counterparty_person ON counterparty (person_id);
