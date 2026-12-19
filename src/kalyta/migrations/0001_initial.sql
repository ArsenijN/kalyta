-- Kalyta: initial schema.
--
-- Conventions:
--   * money is an integer number of minor units (kopiyky); spending < 0, income > 0;
--   * time is Unix seconds, UTC;
--   * funds are in a single currency (UAH) for now.

-- People: the instance owner and those money comes from or goes to.
CREATE TABLE person (
    id         INTEGER PRIMARY KEY,
    name       TEXT    NOT NULL UNIQUE CHECK (length(trim(name)) > 0),
    is_self    INTEGER NOT NULL DEFAULT 0 CHECK (is_self IN (0, 1)),
    created_at INTEGER NOT NULL DEFAULT (unixepoch())
) STRICT;

-- At most one person is "me".
CREATE UNIQUE INDEX person_single_self ON person (is_self) WHERE is_self = 1;

-- Accounts where money physically sits: a monobank card, a cash wallet.
CREATE TABLE account (
    id            INTEGER PRIMARY KEY,
    kind          TEXT    NOT NULL CHECK (kind IN ('bank', 'cash')),
    external_id   TEXT    UNIQUE,  -- monobank account id
    name          TEXT    NOT NULL UNIQUE CHECK (length(trim(name)) > 0),
    currency_code INTEGER NOT NULL DEFAULT 980,
    created_at    INTEGER NOT NULL DEFAULT (unixepoch())
) STRICT;

-- Funds (envelopes): whose money it is and what it is for.
CREATE TABLE fund (
    id         INTEGER PRIMARY KEY,
    name       TEXT    NOT NULL CHECK (length(trim(name)) > 0),
    owner_id   INTEGER NOT NULL REFERENCES person (id),
    kind       TEXT    NOT NULL
               CHECK (kind IN ('personal', 'target', 'allowance', 'savings', 'external')),
    status     TEXT    NOT NULL DEFAULT 'open' CHECK (status IN ('open', 'closed')),
    created_at INTEGER NOT NULL DEFAULT (unixepoch()),
    closed_at  INTEGER,
    CHECK ((status = 'closed') = (closed_at IS NOT NULL))
) STRICT;

-- Names are unique among open funds; a closed fund's name can be reused.
CREATE UNIQUE INDEX fund_open_name ON fund (name) WHERE status = 'open';
CREATE INDEX fund_owner ON fund (owner_id);

CREATE TABLE category (
    id         INTEGER PRIMARY KEY,
    name       TEXT    NOT NULL UNIQUE CHECK (length(trim(name)) > 0),
    created_at INTEGER NOT NULL DEFAULT (unixepoch())
) STRICT;

-- Transactions: 1:1 with a monobank StatementItem, or entered manually.
-- amount is in the account currency; operation_amount/currency_code in the operation currency.
CREATE TABLE txn (
    id               INTEGER PRIMARY KEY,
    account_id       INTEGER NOT NULL REFERENCES account (id),
    source           TEXT    NOT NULL CHECK (source IN ('mono', 'manual')),
    external_id      TEXT,
    time             INTEGER NOT NULL,
    description      TEXT    NOT NULL DEFAULT '',
    amount           INTEGER NOT NULL,
    operation_amount INTEGER,
    currency_code    INTEGER NOT NULL DEFAULT 980,
    mcc              INTEGER,
    original_mcc     INTEGER,
    hold             INTEGER NOT NULL DEFAULT 0 CHECK (hold IN (0, 1)),
    commission_rate  INTEGER NOT NULL DEFAULT 0,
    cashback_amount  INTEGER NOT NULL DEFAULT 0,
    balance          INTEGER,
    comment          TEXT,
    receipt_id       TEXT,
    invoice_id       TEXT,
    counter_edrpou   TEXT,
    counter_iban     TEXT,
    counter_name     TEXT,
    created_at       INTEGER NOT NULL DEFAULT (unixepoch()),
    updated_at       INTEGER NOT NULL DEFAULT (unixepoch()),
    CHECK ((source = 'mono') = (external_id IS NOT NULL))
) STRICT;

-- Idempotency key for the webhook and the import.
CREATE UNIQUE INDEX txn_external ON txn (source, external_id) WHERE external_id IS NOT NULL;
CREATE INDEX txn_account_time ON txn (account_id, time);
CREATE INDEX txn_time ON txn (time);

