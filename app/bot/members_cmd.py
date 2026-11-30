"""Команда /members: реестр участников чата (только админы бота, только в личке, только для чатов, где вы админ).

Сам сбор делает юзербот (app/userbot/members.py) малыми порциями; бот принимает заявку, показывает прогресс
и присылает CSV. Список людей хранится только до выдачи файла, затем стирается."""
from __future__ import annotations

import asyncio
import html
import json
import logging
import re
from datetime import datetime, timedelta, timezone

from aiogram import Bot, Router
from aiogram.exceptions import TelegramAPIError
from aiogram.filters import Command, CommandObject
from aiogram.types import BufferedInputFile, Message

from app.common.members_export import build_csv, dup_groups

log = logging.getLogger("bot.members")
members_router = Router()
_ST: dict = {}                    # pool, admins, salt — заполняется setup()
DEADLINE_DAYS = 30
MAX_DAYS = 365
DEFAULT_DAYS = 30
SAME_CHAT_COOLDOWN_H = 1

USAGE = (
    "<b>Реестр участников чата</b> (только для чатов, где вы админ)\n\n"
    "<code>/members @чат</code> — список участников\n"
    "<code>/members @чат messages 30</code> — авторы сообщений за 30 дней (работает и когда список скрыт)\n"
    "<code>/members @чат all 30</code> — оба списка вместе\n"
    "Добавьте <code>hash</code>, чтобы в файле id были заменены хешами.\n\n"
    "<code>/members status</code> — ход сбора · <code>/members get [номер]</code> — файл с тем, что собрано сейчас · "
    "<code>/members cancel [номер]</code> — отмена.\n\n"
    "Сбор идёт малыми порциями, чтобы не ограничили аккаунт: чат на 500–2000 человек — минуты, большие — дни. "
    "Общий срок задачи — 30 дней. Файл придёт сюда, в личку. Чат можно указать как @имя, ссылку t.me/… или числовой id."
)


def setup(pool, admins: set[int], salt: str) -> None:
    _ST.update(pool=pool, admins=set(admins), salt=salt)


# ---------------------------------------------------------------- разбор команды
def parse_chat_ref(tok: str) -> str | None:
    t = tok.strip()
    if re.fullmatch(r"-?\d{5,}", t):
        return t
    m = re.fullmatch(r"(?:https?://)?t\.me/c/(\d+)(?:/\d+)*/?", t)
    if m:
        return "-100" + m.group(1)
    m = re.fullmatch(r"(?:https?://)?(?:t\.me/)?@?([A-Za-z][A-Za-z0-9_]{3,31})/?", t)
    return "@" + m.group(1) if m else None


def parse_args(args: str | None) -> dict | str:
    """-> {'cmd': 'status'|'get'|'cancel'|'help', 'id': int|None}  или  {'cmd': 'new', ref, mode, days, hash_ids}; str — ошибка."""
    toks = (args or "").split()
    if not toks:
        return {"cmd": "help"}
    head = toks[0].lower()
    if head in ("status", "статус", "get", "cancel", "отмена"):
        cmd = {"статус": "status", "отмена": "cancel"}.get(head, head)
        if len(toks) > 1:
            if not toks[1].isdigit():
                return "Номер задачи — число, например: /members get 12"
            return {"cmd": cmd, "id": int(toks[1])}
        return {"cmd": cmd, "id": None}
    ref = parse_chat_ref(toks[0])
    if ref is None:
        return "Не понял чат. Укажите @имя, ссылку t.me/… или числовой id (например -1001234567890)."
    mode, days, hash_ids = "members", None, False
    for t in (x.lower() for x in toks[1:]):
        if t in ("messages", "сообщения"):
            mode = "messages"
        elif t in ("all", "все", "всё"):
            mode = "all"
        elif t in ("hash", "хеш"):
            hash_ids = True
        elif t.isdigit():
            days = int(t)
        else:
            return f"Не понял «{html.escape(t)}». Допустимо: messages, all, hash и число дней."
    if days is not None:
        if mode == "members":
            return "Число дней нужно вместе с режимом: messages или all (например: /members @чат messages 30)."
        if not 1 <= days <= MAX_DAYS:
            return f"Дней — от 1 до {MAX_DAYS}."
    if mode != "members" and days is None:
        days = DEFAULT_DAYS
    return {"cmd": "new", "ref": ref, "mode": mode, "days": days, "hash_ids": hash_ids}


# ---------------------------------------------------------------- работа с БД
STATUS_RU = {"pending": "ждёт очереди", "running": "идёт", "paused": "пауза, продолжится сама", "done": "готово",
             "failed": "ошибка", "cancelled": "отменено"}
MODE_RU = {"members": "участники", "messages": "авторы сообщений", "all": "участники + авторы"}


