CREATE TABLE proposals (
    id TEXT PRIMARY KEY NOT NULL,
    job_id INTEGER NOT NULL REFERENCES jobs(id),
    attempt_id TEXT NOT NULL,
    created_at TEXT NOT NULL,
    recommendation TEXT NOT NULL CHECK (json_valid(recommendation)),
    choice TEXT CHECK (choice IN ('accept', 'reject')),
    comment TEXT,
    decided_at TEXT,
    UNIQUE (job_id, attempt_id),
    CHECK ((choice IS NULL AND comment IS NULL AND decided_at IS NULL)
        OR (choice IS NOT NULL AND comment IS NOT NULL AND length(trim(comment)) > 0
            AND decided_at IS NOT NULL))
);
