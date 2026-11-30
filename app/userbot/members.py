"""Сбор реестра участников чата по запросу админа (/members). Работает в юзерботе, малыми порциями.

Режимы: members (список участников), messages (авторы сообщений за N дней — работает и когда список скрыт),
all (оба, с объединением). Осторожность к аккаунту: пауза между запросами, лимит запросов за заход и в сутки,
FloodWait -> пауза и продолжение с того же места (прогресс хранится в БД и переживает перезапуск).
"""
from __future__ import annotations

import asyncio
import logging
import random
from datetime import datetime, timedelta, timezone

from telethon import utils
from telethon.errors import (ChannelPrivateError, ChatAdminRequiredError, FloodWaitError, UsernameInvalidError,
                             UsernameNotOccupiedError)
from telethon.tl.functions.channels import GetFullChannelRequest, GetParticipantsRequest
from telethon.tl.types import (Channel, ChannelParticipantAdmin, ChannelParticipantCreator, ChannelParticipantsAdmins,
                               ChannelParticipantsSearch, ChatParticipantAdmin, ChatParticipantCreator, User)

log = logging.getLogger("userbot.members")

PAGE = 200                      # участников за один запрос (максимум Telegram)
MSG_PAGE = 100                  # сообщений за один запрос
PAUSE = (1.5, 3.5)              # случайная пауза между запросами, секунд
SLICE_REQUESTS = 60             # запросов за один заход
SLICE_PAUSE = 120               # пауза между заходами, секунд
DAILY_REQUESTS = 600            # запросов в сутки на все задачи реестра
DEEP_QUERIES = list("abcdefghijklmnopqrstuvwxyz0123456789абвгдежзийклмнопрстуфхцчшщэюя")
DEEP_THRESHOLD = 0.95           # если получено меньше этой доли от заявленного — добираем поиском по буквам
MAX_ERRORS = 5


class UserError(Exception):
    """Понятная причина отказа — уходит админу как есть."""


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


# ---------------------------------------------------------------- хранилище (PostgreSQL)
class PgStore:
    def __init__(self, pool):
        self.pool = pool

    async def requeue_running(self) -> None:
        await self.pool.execute("UPDATE member_jobs SET status='paused', next_run_at=now() WHERE status='running'")

    async def claim(self) -> dict | None:
        row = await self.pool.fetchrow(
            """UPDATE member_jobs SET status='running' WHERE id = (
                   SELECT id FROM member_jobs WHERE status IN ('pending','paused') AND next_run_at <= now()
                   ORDER BY id LIMIT 1 FOR UPDATE SKIP LOCKED) RETURNING *""")
        return dict(row) if row else None

    async def status_of(self, job_id: int) -> str | None:
        return await self.pool.fetchval("SELECT status FROM member_jobs WHERE id=$1", job_id)

    async def save(self, job_id: int, **f) -> None:
        if f.pop("finished", False):
            f["finished_at"] = _utcnow()
        if not f:
            return
        cols = list(f)
        sets = ", ".join(f"{c}=${i + 2}" for i, c in enumerate(cols))
        await self.pool.execute(f"UPDATE member_jobs SET {sets} WHERE id=$1 AND status <> 'cancelled'", job_id, *[f[c] for c in cols])

    async def upsert_users(self, job_id: int, rows: list[dict]) -> None:
        if not rows:
            return
        await self.pool.executemany(
            """INSERT INTO member_rows (job_id,user_id,username,first_name,last_name,role,is_bot,is_deleted,joined_at,
                                        in_members,in_authors,msg_count,last_msg_at)
               VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12,$13)
               ON CONFLICT (job_id,user_id) DO UPDATE SET
                   username = COALESCE(EXCLUDED.username, member_rows.username),
                   first_name = COALESCE(EXCLUDED.first_name, member_rows.first_name),
                   last_name = COALESCE(EXCLUDED.last_name, member_rows.last_name),
                   role = COALESCE(EXCLUDED.role, member_rows.role),
                   is_bot = member_rows.is_bot OR EXCLUDED.is_bot,
                   is_deleted = member_rows.is_deleted OR EXCLUDED.is_deleted,
                   joined_at = COALESCE(EXCLUDED.joined_at, member_rows.joined_at),
                   in_members = member_rows.in_members OR EXCLUDED.in_members,
                   in_authors = member_rows.in_authors OR EXCLUDED.in_authors,
                   msg_count = member_rows.msg_count + EXCLUDED.msg_count,
                   last_msg_at = GREATEST(member_rows.last_msg_at, EXCLUDED.last_msg_at)""",
            [(job_id, r["user_id"], r.get("username"), r.get("first_name"), r.get("last_name"), r.get("role"),
              bool(r.get("is_bot")), bool(r.get("is_deleted")), r.get("joined_at"), bool(r.get("in_members")),
              bool(r.get("in_authors")), int(r.get("msg_count") or 0), r.get("last_msg_at")) for r in rows])

    async def count(self, job_id: int) -> int:
        return await self.pool.fetchval("SELECT count(*) FROM member_rows WHERE job_id=$1", job_id)


