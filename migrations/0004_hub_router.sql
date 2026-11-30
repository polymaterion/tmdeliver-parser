-- Единый поток сообщений: юзербот -> хаб-группа -> роутер -> целевые чаты/топики.

-- «Городской ярлык» чата-источника (spb, moscow …): город по умолчанию, если в тексте города нет
ALTER TABLE sources ADD COLUMN IF NOT EXISTS city TEXT;

CREATE TABLE messages (
    id BIGSERIAL PRIMARY KEY,
    source_id INT REFERENCES sources(id) ON DELETE SET NULL,
    chat_id BIGINT NOT NULL,
    message_id BIGINT NOT NULL,
    topic_id BIGINT,                          -- id топика в чате-форуме (если есть)
    chat_title TEXT,
    link TEXT,
    sent_at TIMESTAMPTZ NOT NULL,
    sender_hash TEXT,
    profile_url TEXT,
    text TEXT NOT NULL,
    text_hash TEXT NOT NULL,
    simhash BIGINT,
    status TEXT NOT NULL DEFAULT 'new',       -- new | duplicate
    duplicate_of BIGINT REFERENCES messages(id) ON DELETE SET NULL,
    -- шаг 1: пересылка в хаб (делает юзербот)
    hub_status TEXT NOT NULL DEFAULT 'pending',   -- pending | forwarded | copied | failed
    hub_message_id BIGINT,
    hub_attempts INT NOT NULL DEFAULT 0,
    hub_error TEXT,
    hub_at TIMESTAMPTZ,
    -- шаг 2: классификация и рассылка (делает роутер в боте)
    topic TEXT,                               -- jobs | housing | rides | NULL (не подошло)
    topic_score INT,
    topic_city TEXT,
    topic_info JSONB,
    routed_at TIMESTAMPTZ,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT messages_msg_uniq UNIQUE (chat_id, message_id)
);
CREATE INDEX messages_hub_queue_idx ON messages (id) WHERE hub_status = 'pending';
CREATE INDEX messages_route_queue_idx ON messages (id) WHERE hub_status IN ('forwarded', 'copied') AND routed_at IS NULL;
CREATE INDEX messages_text_hash_idx ON messages (text_hash);
CREATE INDEX messages_created_idx ON messages (created_at);

CREATE TABLE deliveries (
    id BIGSERIAL PRIMARY KEY,
    message_id BIGINT NOT NULL REFERENCES messages(id) ON DELETE CASCADE,
    route_id TEXT NOT NULL,
    dest_chat_id BIGINT NOT NULL,
    dest_thread_id BIGINT,
    dest_message_id BIGINT,
    status TEXT NOT NULL DEFAULT 'pending',   -- pending | sent | failed
    attempts INT NOT NULL DEFAULT 0,
    error TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    sent_at TIMESTAMPTZ,
    CONSTRAINT deliveries_uniq UNIQUE (message_id, route_id)
);
CREATE INDEX deliveries_pending_idx ON deliveries (id) WHERE status = 'pending';
