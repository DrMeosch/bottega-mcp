-- Who called, on every result and job: `caller` names the client the call came through, besides the user
-- it acted for (`user_id`): `openwebui` for the MCP endpoint (the user's Open WebUI session), else the role
-- and entry name of the REST client token (`service:<name>`, `user:<name>`, `admin:<name>`), never a token.
-- NULL for the rows made before this migration.
ALTER TABLE job ADD COLUMN caller text;
ALTER TABLE result ADD COLUMN caller text;

-- The tool that made a result, so that the spend per tool stays known after its job is deleted.
ALTER TABLE result ADD COLUMN tool text;
UPDATE result SET tool = job.tool FROM job WHERE job.id = result.job_id;

-- What kind of failure a failed job had (`gateway`, `not_found`, ...), so that check_job answers it like
-- the call did, REST with the same HTTP status. NULL for a job that did not fail, or failed before this.
ALTER TABLE job ADD COLUMN error_kind text;

-- Admins list every user's results and jobs, newest first.
CREATE INDEX result_created_idx ON result (created_at DESC, seq DESC);
CREATE INDEX job_created_idx ON job (created_at DESC, id DESC);
