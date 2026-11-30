"""Бот управления и уведомлений (aiogram 3). Доступ — только для ADMIN_IDS."""
from __future__ import annotations

import asyncio
import csv
import html
import io
import logging
import re

from aiogram import BaseMiddleware, Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError, TelegramRetryAfter
from aiogram.filters import Command, CommandObject
from aiogram.types import BotCommand, BufferedInputFile, CallbackQuery, ErrorEvent, Message
from aiogram.types import InlineKeyboardButton as Btn
from aiogram.types import InlineKeyboardMarkup as Kb

from app.bot.render import (CATEGORIES, VERDICTS, esc, mark_verdict, fmt_date, match_keyboard,
                            render_match, route_text)
from app.bot import members_cmd
from app.bot.routing import TOPIC_TITLES, router_loop
from app.common.config import load_chats_config, load_routes, load_settings
from app.common.db import create_pool, get_setting, migrate, set_setting
from app.common.i18n import I18n
from app.common.logging_setup import setup_logging
from app.filter.engine import FilterEngine

log = logging.getLogger("bot")
router = Router()
_SRC_RE = re.compile(r"^(?:https?://)?(?:t\.me/)?@?([A-Za-z][A-Za-z0-9_]{3,31})/?$")

# глобальное состояние процесса (заполняется в main)
S: dict = {}


class AdminOnly(BaseMiddleware):
    async def __call__(self, handler, event, data):
        user = getattr(event, "from_user", None)
        if not user or user.id not in S["admins"]:
            return None  # молча игнорируем посторонних
        return await handler(event, data)


async def lang_of(uid: int, code: str | None = None) -> str:
    row = await S["pool"].fetchrow("SELECT lang FROM bot_users WHERE user_id=$1", uid)
    if row and row["lang"] in S["i18n"].languages:
        return row["lang"]
    lang = S["i18n"].pick(code) if code else S["cfg"]["defaults"]["default_language"]
    await S["pool"].execute("INSERT INTO bot_users(user_id, lang) VALUES($1,$2) ON CONFLICT DO NOTHING", uid, lang)
    return lang


async def safe_edit_text(c: CallbackQuery, text: str, kb=None) -> None:
    """Правка сообщения без падений: «message is not modified» и прочие отказы Telegram не должны оставлять кнопку «висеть»."""
    try:
        await c.message.edit_text(text, reply_markup=kb)
    except TelegramBadRequest as e:
        if "not modified" not in str(e).lower():
            log.warning("edit_text отклонён: %s", str(e.message)[:100])


async def safe_edit_markup(c: CallbackQuery, kb) -> None:
    try:
        await c.message.edit_reply_markup(reply_markup=kb)
    except TelegramBadRequest as e:
        if "not modified" not in str(e).lower():
            log.warning("edit_reply_markup отклонён: %s", str(e.message)[:100])


def T(lang: str, key: str, /, **kw) -> str:
    return S["i18n"].t(lang, key, **kw)


# ---------------------------------------------------------------- команды
@router.message(Command("start", "help"))
async def cmd_start(m: Message):
    await lang_of(m.from_user.id, m.from_user.language_code)
    lang = await lang_of(m.from_user.id)
    await m.answer(T(lang, "start-text"))


async def settings_view(uid: int):
    lang = await lang_of(uid)
    pool = S["pool"]
    thr = await get_setting(pool, "threshold", S["cfg"]["defaults"]["notify_threshold"])
    on = await get_setting(pool, "notifications", True)
    cats = await get_setting(pool, "categories", CATEGORIES)
    text = T(lang, "settings-title", threshold=thr, notifications=T(lang, "on" if on else "off"), lang=T(lang, "lang-name"))
    rows = [
        [Btn(text=T(lang, "btn-thr-minus"), callback_data="set:thr:-5"), Btn(text=T(lang, "btn-thr-plus"), callback_data="set:thr:5")],
        [Btn(text=T(lang, "btn-toggle-notify", state=T(lang, "on" if on else "off")), callback_data="set:notif")],
    ]
    for c in CATEGORIES:
        rows.append([Btn(text=T(lang, "btn-cat", state="✅" if c in cats else "⬜", name=T(lang, "cat-" + c)), callback_data=f"set:cat:{c}")])
    rows.append([Btn(text=T(lang, "btn-lang"), callback_data="set:lang")])
    return text, Kb(inline_keyboard=rows)


