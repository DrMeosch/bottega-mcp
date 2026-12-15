-- Pins and deletes of results.
--
-- A pinned result (`pinned_at` set) is kept past its retention and is never evicted for room; unpinning
-- returns it to its original expiry (`expires_at` never changes). A result its owner deleted keeps its row
-- for the history: `expired_at` is the time of the delete, `expired_reason` is `deleted`, and `deleted_by`
-- names who deleted it.
ALTER TABLE result
    ADD COLUMN pinned_at timestamptz,
    ADD COLUMN pinned_by text,
    ADD COLUMN deleted_by text;

ALTER TABLE result DROP CONSTRAINT result_expired_reason_check;
ALTER TABLE result ADD CONSTRAINT result_expired_reason_check
    CHECK (expired_reason IN ('retention', 'evicted', 'missing', 'deleted'));
