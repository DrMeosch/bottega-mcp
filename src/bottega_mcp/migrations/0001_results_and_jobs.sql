-- The results (images and videos) and the jobs (tool calls) of bottega-mcp.
--
-- A result is a row for good: its file in the store directory is deleted when its retention is over or
-- when the store needs the room, and the row is then marked expired (`expired_at`, `expired_reason`), not
-- deleted, so that the history of what was made stays. Handles never change and are never reused.
CREATE TABLE result (
    handle text PRIMARY KEY,
    -- Creation order, which is also the order in which results are evicted.
    seq bigint GENERATED ALWAYS AS IDENTITY UNIQUE,
    kind text NOT NULL CHECK (kind IN ('image', 'video')),
    user_id text NOT NULL,
    chat_id text,
    model text NOT NULL,
    -- NULL for a result made before the database existed (imported from its metadata file).
    prompt text,
    size_bytes bigint NOT NULL CHECK (size_bytes >= 0),
    file_name text NOT NULL,
    mime_type text NOT NULL,
    width integer,
    height integer,
    created_at timestamptz NOT NULL,
    expires_at timestamptz NOT NULL,
    -- When the file was deleted, and why: `retention` (its time was up), `evicted` (the store needed the
    -- room) or `missing` (the file was gone, for example on a new volume).
    expired_at timestamptz,
    expired_reason text CHECK (expired_reason IN ('retention', 'evicted', 'missing')),
    -- What the gateway reported the call cost, when it reported it.
    cost numeric,
    gateway_video_id text,
    job_id text
);

CREATE INDEX result_user_created_idx ON result (user_id, created_at DESC, seq DESC);
CREATE INDEX result_expires_idx ON result (expires_at) WHERE expired_at IS NULL;

-- A job is one tool call that makes a result. `arguments` holds what the caller asked for, without the
-- caller's token and without image bytes (handles and Open WebUI file ids only). A running job's process
-- touches `heartbeat_at` every few seconds. A video job keeps the gateway's id of its video job
-- (`gateway_video_id`, with its model and attempt: 0 the primary model, 1 the fallback) from the moment
-- the gateway returns it, so that a restarted server resumes waiting for it instead of starting it again.
CREATE TABLE job (
    id text PRIMARY KEY,
    user_id text NOT NULL,
    chat_id text,
    tool text NOT NULL,
    arguments jsonb NOT NULL,
    state text NOT NULL CHECK (state IN ('running', 'succeeded', 'failed', 'cancelled')),
    result_handle text,
    -- The note the result line carries (why the fallback model answered), so that check_job answers
    -- exactly what the call answered.
    result_note text,
    error text,
    created_at timestamptz NOT NULL,
    started_at timestamptz,
    finished_at timestamptz,
    heartbeat_at timestamptz NOT NULL,
    gateway_video_id text,
    gateway_model text,
    gateway_attempt integer,
    gateway_started_at timestamptz,
    -- Why the primary model failed when the fallback took over, for the result's note.
    primary_error text,
    -- The model that failed, when the fallback took over.
    primary_model text,
    -- The file in the store directory (not a result, no handle) that holds the image a video job starts
    -- from, until the job ends, so that a restarted server can start the fallback model from it.
    frame_file text
);

CREATE INDEX job_user_created_idx ON job (user_id, created_at DESC, id DESC);
CREATE INDEX job_active_idx ON job (heartbeat_at) WHERE state IN ('running');
