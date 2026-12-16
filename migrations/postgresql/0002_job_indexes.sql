CREATE INDEX idx_jobs_status_id
    ON jobs(status, id);

CREATE INDEX idx_jobs_owner_id
    ON jobs(owner_id);

CREATE INDEX idx_jobs_correlation_id
    ON jobs(correlation_id);