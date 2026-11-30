"""CSV-реестр участников: дубли по имени, защита от «формул» в Excel, хеширование id. Без Telegram и БД."""
from __future__ import annotations

import csv
import hashlib
import io
from datetime import datetime

from app.filter.normalize import skeleton

COLUMNS = ["user_id", "username", "first_name", "last_name", "role", "is_bot", "is_deleted",
           "joined_at", "source", "msg_count", "last_msg_at", "dup_group"]


def hash_id(salt: str, user_id: int) -> str:
    """Та же формула, что у хешей авторов в таблице matches (чтобы id можно было сопоставить)."""
    return hashlib.sha256(f"{salt}|{user_id}".encode()).hexdigest()[:32]


def _safe(v) -> str:
    """Ячейки, начинающиеся с = + - @, Excel принимает за формулу; имена задаёт пользователь Telegram."""
    s = "" if v is None else str(v)
    return "'" + s if s[:1] in ("=", "+", "-", "@", "\t", "\r") else s


def _fmt(dt: datetime | None) -> str:
    return dt.strftime("%Y-%m-%d %H:%M") if dt else ""


def dup_groups(rows: list[dict]) -> dict[int, int]:
    """user_id -> номер группы дублей (одинаковые имя+фамилия в любой раскладке/написании; от 2 аккаунтов)."""
    by_key: dict[str, list[int]] = {}
    for r in rows:
        if r.get("is_deleted"):
            continue
        key = skeleton(f"{r.get('first_name') or ''} {r.get('last_name') or ''}").replace(" ", "")
        if len(key) >= 4:
            by_key.setdefault(key, []).append(r["user_id"])
    out: dict[int, int] = {}
    n = 0
    for key in sorted(by_key):
        ids = by_key[key]
        if len(ids) >= 2:
            n += 1
            for uid in ids:
                out[uid] = n
    return out


def source_of(r: dict) -> str:
    if r.get("in_members") and r.get("in_authors"):
        return "участник и автор"
    return "участник" if r.get("in_members") else "автор (в списке не найден)"


def build_csv(rows: list[dict], *, salt: str = "", hash_ids: bool = False) -> bytes:
    """CSV в UTF-8 с BOM, разделитель «;» (так его открывает русский Excel; Google Таблицы тоже понимают)."""
    groups = dup_groups(rows)
    buf = io.StringIO()
    w = csv.writer(buf, delimiter=";", lineterminator="\r\n")
    w.writerow(COLUMNS)
    for r in sorted(rows, key=lambda r: (groups.get(r["user_id"], 10**9), (r.get("first_name") or "").lower(), r["user_id"])):
        uid = hash_id(salt, r["user_id"]) if hash_ids else r["user_id"]
        w.writerow([uid, _safe(r.get("username")), _safe(r.get("first_name")), _safe(r.get("last_name")), r.get("role") or "",
                    "да" if r.get("is_bot") else "", "да" if r.get("is_deleted") else "", _fmt(r.get("joined_at")),
                    source_of(r), r.get("msg_count") or "", _fmt(r.get("last_msg_at")), groups.get(r["user_id"], "")])
    return ("\ufeff" + buf.getvalue()).encode("utf-8")
