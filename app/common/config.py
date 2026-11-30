"""Конфигурация: секреты — из переменных окружения, список чатов — из config/chats.yml."""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

import yaml


def _env(name: str, default: str | None = None, required: bool = False) -> str:
    v = os.environ.get(name, default)
    if required and not v:
        raise RuntimeError(f"Не задана переменная окружения {name}")
    return v or ""


@dataclass
class Settings:
    database_url: str
    rules_dir: str
    config_path: str
    locales_dir: str
    migrations_dir: str
    routes_path: str
    hash_salt: str
    log_level: str
    tg_api_id: int = 0
    tg_api_hash: str = ""
    tg_session_path: str = "/secrets/userbot"
    bot_token: str = ""
    admin_ids: list[int] = field(default_factory=list)


def load_settings(need_userbot: bool = False, need_bot: bool = False) -> Settings:
    s = Settings(
        database_url=_env("DATABASE_URL", required=True),
        rules_dir=_env("RULES_DIR", "rules"),
        config_path=_env("CONFIG_PATH", "config/chats.yml"),
        locales_dir=_env("LOCALES_DIR", "locales"),
        migrations_dir=_env("MIGRATIONS_DIR", "migrations"),
        routes_path=_env("ROUTES_PATH", "config/routes.yml"),
        hash_salt=_env("HASH_SALT", "change-me"),
        log_level=_env("LOG_LEVEL", "INFO"),
    )
    if need_userbot:
        s.tg_api_id = int(_env("TG_API_ID", required=True))
        s.tg_api_hash = _env("TG_API_HASH", required=True)
        s.tg_session_path = _env("TG_SESSION_PATH", "/secrets/userbot")
    if need_bot:
        s.bot_token = _env("BOT_TOKEN", required=True)
        s.admin_ids = [int(x) for x in _env("ADMIN_IDS", required=True).replace(" ", "").split(",") if x]
    return s


def load_chats_config(path: str) -> dict:
    p = Path(path)
    data = yaml.safe_load(p.read_text(encoding="utf-8")) if p.exists() else {}
    data = data or {}
    d = data.setdefault("defaults", {})
    d.setdefault("notify_threshold", 50)
    d.setdefault("max_sources", 25)
    d.setdefault("backfill_hours", 0)
    d.setdefault("notify_window_minutes", 720)
    d.setdefault("default_language", "ru")
    data.setdefault("sources", [])
    return data


def load_routes(path: str) -> dict:
    """Хаб и маршруты (config/routes.yml). Нет файла или hub.chat_id — единый поток выключен,
    система работает как раньше (только фильтр попутчиков)."""
    p = Path(path)
    data = (yaml.safe_load(p.read_text(encoding="utf-8")) if p.exists() else None) or {}
    hub = data.setdefault("hub", {}) or {}
    data["hub"] = hub
    hub["chat_id"] = int(hub["chat_id"]) if hub.get("chat_id") else None
    hub.setdefault("interval_seconds", 3)        # пауза между пересылками в хаб (лимиты Telegram)
    hub.setdefault("max_age_hours", 24)          # старше — в хаб уже не пересылаем
    data.setdefault("dedup_days", 14)
    data.setdefault("min_chars", 8)
    r = data.setdefault("router", {}) or {}
    data["router"] = r
    r.setdefault("interval_seconds", 3)          # пауза между отправками в целевые чаты
    r.setdefault("max_attempts", 3)
    r.setdefault("unknown_city", "skip")         # skip | any
    routes = []
    for item in data.get("routes") or []:
        dest = item.get("dest") or {}
        if not item.get("topic") or not dest.get("chat_id"):
            continue
        routes.append({
            "id": str(item.get("id") or f"{item['topic']}_{item.get('city') or 'any'}"),
            "topic": str(item["topic"]), "city": (str(item["city"]) if item.get("city") else None),
            "chat_id": int(dest["chat_id"]), "thread_id": int(dest["thread_id"]) if dest.get("thread_id") else None,
        })
    data["routes"] = routes
    data["enabled"] = bool(hub["chat_id"])
    return data
