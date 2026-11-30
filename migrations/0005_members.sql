-- Реестр участников чата по запросу админа (/members). Данные людей хранятся только пока идёт сбор
-- и до выдачи CSV, затем member_rows стирается; member_jobs остаётся как журнал (кто, какой чат, сколько).
CREATE TABLE member_jobs (
    id BIGSERIAL PRIMARY KEY,
    requested_by BIGINT NOT NULL,                 -- Telegram id админа бота
    chat_ref TEXT NOT NULL,                       -- @username или числовой id
    chat_id BIGINT,
    chat_title TEXT,
    mode TEXT NOT NULL,                           -- members | messages | all
    days INT,                                     -- глубина истории для messages/all
    hash_ids BOOLEAN NOT NULL DEFAULT FALSE,
    status TEXT NOT NULL DEFAULT 'pending',       -- pending | running | paused | done | failed | cancelled
    progress JSONB NOT NULL DEFAULT '{}',         -- где остановились (позиции, фаза, счётчики запросов)
    total_hint INT,                               -- сколько участников заявляет Telegram
    collected INT NOT NULL DEFAULT 0,
    next_run_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    deadline_at TIMESTAMPTZ NOT NULL,             -- общий срок задачи (30 дней)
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
    role TEXT,                                    -- участник | админ | владелец
    is_bot BOOLEAN NOT NULL DEFAULT FALSE,
    is_deleted BOOLEAN NOT NULL DEFAULT FALSE,
    joined_at TIMESTAMPTZ,
    in_members BOOLEAN NOT NULL DEFAULT FALSE,
    in_authors BOOLEAN NOT NULL DEFAULT FALSE,
    msg_count INT NOT NULL DEFAULT 0,
    last_msg_at TIMESTAMPTZ,
    PRIMARY KEY (job_id, user_id)
);
