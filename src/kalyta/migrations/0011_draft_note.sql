-- A note the owner wrote before deciding whose money it was. It moves into the
-- allocation once there is one (ledger.set_allocations). Apart from "comment",
-- which is monobank's and is overwritten by every sync.
ALTER TABLE txn ADD COLUMN draft_note TEXT;