# ---------------------------------------------------------------- вспомогательное
def user_row(u, *, role: str | None = None, joined_at=None, in_members=False, in_authors=False, msg_count=0, last_msg_at=None) -> dict:
    return {"user_id": u.id, "username": getattr(u, "username", None), "first_name": getattr(u, "first_name", None),
            "last_name": getattr(u, "last_name", None), "role": role, "is_bot": bool(getattr(u, "bot", False)),
            "is_deleted": bool(getattr(u, "deleted", False)), "joined_at": joined_at, "in_members": in_members,
            "in_authors": in_authors, "msg_count": msg_count, "last_msg_at": last_msg_at}


def role_of(participant) -> str:
    if isinstance(participant, (ChannelParticipantCreator, ChatParticipantCreator)):
        return "владелец"
    if isinstance(participant, (ChannelParticipantAdmin, ChatParticipantAdmin)):
        return "админ"
    return "участник"


class Budget:
    def __init__(self, n: int):
        self.left = max(n, 0)

    def use(self) -> None:
        self.left -= 1

    @property
    def exhausted(self) -> bool:
        return self.left <= 0


class Paused(Exception):
    """Заход закончен (исчерпан лимит запросов) — продолжим позже с того же места."""


# ---------------------------------------------------------------- воркер
class MembersWorker:
    def __init__(self, client, store, *, sleep=asyncio.sleep, now=_utcnow, rng=random.uniform):
        self.client, self.store, self._sleep, self._now, self._rng = client, store, sleep, now, rng

    async def run(self) -> None:
        await self.store.requeue_running()
        while True:
            try:
                job = await self.store.claim()
                if job is None:
                    await self._sleep(15)
                    continue
                await self.run_job(job)
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001
                log.exception("ошибка цикла реестра участников")
                await self._sleep(30)

    # ---- одна задача (один заход)
    async def run_job(self, job: dict) -> None:
        jid, cur = job["id"], dict(job.get("progress") or {})
        budget, start, base = Budget(0), 0, 0

        def snap() -> dict:                       # учесть потраченные запросы в суточном счётчике перед сохранением
            cur["req_today"] = base + (start - budget.left)
            return cur

        try:
            if self._now() > job["deadline_at"]:
                cur["partial"] = cur["deadline"] = True
                return await self._finish(jid, cur)
            day = self._now().strftime("%Y-%m-%d")
            if cur.get("day") != day:
                cur["day"], cur["req_today"] = day, 0
            base = cur["req_today"]
            budget = Budget(min(SLICE_REQUESTS, DAILY_REQUESTS - base))
            start = budget.left
            if budget.exhausted:
                nxt = (self._now() + timedelta(days=1)).replace(hour=0, minute=5, second=0, microsecond=0)
                return await self.store.save(jid, status="paused", next_run_at=nxt, progress=cur)
            entity = await self._resolve(job["chat_ref"])
            if not cur.get("checked"):
                await self._check_requester(entity, job["requested_by"])
                cur["checked"] = True
                await self.store.save(jid, chat_id=utils.get_peer_id(entity), chat_title=getattr(entity, "title", None) or job["chat_ref"])
            phases = {"members": ["members"], "messages": ["messages"], "all": ["members", "messages"]}[job["mode"]]
            for ph in phases:
                if cur.get(f"{ph}_done"):
                    continue
                if not await (self._members_phase if ph == "members" else self._messages_phase)(entity, job, cur, budget):
                    await self.store.save(jid, status="paused", next_run_at=self._now() + timedelta(seconds=SLICE_PAUSE),
                                          progress=snap(), collected=await self.store.count(jid))
                    return
                cur[f"{ph}_done"] = True
            await self._finish(jid, snap())
        except Paused:                            # отмена посреди захода: статус не трогаем (cancelled защищён в save)
            return
        except FloodWaitError as e:
            log.warning("реестр #%s: FloodWait %ss — пауза", jid, e.seconds)
            await self.store.save(jid, status="paused", next_run_at=self._now() + timedelta(seconds=int(e.seconds) + 30),
                                  progress=snap(), error=f"FloodWait {e.seconds} с — продолжу автоматически")
        except UserError as e:
            await self.store.save(jid, status="failed", error=str(e), finished=True)
        except (ChatAdminRequiredError, ChannelPrivateError) as e:
            msg = ("Telegram не отдаёт список: нужны права админа в чате" if isinstance(e, ChatAdminRequiredError)
                   else "аккаунт парсера не состоит в этом чате или чат приватный")
            await self.store.save(jid, status="failed", error=msg, finished=True)
        except (UsernameNotOccupiedError, UsernameInvalidError):
            await self.store.save(jid, status="failed", error="чат с таким именем не найден", finished=True)
        except Exception as e:  # noqa: BLE001
            cur["errors"] = cur.get("errors", 0) + 1
            log.exception("реестр #%s: ошибка %s", jid, type(e).__name__)
            if cur["errors"] >= MAX_ERRORS:
                await self.store.save(jid, status="failed", error=f"ошибка {type(e).__name__}", progress=snap(), finished=True)
            else:
                await self.store.save(jid, status="paused", next_run_at=self._now() + timedelta(minutes=10), progress=snap(),
                                      error=f"ошибка {type(e).__name__}, повторю")

    async def _finish(self, jid: int, cur: dict) -> None:
        n = await self.store.count(jid)
        await self.store.save(jid, status="done", progress=cur, collected=n, error=None, finished=True)

    # ---- чат и права
    async def _resolve(self, ref: str):
        if ref.startswith("@"):
            return await self.client.get_entity(ref[1:])
        num = int(ref)
        try:
            return await self.client.get_entity(num)
        except ValueError:
            async for d in self.client.iter_dialogs():
                if utils.get_peer_id(d.entity) == num or d.entity.id == abs(num):
                    return d.entity
        raise UserError("чат не найден среди диалогов аккаунта парсера (аккаунт должен состоять в чате)")

    async def _check_requester(self, entity, requester_id: int) -> None:
        """Реестр выдаём только админам/владельцу этого чата. Список админов Telegram отдаёт всегда."""
        if isinstance(entity, Channel):
            admins = await self.client.get_participants(entity, filter=ChannelParticipantsAdmins())
            ids = {u.id for u in admins}
        else:
            users = await self.client.get_participants(entity)
            ids = {u.id for u in users if isinstance(getattr(u, "participant", None), (ChatParticipantAdmin, ChatParticipantCreator))}
        if requester_id not in ids:
            raise UserError("вы не админ этого чата (или не видны среди его админов) — реестр выдаётся только админам")

    async def _pause(self) -> None:
        await self._sleep(self._rng(*PAUSE))

    async def _cancelled(self, jid: int) -> bool:
        return await self.store.status_of(jid) == "cancelled"

    # ---- фаза 1: список участников
    async def _members_phase(self, entity, job: dict, cur: dict, budget: Budget) -> bool:
        jid = job["id"]
        if not isinstance(entity, Channel):                       # обычная группа: список приходит целиком
            users = await self.client.get_participants(entity)
            budget.use()
            await self.store.upsert_users(jid, [user_row(u, role=role_of(getattr(u, "participant", None)), in_members=True)
                                               for u in users if isinstance(u, User)])
            cur["total"] = len(users)
            return True
        if "total" not in cur:
            full = await self.client(GetFullChannelRequest(entity))
            budget.use()
            cur["total"] = getattr(full.full_chat, "participants_count", None) or 0
            cur["hidden"] = bool(getattr(full.full_chat, "participants_hidden", False))
            me = await self.client.get_permissions(entity, "me")
            cur["me_admin"] = bool(getattr(me, "is_admin", False) or getattr(me, "is_creator", False))
            await self.store.save(jid, total_hint=cur["total"])
        if cur["hidden"] and not cur["me_admin"]:
            cur["note"] = "hidden"                                 # админ скрыл список — это не обходим
            return True
        st = cur.setdefault("members", {"qi": -1, "offset": 0})
        while True:
            if await self._cancelled(jid):
                raise Paused
            if budget.exhausted:
                return False
            q = "" if st["qi"] < 0 else DEEP_QUERIES[st["qi"]]
            res = await self.client(GetParticipantsRequest(entity, ChannelParticipantsSearch(q), st["offset"], PAGE, 0))
            budget.use()
            users = {u.id: u for u in res.users}
            rows = []
            for p in res.participants:
                u = users.get(getattr(p, "user_id", None))
                if isinstance(u, User):
                    rows.append(user_row(u, role=role_of(p), joined_at=getattr(p, "date", None), in_members=True))
            await self.store.upsert_users(jid, rows)
            st["offset"] += len(res.participants)
            if len(res.participants) < PAGE:                       # запрос исчерпан
                if st["qi"] < 0:
                    have = await self.store.count(jid)
                    if cur["total"] and have < DEEP_THRESHOLD * cur["total"]:
                        st["qi"], st["offset"] = 0, 0              # список обрезан — добираем поиском по буквам
                        cur["deep"] = True
                    else:
                        return True
                elif st["qi"] + 1 < len(DEEP_QUERIES):
                    st["qi"], st["offset"] = st["qi"] + 1, 0
                else:
                    cur["partial"] = True
                    return True
            await self._pause()

    # ---- фаза 2: авторы сообщений
    async def _messages_phase(self, entity, job: dict, cur: dict, budget: Budget) -> bool:
        jid = job["id"]
        days = int(job.get("days") or 30)
        st = cur.setdefault("messages", {"offset_id": 0, "since": (self._now() - timedelta(days=days)).isoformat(), "msgs": 0})
        since = datetime.fromisoformat(st["since"])
        while True:
            if await self._cancelled(jid):
                raise Paused
            if budget.exhausted:
                return False
            msgs = await self.client.get_messages(entity, limit=MSG_PAGE, offset_id=st["offset_id"])
            budget.use()
            if not msgs:
                return True
            agg: dict[int, dict] = {}
            stop = False
            for m in msgs:
                if m.date < since:
                    stop = True
                    break
                sender = getattr(m, "sender", None)
                if not isinstance(sender, User):                   # посты от имени канала / анонимные админы
                    continue
                a = agg.get(sender.id)
                if a is None:
                    a = agg[sender.id] = user_row(sender, in_authors=True)
                a["msg_count"] += 1
                if a["last_msg_at"] is None or m.date > a["last_msg_at"]:
                    a["last_msg_at"] = m.date
            await self.store.upsert_users(jid, list(agg.values()))
            st["msgs"] += sum(a["msg_count"] for a in agg.values())
            st["offset_id"] = msgs[-1].id
            if stop or len(msgs) < MSG_PAGE:
                return True
            await self._pause()
