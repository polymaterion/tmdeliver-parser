"""Роутер: классифицирует сообщения из хаба по темам и пересылает ИЗ ХАБА в нужные чаты/топики
(пересылка из хаба сохраняет плашку «Переслано от» с автором исходного сообщения)."""
from __future__ import annotations

import asyncio
import json
import logging

from aiogram import Bot
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError, TelegramRetryAfter

from app.filter.engine import FilterEngine
from app.filter.topics import TopicEngine

log = logging.getLogger("bot.routing")

TOPIC_TITLES = {"jobs": "Работа", "housing": "Жильё", "rides": "Попутчики и такси"}


def match_routes(routes: list[dict], topic: str | None, city: str | None, unknown_city: str = "skip") -> list[dict]:
    """Маршруты, подходящие сообщению. Маршрут с city требует совпадения города; при неизвестном
    городе сообщение уходит в такие маршруты только если unknown_city: any."""
    if not topic:
        return []
    out = []
    for r in routes:
        if r["topic"] != topic:
            continue
        if r["city"] is None or r["city"] == city or (city is None and unknown_city == "any"):
            out.append(r)
    return out


async def classify_pending(pool, te: TopicEngine, cfg: dict, limit: int = 30) -> int:
    """Берёт из очереди сообщения, уже пересланные в хаб; классифицирует и создаёт задания на доставку."""
    n = 0
    async with pool.acquire() as conn:
        async with conn.transaction():
            rows = await conn.fetch(
                """SELECT m.id, m.text, m.sent_at, s.city AS source_city FROM messages m
                   LEFT JOIN sources s ON s.id = m.source_id
                   WHERE m.hub_status IN ('forwarded','copied') AND m.routed_at IS NULL
                   ORDER BY m.id LIMIT $1 FOR UPDATE OF m SKIP LOCKED""", limit)
            for r in rows:
                res = te.classify(r["text"], source_city=r["source_city"], now=r["sent_at"])
                dests = match_routes(cfg["routes"], res.topic, res.city, cfg["router"]["unknown_city"])
                await conn.execute(
                    "UPDATE messages SET topic=$2, topic_score=$3, topic_city=$4, topic_info=$5, routed_at=now() WHERE id=$1",
                    r["id"], res.topic, res.score or None, res.city, json.dumps(res.to_dict(), ensure_ascii=False))
                for d in dests:
                    await conn.execute(
                        "INSERT INTO deliveries(message_id, route_id, dest_chat_id, dest_thread_id) VALUES($1,$2,$3,$4) ON CONFLICT DO NOTHING",
                        r["id"], d["id"], d["chat_id"], d["thread_id"])
                n += 1
    return n


async def deliver_pending(bot: Bot, pool, cfg: dict, limit: int = 10) -> int:
    hub_id, interval, max_attempts = cfg["hub"]["chat_id"], float(cfg["router"]["interval_seconds"]), int(cfg["router"]["max_attempts"])
    rows = await pool.fetch(
        """SELECT d.id, d.dest_chat_id, d.dest_thread_id, d.attempts, m.hub_message_id
           FROM deliveries d JOIN messages m ON m.id = d.message_id
           WHERE d.status='pending' AND d.attempts < $1 ORDER BY d.id LIMIT $2""", max_attempts, limit)
    sent = 0
    for d in rows:
        try:
            msg = await bot.forward_message(chat_id=d["dest_chat_id"], from_chat_id=hub_id, message_id=d["hub_message_id"],
                                            message_thread_id=d["dest_thread_id"])
            await pool.execute("UPDATE deliveries SET status='sent', dest_message_id=$2, sent_at=now(), attempts=attempts+1, error=NULL WHERE id=$1",
                               d["id"], msg.message_id)
            sent += 1
        except TelegramRetryAfter as e:
            log.warning("лимит Telegram: пауза %ss", e.retry_after)
            await asyncio.sleep(e.retry_after + 1)
            break
        except (TelegramBadRequest, TelegramForbiddenError) as e:
            err = f"{type(e).__name__}: {str(getattr(e, 'message', e))[:100]}"
            log.warning("не удалось переслать delivery=%s: %s", d["id"], err)
            attempts = d["attempts"] + 1
            await pool.execute("UPDATE deliveries SET attempts=$2, error=$3, status=CASE WHEN $2 >= $4 THEN 'failed' ELSE 'pending' END WHERE id=$1",
                               d["id"], attempts, err, max_attempts)
        except Exception as e:  # noqa: BLE001
            log.exception("ошибка доставки delivery=%s", d["id"])
            await pool.execute("UPDATE deliveries SET attempts=attempts+1, error=$2 WHERE id=$1", d["id"], type(e).__name__)
        await asyncio.sleep(interval)
    return sent


async def router_loop(bot: Bot, pool, cfg: dict, rules_dir: str) -> None:
    tm = FilterEngine.from_dir(rules_dir)
    te = TopicEngine.from_dir(rules_dir, tm)
    log.info("роутер запущен: маршрутов %d, хаб %s", len(cfg["routes"]), cfg["hub"]["chat_id"])
    while True:
        try:
            if te.changed() or tm.changed():
                tm = FilterEngine.from_dir(rules_dir)
                te = TopicEngine.from_dir(rules_dir, tm)
                log.info("словари тем перезагружены")
            did = await classify_pending(pool, te, cfg)
            did += await deliver_pending(bot, pool, cfg)
            if not did:
                await asyncio.sleep(2)
        except Exception:  # noqa: BLE001
            log.exception("ошибка цикла роутера")
            await asyncio.sleep(10)
