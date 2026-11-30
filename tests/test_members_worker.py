"""Воркер реестра участников на заглушках Telegram и хранилища (Telegram в тестах недоступен)."""
import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from telethon.errors import FloodWaitError
from telethon.tl.functions.channels import GetFullChannelRequest, GetParticipantsRequest
from telethon.tl.types import (Channel, ChannelParticipant, ChannelParticipantAdmin, ChannelParticipantCreator,
                               ChannelParticipantsAdmins, ChannelParticipantsSearch, ChatAdminRights, ChatPhotoEmpty, User)

from app.userbot import members as M
from app.userbot.members import MembersWorker

NOW = datetime(2026, 11, 20, 12, 0, tzinfo=timezone.utc)
ENTITY = Channel(id=1000, title="Тест", photo=ChatPhotoEmpty(), date=NOW)
ADMIN_RIGHTS = ChatAdminRights()


def users(n, start=1):
    return [User(id=start + i, first_name=f"Имя{start + i}", last_name="Фамилия", username=f"u{start + i}") for i in range(n)]


class FakeMsg:
    def __init__(self, mid, sender, date):
        self.id, self.sender, self.date = mid, sender, date


class FakeClient:
    def __init__(self, members, *, total=None, hidden=False, me_admin=False, admins=(7,), trunc=None, msgs=(), flood_on=None):
        self.members = members                     # [(User, role)] role: member|admin|owner
        self.total = total if total is not None else len(members)
        self.hidden, self.me_admin, self.admin_ids, self.trunc = hidden, me_admin, set(admins), trunc
        self.msgs, self.flood_on, self.calls = list(msgs), flood_on, 0

    async def get_entity(self, ref):
        return ENTITY

    async def get_participants(self, entity, filter=None):
        assert isinstance(filter, ChannelParticipantsAdmins)
        return [User(id=i) for i in self.admin_ids]

    async def get_permissions(self, entity, who):
        return SimpleNamespace(is_admin=self.me_admin, is_creator=False)

    def _part(self, u, role):
        if role == "owner":
            return ChannelParticipantCreator(u.id, ADMIN_RIGHTS)
        if role == "admin":
            return ChannelParticipantAdmin(u.id, 1, NOW, ADMIN_RIGHTS)
        return ChannelParticipant(u.id, NOW)

    async def __call__(self, req):
        if isinstance(req, GetFullChannelRequest):
            return SimpleNamespace(full_chat=SimpleNamespace(participants_count=self.total, participants_hidden=self.hidden))
        assert isinstance(req, GetParticipantsRequest) and isinstance(req.filter, ChannelParticipantsSearch)
        self.calls += 1
        if self.flood_on and self.calls == self.flood_on:
            raise FloodWaitError(request=None, capture=60)
        q = req.filter.q.lower()
        pool = self.members[: self.trunc] if (q == "" and self.trunc) else self.members
        if q:
            pool = [(u, r) for u, r in self.members if q in (u.first_name or "").lower() or q in (u.username or "")]
        page = pool[req.offset: req.offset + req.limit]
        return SimpleNamespace(participants=[self._part(u, r) for u, r in page], users=[u for u, _ in page])

    async def get_messages(self, entity, limit=100, offset_id=0):
        older = [m for m in self.msgs if not offset_id or m.id < offset_id]
        return sorted(older, key=lambda m: -m.id)[:limit]


class MemStore:
    def __init__(self, job):
        self.job, self.rows = job, {}

    async def requeue_running(self): ...
    async def claim(self): return self.job if self.job["status"] in ("pending", "paused") else None
    async def status_of(self, jid): return self.job["status"]
    async def count(self, jid): return len(self.rows)

    async def save(self, jid, **f):
        if self.job["status"] == "cancelled":
            return
        if f.pop("finished", False):
            self.job["finished_at"] = NOW
        self.job.update(f)

    async def upsert_users(self, jid, rows):
        for r in rows:
            o = self.rows.setdefault(r["user_id"], {"msg_count": 0, "in_members": False, "in_authors": False, "last_msg_at": None})
            for k in ("username", "first_name", "last_name", "role", "joined_at"):
                o[k] = r.get(k) or o.get(k)
            o["in_members"] |= bool(r.get("in_members"))
            o["in_authors"] |= bool(r.get("in_authors"))
            o["msg_count"] += r.get("msg_count") or 0
            if r.get("last_msg_at"):
                o["last_msg_at"] = max(filter(None, [o["last_msg_at"], r["last_msg_at"]]))


def job(mode="members", days=None, **kw):
    return {"id": 1, "requested_by": 7, "chat_ref": "@chat", "mode": mode, "days": days, "status": "pending", "progress": {},
            "deadline_at": NOW + timedelta(days=30), "next_run_at": NOW, "total_hint": None, "collected": 0, "error": None, **kw}