async def create_job(pool, uid: int, p: dict) -> tuple[int | None, str]:
    active = await pool.fetchrow("SELECT id, chat_ref FROM member_jobs WHERE status IN ('pending','running','paused') ORDER BY id LIMIT 1")
    if active:
        return None, f"Сбор #{active['id']} ({html.escape(active['chat_ref'])}) ещё идёт. Дождитесь файла, посмотрите /members status или отмените /members cancel."
    recent = await pool.fetchval(
        "SELECT id FROM member_jobs WHERE lower(chat_ref)=lower($1) AND created_at > now() - make_interval(hours => $2) AND status <> 'cancelled' LIMIT 1",
        p["ref"], SAME_CHAT_COOLDOWN_H)
    if recent:
        return None, f"Этот чат запрашивали меньше часа назад (#{recent}). Повторять сбор так часто не стоит — подождите."
    jid = await pool.fetchval(
        """INSERT INTO member_jobs(requested_by, chat_ref, mode, days, hash_ids, deadline_at)
           VALUES($1,$2,$3,$4,$5, now() + make_interval(days => $6)) RETURNING id""",
        uid, p["ref"], p["mode"], p["days"], p["hash_ids"], DEADLINE_DAYS)
    return jid, ""


async def fetch_rows(pool, job_id: int) -> list[dict]:
    return [dict(r) for r in await pool.fetch("SELECT * FROM member_rows WHERE job_id=$1", job_id)]


