-- What model calls cost that gave no result to keep: a video that failed or was cancelled after the gateway
-- started it, or an answer that was no usable image. What a result cost stays in `result.cost`; the spend is
-- both together. A row for good and in a table of its own, so that the spend does not change when a user
-- deletes the job.
CREATE TABLE unkept_spend (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    created_at timestamptz NOT NULL,
    user_id text NOT NULL,
    tool text NOT NULL,
    model text NOT NULL,
    job_id text NOT NULL,
    cost numeric NOT NULL CHECK (cost >= 0)
);

CREATE INDEX unkept_spend_created_idx ON unkept_spend (created_at);
