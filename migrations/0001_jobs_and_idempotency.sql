CREATE TABLE jobs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    owner_id TEXT NOT NULL,
    correlation_id TEXT NOT NULL,
    operation TEXT NOT NULL,
    params_json TEXT NOT NULL CHECK (json_valid(params_json)),
    status TEXT NOT NULL CHECK (status IN (
        'created', 'running', 'waiting_quota', 'done', 'failed', 'cancelled'
    )),
    result_json TEXT CHECK (result_json IS NULL OR json_valid(result_json)),
    error_code TEXT,
    error_message TEXT,
    active_tools INTEGER NOT NULL DEFAULT 0 CHECK (active_tools >= 0),
    retry_at TEXT,
    quota_started_at TEXT,
    quota_wait_seconds REAL NOT NULL DEFAULT 0 CHECK (quota_wait_seconds >= 0),
    execution_id TEXT
);
CREATE INDEX idx_jobs_status_id ON jobs(status, id);
CREATE TABLE idempotency_keys (
    owner_id TEXT NOT NULL,
    key TEXT NOT NULL,
    job_id INTEGER NOT NULL UNIQUE REFERENCES jobs(id) ON DELETE CASCADE,
    operation TEXT NOT NULL,
    params_json TEXT NOT NULL CHECK (json_valid(params_json)),
    PRIMARY KEY(owner_id, key)
);