@router.message(Command("settings"))
async def cmd_settings(m: Message):
    text, kb = await settings_view(m.from_user.id)
    await m.answer(text, reply_markup=kb)


@router.callback_query(F.data.startswith("set:"))
async def cb_settings(c: CallbackQuery):
    pool, parts = S["pool"], c.data.split(":")
    if parts[1] == "thr":
        cur = await get_setting(pool, "threshold", S["cfg"]["defaults"]["notify_threshold"])
        await set_setting(pool, "threshold", max(10, min(95, int(cur) + int(parts[2]))))
    elif parts[1] == "notif":
        await set_setting(pool, "notifications", not await get_setting(pool, "notifications", True))
    elif parts[1] == "cat":
        cats = list(await get_setting(pool, "categories", CATEGORIES))
        cats.remove(parts[2]) if parts[2] in cats else cats.append(parts[2])
        await set_setting(pool, "categories", cats)
    elif parts[1] == "lang":
        await c.answer()
        return await safe_edit_text(c, T(await lang_of(c.from_user.id), "lang-choose"), lang_keyboard())
    await c.answer()
    text, kb = await settings_view(c.from_user.id)
    await safe_edit_text(c, text, kb)


def lang_keyboard() -> Kb:
    return Kb(inline_keyboard=[[Btn(text=S["i18n"].t(code, "lang-name"), callback_data=f"lang:{code}")] for code in S["i18n"].languages])


@router.message(Command("lang"))
async def cmd_lang(m: Message):
    await m.answer(T(await lang_of(m.from_user.id), "lang-choose"), reply_markup=lang_keyboard())


@router.callback_query(F.data.startswith("lang:"))
async def cb_lang(c: CallbackQuery):
    code = c.data.split(":")[1]
    if code in S["i18n"].languages:
        await S["pool"].execute("INSERT INTO bot_users(user_id, lang) VALUES($1,$2) ON CONFLICT (user_id) DO UPDATE SET lang=$2", c.from_user.id, code)
    await c.answer(T(code, "lang-set"))
    text, kb = await settings_view(c.from_user.id)
    await safe_edit_text(c, text, kb)


# ---------------------------------------------------------------- источники
async def sources_view(uid: int):
    lang = await lang_of(uid)
    rows = await S["pool"].fetch("SELECT * FROM sources ORDER BY id")
    mx = S["cfg"]["defaults"]["max_sources"]
    if not rows:
        return T(lang, "sources-empty"), None
    lines, kb = [T(lang, "sources-title", count=sum(r["enabled"] for r in rows), max=mx)], []
    for r in rows:
        title = r["title"] or r["ref"]
        note = T(lang, "source-error", error=esc(r["resolve_error"])) if r["resolve_error"] else ""
        state = "✅" if r["enabled"] else "⏸"
        lines.append(T(lang, "source-line", state=state, title=esc(title), note=note))
        kb.append([Btn(text=f"{state} {title[:40]}", callback_data=f"src:{r['id']}")])
    return "\n".join(lines), Kb(inline_keyboard=kb)


@router.message(Command("sources"))
async def cmd_sources(m: Message):
    text, kb = await sources_view(m.from_user.id)
    await m.answer(text, reply_markup=kb)


