CREATE TABLE proposals (
    id TEXT PRIMARY KEY NOT NULL,
    job_id BIGINT NOT NULL REFERENCES jobs(id),
    attempt_id TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL,
    recommendation TEXT NOT NULL CHECK (recommendation IS JSON),
    choice TEXT CHECK (choice IN ('accept', 'reject')),
    comment TEXT,
    decided_at TIMESTAMPTZ,
    UNIQUE (job_id, attempt_id),
    CHECK ((choice IS NULL AND comment IS NULL AND decided_at IS NULL)
        OR (choice IS NOT NULL AND comment IS NOT NULL AND length(trim(comment)) > 0
            AND decided_at IS NOT NULL))
);