def describe(j) -> str:
    title = html.escape(j["chat_title"] or j["chat_ref"])
    prog = j["progress"] if isinstance(j["progress"], dict) else json.loads(j["progress"] or "{}")
    line = f"#{j['id']} «{title}» · {MODE_RU[j['mode']]} · {STATUS_RU[j['status']]}"
    if j["status"] in ("running", "paused", "pending"):
        total = f" из ~{j['total_hint']}" if j["total_hint"] else ""
        line += f"\n   собрано: {j['collected']}{total}"
        if j["status"] == "paused" and j["next_run_at"]:
            mins = max(0, int((j["next_run_at"] - datetime.now(timezone.utc)).total_seconds() // 60))
            line += f"; следующий заход через ~{mins} мин"
        if prog.get("deep"):
            line += "; список обрезан, добираю поиском по буквам"
    if j["error"] and j["status"] in ("paused", "failed"):
        line += f"\n   {html.escape(j['error'])}"
    return line


def summary_caption(j, rows: list[dict], prog: dict) -> str:
    n = len(rows)
    out = [f"Реестр #{j['id']} «{html.escape(j['chat_title'] or j['chat_ref'])}»: {n} чел."]
    total = j["total_hint"]
    if j["mode"] in ("members", "all") and total and n and prog.get("members_done") and n < 0.95 * total and not prog.get("hidden"):
        out.append(f"Telegram отдал {n} из ~{total}: остальных в этом режиме получить нельзя. Дополнительно: /members {html.escape(j['chat_ref'])} messages 30")
    if prog.get("note") == "hidden":
        out.append("Список участников скрыт админом чата, собраны только авторы сообщений.")
    if prog.get("deadline"):
        out.append("Срок 30 дней вышел — собрано то, что успели.")
    groups = len(set(dup_groups(rows).values()))
    bots, deleted = sum(1 for r in rows if r["is_bot"]), sum(1 for r in rows if r["is_deleted"])
    out.append(f"Групп дублей по имени: {groups}; ботов: {bots}; удалённых аккаунтов: {deleted}.")
    if j["hash_ids"]:
        out.append("id заменены хешами.")
    return "\n".join(out)


def csv_name(j) -> str:
    slug = re.sub(r"[^A-Za-z0-9_-]+", "_", (j["chat_title"] or j["chat_ref"]).strip("@"))[:30].strip("_") or "chat"
    return f"members_{slug}_{datetime.now(timezone.utc).strftime('%Y%m%d')}.csv"


# ---------------------------------------------------------------- команда
async def _own_job(pool, uid: int, jid: int | None, statuses: tuple[str, ...]):
    if jid is not None:
        return await pool.fetchrow("SELECT * FROM member_jobs WHERE id=$1 AND requested_by=$2", jid, uid)
    return await pool.fetchrow("SELECT * FROM member_jobs WHERE requested_by=$1 AND status = ANY($2) ORDER BY id DESC LIMIT 1", uid, list(statuses))


@members_router.message(Command("members"))
async def cmd_members(m: Message, command: CommandObject):
    if not m.from_user or m.from_user.id not in _ST["admins"]:
        return
    if m.chat.type != "private":
        return await m.answer("Эту команду пишите мне в личные сообщения: список участников нельзя показывать в группе.")
    pool, uid = _ST["pool"], m.from_user.id
    p = parse_args(command.args)
    if isinstance(p, str):
        return await m.answer(p)
    cmd = p["cmd"]
    if cmd == "help":
        return await m.answer(USAGE)
    if cmd == "status":
        rows = await pool.fetch("SELECT * FROM member_jobs WHERE requested_by=$1 ORDER BY id DESC LIMIT 5", uid)
        return await m.answer("\n\n".join(describe(dict(r)) for r in rows) if rows else "Задач пока нет.")
    if cmd == "get":
        j = await _own_job(pool, uid, p["id"], ("running", "paused", "pending", "done"))
        if not j:
            return await m.answer("Нет подходящей задачи. Посмотрите /members status.")
        rows = await fetch_rows(pool, j["id"])
        if not rows:
            return await m.answer("Пока ничего не собрано (или данные уже выданы и стёрты).")
        prog = j["progress"] if isinstance(j["progress"], dict) else json.loads(j["progress"] or "{}")
        return await m.answer_document(BufferedInputFile(build_csv(rows, salt=_ST["salt"], hash_ids=j["hash_ids"]), csv_name(j)),
                                       caption="Промежуточный результат. " + summary_caption(dict(j), rows, prog))
    if cmd == "cancel":
        j = await _own_job(pool, uid, p["id"], ("running", "paused", "pending"))
        if not j or j["status"] not in ("pending", "running", "paused"):
            return await m.answer("Нет активной задачи для отмены.")
        await pool.execute("UPDATE member_jobs SET status='cancelled', finished_at=now(), delivered_at=now(), progress='{}' WHERE id=$1", j["id"])
        await pool.execute("DELETE FROM member_rows WHERE job_id=$1", j["id"])
        return await m.answer(f"Задача #{j['id']} отменена, собранные данные стёрты.")
    jid, err = await create_job(pool, uid, p)
    if jid is None:
        return await m.answer(err)
    await m.answer(f"Принято, задача #{jid}: {MODE_RU[p['mode']]}" + (f" за {p['days']} дн." if p["days"] else "") +
                   f". Чат {html.escape(p['ref'])}. Проверю, что вы админ этого чата, и начну малыми порциями. "
                   "Ход — /members status, файл придёт сюда.")


# ---------------------------------------------------------------- доставка результата
async def deliver_one(bot: Bot, pool, j) -> None:
    j = dict(j)
    prog = j["progress"] if isinstance(j["progress"], dict) else json.loads(j["progress"] or "{}")
    uid = j["requested_by"]
    if j["status"] == "failed":
        await bot.send_message(uid, f"Реестр #{j['id']} ({html.escape(j['chat_ref'])}) не собран: {html.escape(j['error'] or 'ошибка')}")
    else:
        rows = await fetch_rows(pool, j["id"])
        if not rows:
            hint = (f"Список участников скрыт админом чата. Соберите авторов сообщений: /members {html.escape(j['chat_ref'])} messages 30"
                    if prog.get("note") == "hidden" else "Никого не найдено.")
            await bot.send_message(uid, f"Реестр #{j['id']} «{html.escape(j['chat_title'] or j['chat_ref'])}»: {hint}")
        else:
            await bot.send_document(uid, BufferedInputFile(build_csv(rows, salt=_ST["salt"], hash_ids=j["hash_ids"]), csv_name(j)),
                                    caption=summary_caption(j, rows, prog))
    await pool.execute("UPDATE member_jobs SET delivered_at=now(), progress='{}' WHERE id=$1", j["id"])
    await pool.execute("DELETE FROM member_rows WHERE job_id=$1", j["id"])


async def members_notifier(bot: Bot) -> None:
    pool = _ST["pool"]
    while True:
        try:
            for j in await pool.fetch("SELECT * FROM member_jobs WHERE delivered_at IS NULL AND status IN ('done','failed') ORDER BY id LIMIT 5"):
                try:
                    await deliver_one(bot, pool, j)
                except TelegramAPIError as e:
                    log.warning("не удалось отправить реестр #%s: %s", j["id"], type(e).__name__)
                    await pool.execute("UPDATE member_jobs SET progress = jsonb_set(progress, '{deliver_attempts}', (coalesce((progress->>'deliver_attempts')::int,0)+1)::text::jsonb) WHERE id=$1", j["id"])
                    if (await pool.fetchval("SELECT coalesce((progress->>'deliver_attempts')::int,0) FROM member_jobs WHERE id=$1", j["id"])) >= 5:
                        await pool.execute("UPDATE member_jobs SET delivered_at=now(), progress='{}' WHERE id=$1", j["id"])
                        await pool.execute("DELETE FROM member_rows WHERE job_id=$1", j["id"])
            # страховка: невыданные данные не лежат дольше 3 дней
            await pool.execute("DELETE FROM member_rows WHERE job_id IN (SELECT id FROM member_jobs WHERE finished_at < now() - interval '3 days')")
        except Exception:  # noqa: BLE001
            log.exception("ошибка доставки реестра")
        await asyncio.sleep(20)