@router.callback_query(F.data.startswith("src:"))
async def cb_source(c: CallbackQuery):
    await S["pool"].execute("UPDATE sources SET enabled = NOT enabled, updated_at=now() WHERE id=$1", int(c.data.split(":")[1]))
    text, kb = await sources_view(c.from_user.id)
    try:
        await c.message.edit_text(text, reply_markup=kb)
    except TelegramBadRequest:
        pass
    await c.answer(T(await lang_of(c.from_user.id), "source-toggled"))


@router.message(Command("add_source"))
async def cmd_add_source(m: Message, command: CommandObject):
    lang = await lang_of(m.from_user.id)
    arg = (command.args or "").strip()
    if not arg:
        return await m.answer(T(lang, "add-source-usage"))
    mt = _SRC_RE.match(arg)
    ref = mt.group(1) if mt else (arg if re.fullmatch(r"-?\d{6,}", arg) else None)
    if not ref:
        return await m.answer(T(lang, "add-source-bad"))
    cnt = await S["pool"].fetchval("SELECT count(*) FROM sources WHERE enabled")
    if cnt >= S["cfg"]["defaults"]["max_sources"]:
        return await m.answer(T(lang, "add-source-limit", max=S["cfg"]["defaults"]["max_sources"]))
    await S["pool"].execute("INSERT INTO sources(ref, enabled, origin) VALUES($1, TRUE, 'bot') ON CONFLICT (ref) DO UPDATE SET enabled=TRUE", ref)
    await m.answer(T(lang, "add-source-ok"))


# ---------------------------------------------------------------- оценки и статусы
async def _match(mid: int) -> dict | None:
    r = await S["pool"].fetchrow("SELECT * FROM matches WHERE id=$1", mid)
    return dict(r) if r else None


async def _verdict(mid: int, uid: int) -> str | None:
    return await S["pool"].fetchval("SELECT verdict FROM feedback WHERE match_id=$1 AND user_id=$2", mid, uid)


@router.callback_query(F.data.startswith("fb:"))
async def cb_feedback(c: CallbackQuery):
    _, mid, code = c.data.split(":")
    lang = await lang_of(c.from_user.id)
    if code not in VERDICTS:              # старые уведомления с удалённой кнопкой «Дубликат»
        return await c.answer()
    if not await S["pool"].fetchval("SELECT 1 FROM matches WHERE id=$1", int(mid)):
        return await c.answer(T(lang, "no-match"))
    await S["pool"].execute(
        "INSERT INTO feedback(match_id,user_id,verdict) VALUES($1,$2,$3) ON CONFLICT (match_id,user_id) DO UPDATE SET verdict=$3, created_at=now()",
        int(mid), c.from_user.id, VERDICTS[code])
    await c.answer(T(lang, "fb-saved"))   # сначала отвечаем — это снимает «часики» на кнопке
    kb = mark_verdict(c.message.reply_markup, S["i18n"], lang, VERDICTS[code])
    if kb is not None:
        await safe_edit_markup(c, kb)


# ---------------------------------------------------------------- статистика, выгрузка, тест
@router.message(Command("stats"))
async def cmd_stats(m: Message):
    lang = await lang_of(m.from_user.id)
    p = S["pool"]
    q = "SELECT count(*) FILTER (WHERE true) total, count(*) FILTER (WHERE notified_at IS NOT NULL) notified, count(*) FILTER (WHERE status='duplicate') dups " \
        "FROM matches WHERE created_at > now() - interval '7 days'"
    r = await p.fetchrow(q)
    fb = {x["verdict"]: x["n"] for x in await p.fetch("SELECT verdict, count(*) n FROM feedback WHERE created_at > now() - interval '7 days' GROUP BY 1")}
    await m.answer(T(lang, "stats-text", **dict(r), useful=fb.get("useful", 0), irrelevant=fb.get("irrelevant", 0)))


