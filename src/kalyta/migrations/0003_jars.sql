-- monobank jars ("банки") are accounts too: their statements pair up with the
-- card's transfers into them. Each jar can mirror a savings fund.
ALTER TABLE account ADD COLUMN is_jar INTEGER NOT NULL DEFAULT 0 CHECK (is_jar IN (0, 1));
ALTER TABLE account ADD COLUMN fund_id INTEGER REFERENCES fund (id);

CREATE UNIQUE INDEX account_fund ON account (fund_id) WHERE fund_id IS NOT NULL;
