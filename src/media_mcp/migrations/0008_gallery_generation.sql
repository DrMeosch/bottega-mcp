-- How often a user has ended all their earlier gallery links. The generation is part of what signs a link, so
-- a link of an earlier one opens nothing. A user without a row is at generation 0, whose links are signed as
-- they were before this table, so that they go on working.
CREATE TABLE gallery_generation (
    user_id text PRIMARY KEY,
    generation integer NOT NULL CHECK (generation > 0),
    changed_at timestamptz NOT NULL
);