async def run(client, j, *, rounds=1):
    store, clock = MemStore(j), [NOW]

    async def nosleep(_):
        return None
    w = MembersWorker(client, store, sleep=nosleep, now=lambda: clock[0], rng=lambda a, b: 0)
    for _ in range(rounds):
        cur = await store.claim()
        if cur is None:
            break
        store.job["progress"] = dict(store.job.get("progress") or {})
        await w.run_job(store.job)
        clock[0] = max(clock[0], store.job.get("next_run_at") or clock[0]) + timedelta(seconds=1)
    return store


def test_open_list_is_paged_with_roles():
    mem = [(u, "owner" if u.id == 1 else "admin" if u.id == 2 else "member") for u in users(450)]
    st = asyncio.run(run(FakeClient(mem), job()))
    assert st.job["status"] == "done" and len(st.rows) == 450
    assert st.rows[1]["role"] == "владелец" and st.rows[2]["role"] == "админ" and st.rows[3]["role"] == "участник"
    assert st.job["total_hint"] == 450 and st.job["chat_title"] == "Тест"


def test_requester_does_not_need_to_be_chat_admin():
    # Админство пользователя в целевом чате не требуется: доступ к команде
    # ограничивается ADMIN_IDS на стороне бота.
    st = asyncio.run(run(FakeClient([(u, "member") for u in users(5)], admins=(99,)), job()))
    assert st.job["status"] == "done" and len(st.rows) == 5
    assert st.job["error"] is None


def test_hidden_list_note_and_all_mode_falls_back_to_messages():
    mem = [(u, "member") for u in users(10)]
    msgs = [FakeMsg(i, users(1, start=3)[0], NOW - timedelta(days=1, minutes=i)) for i in range(1, 6)]
    st = asyncio.run(run(FakeClient(mem, hidden=True, msgs=msgs), job("all", 30)))
    assert st.job["progress"]["note"] == "hidden" and st.job["status"] == "done"
    assert set(st.rows) == {3} and st.rows[3]["msg_count"] == 5 and st.rows[3]["in_authors"] and not st.rows[3]["in_members"]


def test_truncated_list_is_completed_by_letter_search():
    mem = [(u, "member") for u in users(300)]
    cl = FakeClient(mem, trunc=200)                              # Telegram отдал только 200 из 300
    st = asyncio.run(run(cl, job(), rounds=6))
    assert st.job["status"] == "done" and len(st.rows) == 300 and st.job["progress"]["deep"]


def test_messages_mode_stops_at_period_and_counts():
    a, b = users(2)
    msgs = [FakeMsg(100 - i, a if i % 2 else b, NOW - timedelta(days=i, minutes=1)) for i in range(40)]   # 40 дней истории
    st = asyncio.run(run(FakeClient([], msgs=msgs), job("messages", 10)))
    assert st.job["status"] == "done"
    assert st.rows[a.id]["msg_count"] + st.rows[b.id]["msg_count"] == 10          # только последние 10 дней
    assert all(r["in_authors"] for r in st.rows.values())


def test_floodwait_pauses_then_resumes_without_duplicates():
    mem = [(u, "member") for u in users(450)]
    cl = FakeClient(mem, flood_on=2)
    st = asyncio.run(run(cl, job(), rounds=1))
    assert st.job["status"] == "paused" and "FloodWait" in st.job["error"] and st.job["next_run_at"] > NOW + timedelta(seconds=60)
    st2 = asyncio.run(_resume(cl, st))
    assert st2.job["status"] == "done" and len(st2.rows) == 450


async def _resume(client, st):
    async def nosleep(_):
        return None
    w = MembersWorker(client, st, sleep=nosleep, now=lambda: NOW + timedelta(hours=1), rng=lambda a, b: 0)
    await w.run_job(st.job)
    return st


def test_slice_limit_pauses_and_continues(monkeypatch):
    monkeypatch.setattr(M, "SLICE_REQUESTS", 3)
    mem = [(u, "member") for u in users(1000)]                   # 5 страниц по 200 + запрос метаданных
    st = asyncio.run(run(FakeClient(mem), job(), rounds=5))
    assert st.job["status"] == "done" and len(st.rows) == 1000


def test_daily_limit_defers_to_next_day(monkeypatch):
    monkeypatch.setattr(M, "DAILY_REQUESTS", 0)
    st = asyncio.run(run(FakeClient([(u, "member") for u in users(5)]), job()))
    assert st.job["status"] == "paused" and st.job["next_run_at"].day == 21 and not st.rows


def test_deadline_gives_partial_result():
    j = job(deadline_at=NOW - timedelta(days=1))
    st = asyncio.run(run(FakeClient([(u, "member") for u in users(5)]), j))
    assert st.job["status"] == "done" and st.job["progress"]["deadline"]


def test_cancelled_job_is_not_resurrected():
    mem = [(u, "member") for u in users(450)]
    st = MemStore(job(status="cancelled"))
    w = MembersWorker(FakeClient(mem), st, sleep=lambda _: asyncio.sleep(0), now=lambda: NOW, rng=lambda a, b: 0)
    asyncio.run(w.run_job(st.job))
    assert st.job["status"] == "cancelled"
