"""Пересылка очереди в хаб-группу. Именно пересылка (forward), чтобы в целевых чатах осталась плашка
«Переслано от …» с автором исходного сообщения. Для чатов с запретом пересылки — копия с шапкой."""
from __future__ import annotations

import asyncio
import logging

from telethon.errors import FloodWaitError, RPCError

log = logging.getLogger("userbot.hub")
MAX_ATTEMPTS = 3


def copy_text(row) -> str:
    head = [f"📋 {row['chat_title'] or 'чат'}"]
    if row["link"]:
        head.append(f"🔗 {row['link']}")
    if row["profile_url"]:
        head.append(f"👤 {row['profile_url']}")
    return "\n".join(head) + "\n\n" + row["text"]


async def forward_one(ub, row) -> tuple[str, int]:
    """-> ('forwarded'|'copied', id сообщения в хабе)."""
    src = ub.sources.get(row["chat_id"])
    if not src:
        raise LookupError("чат-источник сейчас не подключён")
    try:
        res = await ub.client.forward_messages(ub.hub, row["message_id"], from_peer=src["entity"])
        res = res[0] if isinstance(res, list) else res
        return "forwarded", res.id
    except RPCError as e:
        if "FORWARDS_RESTRICTED" not in str(getattr(e, "message", e)).upper() and "FORWARDS_RESTRICTED" not in type(e).__name__.upper():
            raise
    sent = await ub.client.send_message(ub.hub, copy_text(row), link_preview=False)
    return "copied", sent.id


async def hub_loop(ub) -> None:
    pool, cfg = ub.pool, ub.routes["hub"]
    interval = float(cfg["interval_seconds"])
    while True:
        try:
            if ub.hub is None:
                await ub.resolve_hub()
                if ub.hub is None:
                    await asyncio.sleep(30)
                    continue
            rows = await pool.fetch(
                """SELECT id, chat_id, message_id, chat_title, link, profile_url, text, hub_attempts,
                          extract(epoch FROM now() - sent_at)/3600 AS age_h
                   FROM messages WHERE hub_status='pending' ORDER BY id LIMIT 10""")
            if not rows:
                await asyncio.sleep(2)
                continue
            for r in rows:
                if r["age_h"] > cfg["max_age_hours"]:
                    await pool.execute("UPDATE messages SET hub_status='failed', hub_error='устарело', hub_at=now() WHERE id=$1", r["id"])
                    continue
                try:
                    status, hub_mid = await forward_one(ub, r)
                    await pool.execute("UPDATE messages SET hub_status=$2, hub_message_id=$3, hub_error=NULL, hub_at=now() WHERE id=$1",
                                       r["id"], status, hub_mid)
                except FloodWaitError as e:
                    log.warning("FloodWait при пересылке в хаб: %ss", e.seconds)
                    await asyncio.sleep(e.seconds + 1)
                    break
                except Exception as e:  # noqa: BLE001
                    attempts = r["hub_attempts"] + 1
                    log.warning("пересылка в хаб не удалась id=%s: %s %s", r["id"], type(e).__name__, str(e)[:100])
                    await pool.execute(
                        "UPDATE messages SET hub_attempts=$2, hub_error=$3, hub_status=CASE WHEN $2 >= $4 THEN 'failed' ELSE 'pending' END, hub_at=now() WHERE id=$1",
                        r["id"], attempts, f"{type(e).__name__}: {str(e)[:80]}", MAX_ATTEMPTS)
                await asyncio.sleep(interval)
        except FloodWaitError as e:
            await asyncio.sleep(e.seconds + 1)
        except Exception:  # noqa: BLE001
            log.exception("ошибка цикла пересылки в хаб")
            await asyncio.sleep(10)