-- A logical purchase: item + delivery + fees etc. across several transactions.
CREATE TABLE purchase (
    id         INTEGER PRIMARY KEY,
    title      TEXT    NOT NULL CHECK (length(trim(title)) > 0),
    note       TEXT,
    created_at INTEGER NOT NULL DEFAULT (unixepoch())
) STRICT;

-- A transaction split into parts. Invariant (enforced in code):
-- if a transaction has allocations, they sum to txn.amount.
CREATE TABLE allocation (
    id             INTEGER PRIMARY KEY,
    txn_id         INTEGER NOT NULL REFERENCES txn (id) ON DELETE CASCADE,
    amount         INTEGER NOT NULL CHECK (amount <> 0),
    fund_id        INTEGER NOT NULL REFERENCES fund (id),
    beneficiary_id INTEGER REFERENCES person (id),
    category_id    INTEGER REFERENCES category (id),
    purchase_id    INTEGER REFERENCES purchase (id) ON DELETE SET NULL,
    note           TEXT,
    created_at     INTEGER NOT NULL DEFAULT (unixepoch())
) STRICT;

CREATE INDEX allocation_txn ON allocation (txn_id);
CREATE INDEX allocation_fund ON allocation (fund_id);
CREATE INDEX allocation_beneficiary ON allocation (beneficiary_id);
CREATE INDEX allocation_purchase ON allocation (purchase_id);

-- A part's sign must match the transaction's; zero-amount transactions are not allocated.
CREATE TRIGGER allocation_sign_insert
BEFORE INSERT ON allocation
WHEN (SELECT amount = 0 OR (amount > 0) <> (NEW.amount > 0)
      FROM txn WHERE id = NEW.txn_id)
BEGIN
    SELECT RAISE(ABORT, 'allocation sign differs from transaction sign');
END;

CREATE TRIGGER allocation_sign_update
BEFORE UPDATE OF amount, txn_id ON allocation
WHEN (SELECT amount = 0 OR (amount > 0) <> (NEW.amount > 0)
      FROM txn WHERE id = NEW.txn_id)
BEGIN
    SELECT RAISE(ABORT, 'allocation sign differs from transaction sign');
END;

-- Moves between funds with no account movement
-- (cover a deficit, move a target fund's remainder to personal, etc.).
CREATE TABLE fund_transfer (
    id           INTEGER PRIMARY KEY,
    from_fund_id INTEGER NOT NULL REFERENCES fund (id),
    to_fund_id   INTEGER NOT NULL REFERENCES fund (id),
    amount       INTEGER NOT NULL CHECK (amount > 0),
    time         INTEGER NOT NULL,
    note         TEXT,
    created_at   INTEGER NOT NULL DEFAULT (unixepoch()),
    CHECK (from_fund_id <> to_fund_id)
) STRICT;

CREATE INDEX fund_transfer_from ON fund_transfer (from_fund_id);
CREATE INDEX fund_transfer_to ON fund_transfer (to_fund_id);

-- Allocation state of every transaction.
--   unallocated: no allocations (shows up in /todo);
--   balanced:    allocations sum to the amount;
--   unbalanced:  they do not (e.g. a hold changed the amount) and need review.
CREATE VIEW txn_allocation_status AS
SELECT
    t.id                         AS txn_id,
    t.amount                     AS amount,
    coalesce(sum(a.amount), 0)   AS allocated,
    CASE
        WHEN count(a.id) = 0 THEN 'unallocated'
        WHEN sum(a.amount) = t.amount THEN 'balanced'
        ELSE 'unbalanced'
    END                          AS status
FROM txn AS t
LEFT JOIN allocation AS a ON a.txn_id = t.id
GROUP BY t.id;

-- Fund balance = allocations + transfers in - transfers out.
CREATE VIEW fund_balance AS
SELECT
    f.id AS fund_id,
    coalesce((SELECT sum(amount) FROM allocation WHERE fund_id = f.id), 0)
  + coalesce((SELECT sum(amount) FROM fund_transfer WHERE to_fund_id = f.id), 0)
  - coalesce((SELECT sum(amount) FROM fund_transfer WHERE from_fund_id = f.id), 0) AS balance
FROM fund AS f;
