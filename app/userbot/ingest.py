"""Единый поток: каждое уникальное сообщение -> таблица messages (очередь на пересылку в хаб). Без Telethon."""
from __future__ import annotations

import logging
from datetime import datetime

from app.filter.dedup import hamming, signature
from app.userbot.pipeline import hash_sender

log = logging.getLogger(__name__)


async def _find_duplicate(conn, th: str, sk: str, sh: int, days: int) -> int | None:
    row = await conn.fetchrow(
        "SELECT id FROM messages WHERE text_hash=$1 AND created_at > now() - make_interval(days => $2) ORDER BY id LIMIT 1", th, days)
    if row:
        return row["id"]
    if len(sk.split()) >= 6:
        rows = await conn.fetch(
            "SELECT id, simhash FROM messages WHERE status='new' AND simhash IS NOT NULL "
            "AND created_at > now() - make_interval(days => $1) ORDER BY id DESC LIMIT 5000", min(days, 7))
        for r in rows:
            if hamming(r["simhash"], sh) <= 4:
                return r["id"]
    return None


async def ingest(pool, *, salt: str, source_id: int | None, chat_id: int, chat_title: str | None, message_id: int,
                 topic_id: int | None, link: str | None, sender_id: int | None, text: str, sent_at: datetime,
                 get_profile=None, min_chars: int = 8, dedup_days: int = 14) -> str:
    """Возвращает: 'skip' | 'duplicate' | 'stored' | 'exists'. Дубликаты пишутся (для статистики), но в хаб не уходят."""
    sk, th, sh = signature(text)
    if len(sk.replace(" ", "")) < min_chars:
        return "skip"
    profile_url = None
    if get_profile is not None:
        try:
            profile_url = await get_profile()
        except Exception as e:  # noqa: BLE001
            log.warning("не удалось получить профиль автора: %s", type(e).__name__)
    async with pool.acquire() as conn:
        async with conn.transaction():
            dup = await _find_duplicate(conn, th, sk, sh, dedup_days)
            row = await conn.fetchrow(
                """INSERT INTO messages (source_id, chat_id, message_id, topic_id, chat_title, link, sent_at, sender_hash,
                       profile_url, text, text_hash, simhash, status, duplicate_of, hub_status)
                   VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12,$13,$14,$15)
                   ON CONFLICT (chat_id, message_id) DO NOTHING RETURNING id""",
                source_id, chat_id, message_id, topic_id, chat_title, link, sent_at, hash_sender(salt, sender_id),
                profile_url, text, th, sh, "duplicate" if dup else "new", dup, "none" if dup else "pending")
    if row is None:
        return "exists"
    return "duplicate" if dup else "stored"
