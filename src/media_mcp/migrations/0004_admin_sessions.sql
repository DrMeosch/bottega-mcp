-- The sessions of the admin account (the admin pages under /images/admin/).
--
-- A session is found by the sha256 of the random token its cookie holds, so the table never holds a token
-- that opens one. `account` is the fingerprint of the account it was opened for (a sha256 over the configured
-- username and password hash): a session of another fingerprint is not valid, so that a changed username or
-- password hash ends every earlier session. A session ends at `expires_at` (a fixed lifetime from the
-- sign-in, never renewed) or at sign-out, which deletes its row; rows past their end are deleted at the next
-- sign-in and by the periodic sweep.
CREATE TABLE admin_session (
    token_sha256 text PRIMARY KEY,
    account text NOT NULL,
    created_at timestamptz NOT NULL,
    expires_at timestamptz NOT NULL,
    last_seen_at timestamptz NOT NULL
);

CREATE INDEX admin_session_expires_idx ON admin_session (expires_at);
