CREATE TABLE member_jobs (
    id BIGSERIAL PRIMARY KEY,
    requested_by BIGINT NOT NULL,
    chat_ref TEXT NOT NULL,
    chat_id BIGINT,
    chat_title TEXT,
    mode TEXT NOT NULL,
    days INT,
    hash_ids BOOLEAN NOT NULL DEFAULT FALSE,
    status TEXT NOT NULL DEFAULT 'pending',
    progress JSONB NOT NULL DEFAULT '{}',
    total_hint INT,
    collected INT NOT NULL DEFAULT 0,
    next_run_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    deadline_at TIMESTAMPTZ NOT NULL,
    error TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    finished_at TIMESTAMPTZ,
    delivered_at TIMESTAMPTZ
);
CREATE INDEX member_jobs_active_idx ON member_jobs (next_run_at) WHERE status IN ('pending', 'paused');

CREATE TABLE member_rows (
    job_id BIGINT NOT NULL REFERENCES member_jobs(id) ON DELETE CASCADE,
    user_id BIGINT NOT NULL,
    username TEXT,
    first_name TEXT,
    last_name TEXT,
    role TEXT,
    is_bot BOOLEAN NOT NULL DEFAULT FALSE,
    is_deleted BOOLEAN NOT NULL DEFAULT FALSE,
    joined_at TIMESTAMPTZ,
    in_members BOOLEAN NOT NULL DEFAULT FALSE,
    in_authors BOOLEAN NOT NULL DEFAULT FALSE,
    msg_count INT NOT NULL DEFAULT 0,
    last_msg_at TIMESTAMPTZ,
    PRIMARY KEY (job_id, user_id)
);