@router.message(Command("diag"))
async def cmd_diag(m: Message):
    lang = await lang_of(m.from_user.id)
    pool, d = S["pool"], S["cfg"]["defaults"]
    import time
    st = await get_setting(pool, "userbot_status", None)
    now = time.time()
    lines = [T(lang, "diag-title")]
    if not st:
        lines.append(T(lang, "diag-userbot-none"))
    else:
        age = int(now - st["ts"])
        lines.append(T(lang, "diag-userbot-ok", sec=age) if age < 180 else T(lang, "diag-userbot-down", min=age // 60))
        lines.append(T(lang, "diag-sources", connected=st["connected"], total=st["total"]))
        lm = st.get("last_msg_ts")
        lines.append(T(lang, "diag-last-msg", min=int((now - lm) // 60)) if lm else T(lang, "diag-last-msg-none"))
        lines.append(T(lang, "diag-counters", seen=st["seen"], stored=st["stored"]))
    thr = int(await get_setting(pool, "threshold", d["notify_threshold"]))
    on = await get_setting(pool, "notifications", True)
    cats = list(await get_setting(pool, "categories", CATEGORIES))
    r = await pool.fetchrow(
        """SELECT count(*) m24,
                  count(*) FILTER (WHERE notified_at IS NULL AND status='new' AND score >= $1 AND category = ANY($2)
                                     AND created_at > now() - make_interval(mins => $3) AND notify_attempts < 3) pending,
                  count(*) FILTER (WHERE notified_at IS NULL AND notify_attempts >= 3) failed
           FROM matches WHERE created_at > now() - interval '24 hours'""", thr, cats, int(d["notify_window_minutes"]))
    lines.append(T(lang, "diag-matches", m24=r["m24"], pending=r["pending"], failed=r["failed"]))
    lines.append(T(lang, "diag-settings", thr=thr, notif=T(lang, "on" if on else "off"), cats=len(cats), allcats=len(CATEGORIES)))
    if S["routes"]["enabled"]:
        q = await pool.fetchrow(
            """SELECT count(*) FILTER (WHERE hub_status='pending') hub_wait,
                      count(*) FILTER (WHERE hub_status IN ('forwarded','copied') AND created_at > now() - interval '24 hours') hub_ok,
                      count(*) FILTER (WHERE hub_status='failed' AND created_at > now() - interval '24 hours') hub_fail,
                      count(*) FILTER (WHERE status='duplicate' AND created_at > now() - interval '24 hours') dups,
                      count(*) FILTER (WHERE hub_status IN ('forwarded','copied') AND routed_at IS NULL) route_wait
               FROM messages""")
        dl = await pool.fetchrow(
            """SELECT count(*) FILTER (WHERE status='sent' AND sent_at > now() - interval '24 hours') ok,
                      count(*) FILTER (WHERE status='pending') wait, count(*) FILTER (WHERE status='failed') fail FROM deliveries""")
        tps = await pool.fetch("SELECT coalesce(topic,'-') t, count(*) n FROM messages WHERE routed_at > now() - interval '24 hours' GROUP BY 1 ORDER BY 2 DESC")
        hub_ok = bool((st or {}).get("hub"))
        lines += ["", "<b>Общий поток</b>",
                  f"Хаб: {'подключён' if hub_ok else 'НЕ подключён (аккаунт юзербота должен состоять в группе)'}; в очереди {q['hub_wait']}, "
                  f"переслано за 24 ч {q['hub_ok']}, ошибок {q['hub_fail']}, дубликатов отброшено {q['dups']}",
                  f"Роутер: ждёт классификации {q['route_wait']}; доставок за 24 ч {dl['ok']}, в очереди {dl['wait']}, ошибок {dl['fail']}",
                  "Темы за 24 ч: " + (", ".join(f"{TOPIC_TITLES.get(r['t'], 'не подошло')} {r['n']}" for r in tps) or "нет данных")]
    await m.answer("\n".join(lines))


@router.message(Command("here"))
async def cmd_here(m: Message):
    """Скрытая служебная команда: показывает id чата и топика (для config/routes.yml). В группе: /here@имя_бота."""
    thread = m.message_thread_id if m.is_topic_message else None
    await m.answer(f"chat_id: <code>{m.chat.id}</code>\nthread_id: <code>{thread if thread else '-'}</code>")


@router.message(Command("export"))
async def cmd_export(m: Message):
    lang = await lang_of(m.from_user.id)
    rows = await S["pool"].fetch(
        """SELECT m.id, m.created_at, m.chat_title, m.link, m.score, m.category, m.direction, array_to_string(m.route,'>') route,
                  m.travel_date, array_to_string(m.rules,',') rules, m.status,
                  (SELECT string_agg(f.verdict, ',') FROM feedback f WHERE f.match_id=m.id) verdict, m.text
           FROM matches m ORDER BY m.id""")
    if not rows:
        return await m.answer(T(lang, "export-empty"))
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(rows[0].keys())
    for r in rows:
        w.writerow(list(r.values()))
    await m.answer_document(BufferedInputFile(buf.getvalue().encode("utf-8-sig"), "matches.csv"), caption=T(lang, "export-caption"))


@router.message(Command("test"))
async def cmd_test(m: Message, command: CommandObject):
    lang = await lang_of(m.from_user.id)
    if not command.args:
        return await m.answer(T(lang, "test-usage"))
    a = S["engine"].analyze(command.args)
    route = " → ".join((a.route_names.get(r, {}).get(lang) or a.route_names.get(r, {}).get("ru") or r) for r in a.route)
    out = T(lang, "test-result", score=a.score, level=a.level, category=T(lang, "cat-" + a.category), route=esc(route or "—"),
            direction=T(lang, "dir-" + a.direction), date=esc(a.date_text or "—"))
    from app.bot.render import reason_line
    out += "\n" + "\n".join(reason_line(S["i18n"], lang, r.to_dict()) for r in a.reasons)
    await m.answer(out)


# ---------------------------------------------------------------- рассылка уведомлений
@router.callback_query()
async def cb_unknown(c: CallbackQuery):
    """Кнопки удалённых функций (например, «Контакт» в старых уведомлениях) — просто снимаем «часики»."""
    await c.answer()


@router.error()
async def on_error(event: ErrorEvent) -> bool:
    log.error("ошибка обработчика: %s: %s", type(event.exception).__name__, str(event.exception)[:200])
    cq = event.update.callback_query
    if cq:
        try:
            await cq.answer()
        except Exception:  # noqa: BLE001
            pass
    return True


_TAG = re.compile(r"<[^>]+>")


async def _deliver(bot: Bot, uid: int, m: dict, lang: str):
    """Отправка с запасными вариантами: Telegram может отклонить кнопку «Профиль»
    (tg://user?id=… при закрытой приватности автора) или HTML-разметку — тогда шлём проще."""
    i18n = S["i18n"]
    text = render_match(i18n, lang, m)
    attempts = [
        ("full", dict(text=text, reply_markup=match_keyboard(i18n, lang, m))),
        ("без кнопки профиля", dict(text=text, reply_markup=match_keyboard(i18n, lang, {**m, "profile_url": None}))),
        ("без разметки", dict(text=html.unescape(_TAG.sub("", text)), parse_mode=None,
                              reply_markup=match_keyboard(i18n, lang, {**m, "profile_url": None}))),
    ]
    last: Exception | None = None
    for name, kwargs in attempts:
        try:
            return await bot.send_message(uid, disable_web_page_preview=True, **kwargs)
        except TelegramBadRequest as e:
            last = e
            log.warning("Telegram отклонил уведомление (%s): %s", name, str(e.message)[:120])
    raise last  # type: ignore[misc]


async def send_match(bot: Bot, m: dict) -> bool:
    delivered = False
    for uid in S["admins"]:
        lang = await lang_of(uid)
        for attempt in range(3):
            try:
                msg = await _deliver(bot, uid, m, lang)
                await S["pool"].execute("INSERT INTO notifications(match_id,user_id,tg_message_id) VALUES($1,$2,$3)", m["id"], uid, msg.message_id)
                delivered = True
                break
            except TelegramRetryAfter as e:
                await asyncio.sleep(e.retry_after + 1)
            except TelegramForbiddenError:
                log.warning("пользователь %s заблокировал бота или не начал диалог (/start)", uid)
                delivered = True
                break
            except Exception as e:  # noqa: BLE001
                log.warning("не удалось отправить уведомление match=%s: %s %s", m.get("id"), type(e).__name__, str(getattr(e, "message", e))[:120])
                await asyncio.sleep(2)
        await asyncio.sleep(0.4)
    return delivered


async def notifier(bot: Bot) -> None:
    pool, d = S["pool"], S["cfg"]["defaults"]
    while True:
        try:
            if await get_setting(pool, "notifications", True):
                thr = await get_setting(pool, "threshold", d["notify_threshold"])
                cats = await get_setting(pool, "categories", CATEGORIES)
                rows = await pool.fetch(
                    """UPDATE matches SET notified_at=now(), notify_attempts=notify_attempts+1
                       WHERE id IN (SELECT id FROM matches
                                    WHERE notified_at IS NULL AND status='new' AND score >= $1 AND category = ANY($2)
                                      AND created_at > now() - make_interval(mins => $3) AND notify_attempts < 3
                                    ORDER BY id LIMIT 10 FOR UPDATE SKIP LOCKED)
                       RETURNING *""", int(thr), list(cats), int(d["notify_window_minutes"]))
                for r in rows:
                    try:
                        ok = await send_match(bot, dict(r))
                    except Exception:  # noqa: BLE001  — одно сообщение не должно ронять остальные
                        log.exception("ошибка подготовки уведомления match=%s", r["id"])
                        ok = False
                    if not ok:
                        await pool.execute("UPDATE matches SET notified_at=NULL WHERE id=$1", r["id"])
        except Exception:  # noqa: BLE001
            log.exception("ошибка цикла уведомлений")
        await asyncio.sleep(3)


async def set_commands(bot: Bot) -> None:
    names = ["start", "settings", "sources", "add_source", "stats", "diag", "export", "test", "lang"]
    for code in S["i18n"].languages:
        cmds = [BotCommand(command=n, description=S["i18n"].t(code, f"cmd-{n}-desc")) for n in names]
        await bot.set_my_commands(cmds, language_code=code)
    await bot.set_my_commands([BotCommand(command=n, description=S["i18n"].t(S["i18n"].default, f"cmd-{n}-desc")) for n in names])


async def main() -> None:
    s = load_settings(need_bot=True)
    setup_logging(s.log_level)
    S["cfg"] = load_chats_config(s.config_path)
    S["i18n"] = I18n(s.locales_dir, S["cfg"]["defaults"]["default_language"])
    S["engine"] = FilterEngine.from_dir(s.rules_dir)
    S["routes"] = load_routes(s.routes_path)
    S["admins"] = set(s.admin_ids)
    S["pool"] = await create_pool(s.database_url)
    await migrate(S["pool"], s.migrations_dir)
    bot = Bot(s.bot_token, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    dp = Dispatcher()
    dp.message.middleware(AdminOnly())
    dp.callback_query.middleware(AdminOnly())
    members_cmd.setup(S["pool"], S["admins"], s.hash_salt)      # реестр участников (/members)
    dp.include_router(members_cmd.members_router)
    dp.include_router(router)
    await set_commands(bot)
    task = asyncio.create_task(notifier(bot))
    rtask = asyncio.create_task(router_loop(bot, S["pool"], S["routes"], s.rules_dir)) if S["routes"]["enabled"] else None
    mtask = asyncio.create_task(members_cmd.members_notifier(bot))
    try:
        await dp.start_polling(bot)
    finally:
        task.cancel()
        if rtask:
            rtask.cancel()
        mtask.cancel()


if __name__ == "__main__":
    asyncio.run(main())
