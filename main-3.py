import asyncio
import html
import logging
import os
import re
from datetime import datetime

import asyncpg
from aiogram import BaseMiddleware, Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.filters import Command, CommandObject, CommandStart, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    Message,
    ReplyKeyboardMarkup,
)
from aiogram.utils.keyboard import InlineKeyboardBuilder

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("bot")

BOT_TOKEN = os.getenv("BOT_TOKEN", "")
ADMIN_ID = int(os.getenv("ADMIN_ID", "0"))
DATABASE_URL = os.getenv("DATABASE_URL", "")

bot = Bot(BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
dp = Dispatcher(storage=MemoryStorage())
db = None

DEFAULTS = {
    "ref_reward": "1",      # сколько звёзд за приглашённого друга
    "min_subs": "3",        # сколько заданий должен выполнить друг, чтобы реф засчитался
    "min_withdraw": "50",   # минимум для вывода
}

SCHEMA = """
CREATE TABLE IF NOT EXISTS users(
    id BIGINT PRIMARY KEY, username TEXT, full_name TEXT,
    balance DOUBLE PRECISION DEFAULT 0, referrer_id BIGINT, ref_paid INTEGER DEFAULT 0,
    created TEXT);
CREATE TABLE IF NOT EXISTS tasks(
    id SERIAL PRIMARY KEY, chat_id BIGINT, title TEXT, link TEXT,
    reward DOUBLE PRECISION, limit_count INTEGER DEFAULT 0, done_count INTEGER DEFAULT 0,
    active INTEGER DEFAULT 1);
CREATE TABLE IF NOT EXISTS completions(
    user_id BIGINT, task_id INTEGER, PRIMARY KEY(user_id, task_id));
CREATE TABLE IF NOT EXISTS withdrawals(
    id SERIAL PRIMARY KEY, user_id BIGINT, amount DOUBLE PRECISION,
    status TEXT DEFAULT 'pending', created TEXT);
CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS required_channels(
    id SERIAL PRIMARY KEY, chat_id BIGINT, title TEXT, link TEXT);
"""


# ------------------------------------- запасная база SQLite (если нет DATABASE_URL)
class SqliteDB:
    def __init__(self, path: str):
        self.path = path
        self.conn = None

    async def connect(self, schema: str):
        import aiosqlite

        folder = os.path.dirname(self.path)
        if folder:
            os.makedirs(folder, exist_ok=True)
        self.conn = await aiosqlite.connect(self.path)
        self.conn.row_factory = aiosqlite.Row
        await self.conn.executescript(
            schema.replace("SERIAL PRIMARY KEY", "INTEGER PRIMARY KEY AUTOINCREMENT")
        )
        await self.conn.commit()

    async def fetchrow(self, sql, *args):
        cur = await self.conn.execute(sql, args)
        row = await cur.fetchone()
        await cur.close()
        await self.conn.commit()
        return row

    async def fetch(self, sql, *args):
        cur = await self.conn.execute(sql, args)
        rows = await cur.fetchall()
        await cur.close()
        return rows

    async def execute(self, sql, *args):
        cur = await self.conn.execute(sql, args)
        await self.conn.commit()
        verb = sql.strip().split()[0].upper()
        return f"{verb} 0 {cur.rowcount}"


# ---------------------------------------------------------------- helpers
def esc(s) -> str:
    return html.escape(str(s or ""))


def n(x) -> str:
    return f"{round(float(x), 2):g}"


def parse_num(t: str):
    try:
        v = float(t.replace(",", ".").strip())
        return v if v >= 0 else None
    except Exception:
        return None


def _q(sql: str) -> str:
    if not DATABASE_URL:
        return sql
    i = 0

    def r(_):
        nonlocal i
        i += 1
        return f"${i}"

    return re.sub(r"\?", r, sql)


async def fetchone(sql, args=()):
    return await db.fetchrow(_q(sql), *args)


async def fetchall(sql, args=()):
    return await db.fetch(_q(sql), *args)


async def execute(sql, args=()):
    return await db.execute(_q(sql), *args)


async def get_setting(key: str) -> float:
    row = await fetchone("SELECT value FROM settings WHERE key=?", (key,))
    return float(row["value"]) if row else float(DEFAULTS[key])


async def set_setting(key: str, value: float):
    await execute(
        "INSERT INTO settings(key,value) VALUES(?,?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (key, str(value)),
    )


def user_link(u) -> str:
    uname = f" @{u['username']}" if u["username"] else ""
    return f'<a href="tg://user?id={u["id"]}">{esc(u["full_name"])}</a>{uname}'


MENU = ReplyKeyboardMarkup(
    keyboard=[
        [KeyboardButton(text="⭐ Заработать звёзды")],
        [KeyboardButton(text="👥 Пригласить друзей"), KeyboardButton(text="💰 Баланс")],
        [KeyboardButton(text="💸 Вывод")],
    ],
    resize_keyboard=True,
)


# ----------------------------------------------- логирование ВСЕХ сообщений админу
class LogToAdmin(BaseMiddleware):
    async def __call__(self, handler, event: Message, data):
        u = event.from_user
        if u and u.id != ADMIN_ID and ADMIN_ID:
            try:
                uname = f"@{u.username}" if u.username else "без username"
                header = (
                    f"📩 <b>{esc(u.full_name)}</b> ({uname})\n"
                    f"ID: <code>{u.id}</code>"
                )
                if event.text:
                    await bot.send_message(ADMIN_ID, f"{header}\n\n💬 {esc(event.text)}")
                else:
                    await bot.send_message(ADMIN_ID, f"{header}\n\n📎 (не текст, копия ниже)")
                    await event.copy_to(ADMIN_ID)
            except Exception as e:
                log.warning("log to admin failed: %s", e)
        return await handler(event, data)


dp.message.outer_middleware(LogToAdmin())


# ----------------------------------------------- обязательная подписка при старте
WELCOME = (
    "👋 Добро пожаловать!\n\n"
    "⭐ Выполняй задания (подписки на каналы) и получай звёзды\n"
    "👥 Приглашай друзей и получай бонус\n"
    "💸 Выводи заработанное"
)


async def not_subscribed(uid: int):
    chans = await fetchall("SELECT * FROM required_channels ORDER BY id")
    missing = []
    for c in chans:
        try:
            mem = await bot.get_chat_member(c["chat_id"], uid)
            if mem.status in ("left", "kicked"):
                missing.append(c)
        except Exception as e:
            log.warning("required channel check failed: %s", e)
    return missing


async def send_gate(msg: Message, missing):
    kb = InlineKeyboardBuilder()
    for c in missing:
        kb.row(InlineKeyboardButton(text=f"📢 {c['title']}", url=c["link"]))
    kb.row(InlineKeyboardButton(text="✅ Я подписался", callback_data="sub:check"))
    await msg.answer(
        "🔒 <b>Чтобы пользоваться ботом, подпишись на каналы ниже</b>, "
        "затем нажми «Я подписался».",
        reply_markup=kb.as_markup(),
    )


class GateMiddleware(BaseMiddleware):
    async def __call__(self, handler, event, data):
        u = event.from_user
        if not u or u.id == ADMIN_ID:
            return await handler(event, data)
        if isinstance(event, CallbackQuery) and event.data == "sub:check":
            return await handler(event, data)
        if isinstance(event, Message) and (event.text or "").startswith("/start"):
            return await handler(event, data)
        missing = await not_subscribed(u.id)
        if not missing:
            return await handler(event, data)
        if isinstance(event, CallbackQuery):
            await event.answer()
            await send_gate(event.message, missing)
        else:
            await send_gate(event, missing)
        return None


dp.message.outer_middleware(GateMiddleware())
dp.callback_query.outer_middleware(GateMiddleware())


# ---------------------------------------------------------------- states
class AddTask(StatesGroup):
    channel = State()
    link = State()
    reward = State()
    limit = State()


class EditVal(StatesGroup):
    value = State()


class Withdraw(StatesGroup):
    amount = State()


class Broadcast(StatesGroup):
    msg = State()


class AddReq(StatesGroup):
    channel = State()
    link = State()


user_r = Router()
admin_r = Router()
admin_r.message.filter(F.from_user.id == ADMIN_ID)
admin_r.callback_query.filter(F.from_user.id == ADMIN_ID)


# ================================================================ USER PART
async def check_referral(uid: int):
    """Платим рефереру, когда друг выполнил min_subs заданий."""
    u = await fetchone("SELECT * FROM users WHERE id=?", (uid,))
    if not u or not u["referrer_id"] or u["ref_paid"]:
        return
    need = int(await get_setting("min_subs"))
    cnt = (await fetchone("SELECT COUNT(*) c FROM completions WHERE user_id=?", (uid,)))["c"]
    if cnt < need:
        return
    reward = await get_setting("ref_reward")
    await execute("UPDATE users SET ref_paid=1 WHERE id=?", (uid,))
    await execute("UPDATE users SET balance=balance+? WHERE id=?", (reward, u["referrer_id"]))
    try:
        await bot.send_message(
            u["referrer_id"],
            f"🎉 Ваш друг <b>{esc(u['full_name'])}</b> выполнил {need} заданий!\n"
            f"Вам начислено <b>{n(reward)} ⭐</b>",
        )
    except Exception:
        pass


@user_r.message(CommandStart())
async def cmd_start(m: Message, command: CommandObject, state: FSMContext):
    await state.clear()
    u = m.from_user
    row = await fetchone("SELECT id FROM users WHERE id=?", (u.id,))
    if not row:
        ref = None
        if command.args and command.args.isdigit() and int(command.args) != u.id:
            if await fetchone("SELECT id FROM users WHERE id=?", (int(command.args),)):
                ref = int(command.args)
        await execute(
            "INSERT INTO users(id,username,full_name,referrer_id,created) VALUES(?,?,?,?,?)",
            (u.id, u.username, u.full_name, ref, datetime.utcnow().isoformat()),
        )
        if ref:
            need = int(await get_setting("min_subs"))
            try:
                await bot.send_message(
                    ref,
                    f"👤 По вашей ссылке зашёл <b>{esc(u.full_name)}</b>.\n"
                    f"Бонус придёт, когда он выполнит {need} заданий.",
                )
            except Exception:
                pass
    else:
        await execute(
            "UPDATE users SET username=?, full_name=? WHERE id=?",
            (u.username, u.full_name, u.id),
        )
    missing = await not_subscribed(u.id)
    if missing:
        await send_gate(m, missing)
        return
    await m.answer(WELCOME, reply_markup=MENU)


@user_r.callback_query(F.data == "sub:check")
async def sub_check(cb: CallbackQuery):
    missing = await not_subscribed(cb.from_user.id)
    if missing:
        await cb.answer("❌ Ты подписался не на все каналы", show_alert=True)
        return
    try:
        await cb.message.delete()
    except Exception:
        pass
    await cb.message.answer(WELCOME, reply_markup=MENU)
    await cb.answer()


@user_r.message(F.text == "⭐ Заработать звёзды")
async def earn(m: Message, state: FSMContext):
    await state.clear()
    tasks = await fetchall(
        "SELECT * FROM tasks WHERE active=1 AND id NOT IN "
        "(SELECT task_id FROM completions WHERE user_id=?)",
        (m.from_user.id,),
    )
    if not tasks:
        await m.answer("😕 Пока нет новых заданий. Загляни позже!")
        return
    await m.answer("📋 <b>Доступные задания:</b>")
    for t in tasks:
        kb = InlineKeyboardBuilder()
        kb.row(InlineKeyboardButton(text="📢 Подписаться", url=t["link"]))
        kb.row(InlineKeyboardButton(text="✅ Проверить", callback_data=f"chk:{t['id']}"))
        await m.answer(
            f"📢 <b>{esc(t['title'])}</b>\nНаграда: <b>{n(t['reward'])} ⭐</b>",
            reply_markup=kb.as_markup(),
        )


@user_r.callback_query(F.data.startswith("chk:"))
async def check_task(cb: CallbackQuery):
    tid = int(cb.data.split(":")[1])
    uid = cb.from_user.id
    t = await fetchone("SELECT * FROM tasks WHERE id=?", (tid,))
    if not t or not t["active"]:
        await cb.answer("Задание уже недоступно", show_alert=True)
        return
    if await fetchone("SELECT 1 FROM completions WHERE user_id=? AND task_id=?", (uid, tid)):
        await cb.answer("Ты уже выполнил это задание", show_alert=True)
        return
    try:
        member = await bot.get_chat_member(t["chat_id"], uid)
        subscribed = member.status not in ("left", "kicked")
    except Exception as e:
        await cb.answer("Не удалось проверить. Попробуй позже.", show_alert=True)
        try:
            await bot.send_message(
                ADMIN_ID, f"⚠️ Ошибка проверки задания #{tid} ({esc(t['title'])}): {esc(e)}\n"
                          "Проверь, что бот — админ в канале."
            )
        except Exception:
            pass
        return
    if not subscribed:
        await cb.answer("❌ Ты ещё не подписан на канал", show_alert=True)
        return
    if t["limit_count"] > 0 and t["done_count"] >= t["limit_count"]:
        await cb.answer("Лимит выполнений исчерпан", show_alert=True)
        return

    res = await execute(
        "INSERT INTO completions(user_id,task_id) VALUES(?,?) ON CONFLICT DO NOTHING",
        (uid, tid),
    )
    if res.endswith(" 0"):
        await cb.answer("Уже засчитано", show_alert=True)
        return
    await execute("UPDATE users SET balance=balance+? WHERE id=?", (t["reward"], uid))
    await execute("UPDATE tasks SET done_count=done_count+1 WHERE id=?", (tid,))
    await execute(
        "UPDATE tasks SET active=0 WHERE id=? AND limit_count>0 AND done_count>=limit_count",
        (tid,),
    )
    await cb.message.edit_text(f"✅ Задание выполнено! +<b>{n(t['reward'])} ⭐</b>")
    await cb.answer()
    await check_referral(uid)


@user_r.message(F.text == "👥 Пригласить друзей")
async def invite(m: Message, state: FSMContext):
    await state.clear()
    me = await bot.me()
    uid = m.from_user.id
    total = (await fetchone("SELECT COUNT(*) c FROM users WHERE referrer_id=?", (uid,)))["c"]
    paid = (await fetchone(
        "SELECT COUNT(*) c FROM users WHERE referrer_id=? AND ref_paid=1", (uid,)))["c"]
    reward = await get_setting("ref_reward")
    need = int(await get_setting("min_subs"))
    await m.answer(
        f"👥 <b>Реферальная программа</b>\n\n"
        f"За каждого друга, который выполнит {need} заданий, ты получишь "
        f"<b>{n(reward)} ⭐</b>\n\n"
        f"🔗 Твоя ссылка:\n<code>https://t.me/{me.username}?start={uid}</code>\n\n"
        f"Приглашено: <b>{total}</b>\nЗасчитано: <b>{paid}</b>"
    )


@user_r.message(F.text == "💰 Баланс")
async def balance(m: Message, state: FSMContext):
    await state.clear()
    uid = m.from_user.id
    u = await fetchone("SELECT balance FROM users WHERE id=?", (uid,))
    done = (await fetchone("SELECT COUNT(*) c FROM completions WHERE user_id=?", (uid,)))["c"]
    minw = await get_setting("min_withdraw")
    await m.answer(
        f"💰 Баланс: <b>{n(u['balance'])} ⭐</b>\n"
        f"✅ Выполнено заданий: <b>{done}</b>\n"
        f"💸 Минимум для вывода: <b>{n(minw)} ⭐</b>"
    )


@user_r.message(F.text == "💸 Вывод")
async def withdraw_start(m: Message, state: FSMContext):
    await state.clear()
    u = await fetchone("SELECT * FROM users WHERE id=?", (m.from_user.id,))
    minw = await get_setting("min_withdraw")
    if not m.from_user.username:
        await m.answer("⚠️ Для вывода установи username в настройках Telegram и нажми «Вывод» снова.")
        return
    if u["balance"] < minw:
        await m.answer(
            f"❌ Недостаточно звёзд.\nБаланс: <b>{n(u['balance'])} ⭐</b>\n"
            f"Минимум для вывода: <b>{n(minw)} ⭐</b>"
        )
        return
    await state.set_state(Withdraw.amount)
    await m.answer(
        f"💸 Баланс: <b>{n(u['balance'])} ⭐</b>\nВведи сумму для вывода (от {n(minw)}):"
    )


@user_r.message(Withdraw.amount, F.text)
async def withdraw_amount(m: Message, state: FSMContext):
    amount = parse_num(m.text)
    u = await fetchone("SELECT * FROM users WHERE id=?", (m.from_user.id,))
    minw = await get_setting("min_withdraw")
    if amount is None:
        await m.answer("Введи число, например 100")
        return
    if amount < minw or amount > u["balance"]:
        await m.answer(f"Сумма должна быть от {n(minw)} до {n(u['balance'])} ⭐")
        return
    await execute("UPDATE users SET balance=balance-? WHERE id=?", (amount, u["id"]))
    wid = (await fetchone(
        "INSERT INTO withdrawals(user_id,amount,created) VALUES(?,?,?) RETURNING id",
        (u["id"], amount, datetime.utcnow().isoformat()),
    ))["id"]
    await state.clear()
    await m.answer(f"✅ Заявка #{wid} на <b>{n(amount)} ⭐</b> создана. Ожидай выплату.", reply_markup=MENU)
    kb = InlineKeyboardBuilder()
    kb.row(
        InlineKeyboardButton(text="✅ Выплачено", callback_data=f"wd_ok:{wid}"),
        InlineKeyboardButton(text="❌ Отклонить", callback_data=f"wd_no:{wid}"),
    )
    await bot.send_message(
        ADMIN_ID,
        f"💸 <b>Заявка на вывод #{wid}</b>\n{user_link(u)}\nID: <code>{u['id']}</code>\n"
        f"Сумма: <b>{n(amount)} ⭐</b>",
        reply_markup=kb.as_markup(),
    )


# ============================================================== ADMIN PART
def admin_menu() -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    kb.row(InlineKeyboardButton(text="➕ Добавить задание", callback_data="adm:add"))
    kb.row(InlineKeyboardButton(text="📋 Задания", callback_data="adm:tasks"))
    kb.row(InlineKeyboardButton(text="💸 Заявки на вывод", callback_data="adm:wd"))
    kb.row(InlineKeyboardButton(text="🔒 Обязательные каналы", callback_data="adm:req"))
    kb.row(InlineKeyboardButton(text="⚙️ Настройки цен", callback_data="adm:settings"))
    kb.row(
        InlineKeyboardButton(text="📊 Статистика", callback_data="adm:stats"),
        InlineKeyboardButton(text="📣 Рассылка", callback_data="adm:bc"),
    )
    return kb.as_markup()


@admin_r.message(Command("admin"))
async def admin_cmd(m: Message, state: FSMContext):
    await state.clear()
    await m.answer("🔧 <b>Админ-панель</b>", reply_markup=admin_menu())


@admin_r.callback_query(F.data == "adm:menu")
async def admin_back(cb: CallbackQuery, state: FSMContext):
    await state.clear()
    await cb.message.edit_text("🔧 <b>Админ-панель</b>", reply_markup=admin_menu())
    await cb.answer()


# ---- статистика
@admin_r.callback_query(F.data == "adm:stats")
async def adm_stats(cb: CallbackQuery):
    users = (await fetchone("SELECT COUNT(*) c FROM users"))["c"]
    bal = (await fetchone("SELECT COALESCE(SUM(balance),0) s FROM users"))["s"]
    comp = (await fetchone("SELECT COUNT(*) c FROM completions"))["c"]
    act = (await fetchone("SELECT COUNT(*) c FROM tasks WHERE active=1"))["c"]
    pend = (await fetchone("SELECT COUNT(*) c FROM withdrawals WHERE status='pending'"))["c"]
    paid = (await fetchone(
        "SELECT COALESCE(SUM(amount),0) s FROM withdrawals WHERE status='paid'"))["s"]
    kb = InlineKeyboardBuilder()
    kb.row(InlineKeyboardButton(text="⬅️ Назад", callback_data="adm:menu"))
    await cb.message.edit_text(
        f"📊 <b>Статистика</b>\n\n👥 Пользователей: {users}\n"
        f"✅ Выполнено заданий: {comp}\n📋 Активных заданий: {act}\n"
        f"💰 Сумма на балансах: {n(bal)} ⭐\n"
        f"💸 Выплачено: {n(paid)} ⭐\n⏳ Заявок в ожидании: {pend}",
        reply_markup=kb.as_markup(),
    )
    await cb.answer()


# ---- добавление задания
@admin_r.callback_query(F.data == "adm:add")
async def adm_add(cb: CallbackQuery, state: FSMContext):
    await state.set_state(AddTask.channel)
    await cb.message.answer(
        "Пришли @username канала или его ID (-100...).\n"
        "⚠️ Бот должен быть добавлен в канал администратором — иначе проверка подписки не работает."
    )
    await cb.answer()


@admin_r.message(AddTask.channel, F.text)
async def add_channel(m: Message, state: FSMContext):
    ref = re.sub(r"^https?://t\.me/", "", m.text.strip())
    if ref.startswith("+") or "joinchat" in ref:
        await m.answer("Приватную инвайт-ссылку бот не может распознать. Пришли ID канала (-100...).")
        return
    if ref.lstrip("-").isdigit():
        ref = int(ref)
    elif not ref.startswith("@"):
        ref = "@" + ref
    try:
        chat = await bot.get_chat(ref)
    except Exception:
        await m.answer("❌ Канал не найден. Добавь бота в канал админом и пришли снова.")
        return
    try:
        me = await bot.get_chat_member(chat.id, bot.id)
        is_admin = me.status == "administrator"
    except Exception:
        is_admin = False
    if not is_admin:
        await m.answer("❌ Бот не админ в этом канале. Сделай его админом и пришли канал снова.")
        return
    link = f"https://t.me/{chat.username}" if chat.username else None
    await state.update_data(chat_id=chat.id, title=chat.title, link=link)
    if link:
        await state.set_state(AddTask.reward)
        await m.answer(f"Канал: <b>{esc(chat.title)}</b>\nСколько ⭐ давать за подписку?")
    else:
        await state.set_state(AddTask.link)
        await m.answer("Канал приватный. Пришли ссылку-приглашение (https://t.me/+...):")


@admin_r.message(AddTask.link, F.text)
async def add_link(m: Message, state: FSMContext):
    if not m.text.startswith("http"):
        await m.answer("Пришли ссылку, начинающуюся с https://")
        return
    await state.update_data(link=m.text.strip())
    await state.set_state(AddTask.reward)
    await m.answer("Сколько ⭐ давать за подписку?")


@admin_r.message(AddTask.reward, F.text)
async def add_reward(m: Message, state: FSMContext):
    v = parse_num(m.text)
    if v is None:
        await m.answer("Введи число, например 0.5")
        return
    await state.update_data(reward=v)
    await state.set_state(AddTask.limit)
    await m.answer("Лимит выполнений (сколько подписчиков заказали). 0 — без лимита:")


@admin_r.message(AddTask.limit, F.text)
async def add_limit(m: Message, state: FSMContext):
    v = parse_num(m.text)
    if v is None:
        await m.answer("Введи целое число, например 100 (или 0)")
        return
    d = await state.get_data()
    await execute(
        "INSERT INTO tasks(chat_id,title,link,reward,limit_count) VALUES(?,?,?,?,?)",
        (d["chat_id"], d["title"], d["link"], d["reward"], int(v)),
    )
    await state.clear()
    await m.answer(
        f"✅ Задание добавлено: <b>{esc(d['title'])}</b>, {n(d['reward'])} ⭐, "
        f"лимит {int(v) or '∞'}",
        reply_markup=admin_menu(),
    )


# ---- список заданий
@admin_r.callback_query(F.data == "adm:tasks")
async def adm_tasks(cb: CallbackQuery):
    tasks = await fetchall("SELECT * FROM tasks ORDER BY id DESC LIMIT 30")
    if not tasks:
        await cb.message.answer("Заданий пока нет.")
        await cb.answer()
        return
    for t in tasks:
        kb = InlineKeyboardBuilder()
        kb.row(
            InlineKeyboardButton(
                text="⏸ Выключить" if t["active"] else "▶️ Включить",
                callback_data=f"adm:toggle:{t['id']}",
            ),
            InlineKeyboardButton(text="✏️ Награда", callback_data=f"adm:reward:{t['id']}"),
            InlineKeyboardButton(text="🗑", callback_data=f"adm:del:{t['id']}"),
        )
        await cb.message.answer(
            f"#{t['id']} <b>{esc(t['title'])}</b> {'🟢' if t['active'] else '🔴'}\n"
            f"Награда: {n(t['reward'])} ⭐\n"
            f"Выполнено: {t['done_count']}/{t['limit_count'] or '∞'}",
            reply_markup=kb.as_markup(),
        )
    await cb.answer()


@admin_r.callback_query(F.data.startswith("adm:toggle:"))
async def adm_toggle(cb: CallbackQuery):
    tid = int(cb.data.split(":")[2])
    await execute("UPDATE tasks SET active=1-active WHERE id=?", (tid,))
    await cb.answer("Готово")


@admin_r.callback_query(F.data.startswith("adm:del:"))
async def adm_del(cb: CallbackQuery):
    tid = int(cb.data.split(":")[2])
    await execute("DELETE FROM tasks WHERE id=?", (tid,))
    await cb.message.edit_text(f"🗑 Задание #{tid} удалено")
    await cb.answer()


@admin_r.callback_query(F.data.startswith("adm:reward:"))
async def adm_reward(cb: CallbackQuery, state: FSMContext):
    tid = int(cb.data.split(":")[2])
    await state.set_state(EditVal.value)
    await state.update_data(kind="task_reward", target=tid)
    await cb.message.answer(f"Новая награда за задание #{tid} (в ⭐):")
    await cb.answer()


# ---- настройки
SETTING_NAMES = {
    "ref_reward": "Награда за друга (⭐)",
    "min_subs": "Заданий для засчёта реферала",
    "min_withdraw": "Минимум для вывода (⭐)",
}


@admin_r.callback_query(F.data == "adm:settings")
async def adm_settings(cb: CallbackQuery):
    kb = InlineKeyboardBuilder()
    text = "⚙️ <b>Настройки</b>\n\n"
    for k, name in SETTING_NAMES.items():
        text += f"{name}: <b>{n(await get_setting(k))}</b>\n"
        kb.row(InlineKeyboardButton(text=f"✏️ {name}", callback_data=f"adm:set:{k}"))
    kb.row(InlineKeyboardButton(text="⬅️ Назад", callback_data="adm:menu"))
    await cb.message.edit_text(text, reply_markup=kb.as_markup())
    await cb.answer()


@admin_r.callback_query(F.data.startswith("adm:set:"))
async def adm_set(cb: CallbackQuery, state: FSMContext):
    key = cb.data.split(":")[2]
    await state.set_state(EditVal.value)
    await state.update_data(kind="setting", target=key)
    await cb.message.answer(f"Новое значение для «{SETTING_NAMES[key]}»:")
    await cb.answer()


@admin_r.message(EditVal.value, F.text)
async def edit_value(m: Message, state: FSMContext):
    v = parse_num(m.text)
    if v is None:
        await m.answer("Введи число")
        return
    d = await state.get_data()
    if d["kind"] == "setting":
        await set_setting(d["target"], v)
    else:
        await execute("UPDATE tasks SET reward=? WHERE id=?", (v, d["target"]))
    await state.clear()
    await m.answer("✅ Сохранено", reply_markup=admin_menu())


# ---- выводы
@admin_r.callback_query(F.data == "adm:wd")
async def adm_wd(cb: CallbackQuery):
    rows = await fetchall(
        "SELECT w.*, u.username, u.full_name FROM withdrawals w "
        "JOIN users u ON u.id=w.user_id WHERE w.status='pending' ORDER BY w.id LIMIT 30"
    )
    if not rows:
        await cb.message.answer("Заявок в ожидании нет.")
        await cb.answer()
        return
    for w in rows:
        kb = InlineKeyboardBuilder()
        kb.row(
            InlineKeyboardButton(text="✅ Выплачено", callback_data=f"wd_ok:{w['id']}"),
            InlineKeyboardButton(text="❌ Отклонить", callback_data=f"wd_no:{w['id']}"),
        )
        uname = f"@{w['username']}" if w["username"] else ""
        await cb.message.answer(
            f"💸 #{w['id']} — {esc(w['full_name'])} {uname}\n"
            f"ID: <code>{w['user_id']}</code>\nСумма: <b>{n(w['amount'])} ⭐</b>",
            reply_markup=kb.as_markup(),
        )
    await cb.answer()


@admin_r.callback_query(F.data.startswith("wd_ok:"))
async def wd_ok(cb: CallbackQuery):
    wid = int(cb.data.split(":")[1])
    w = await fetchone("SELECT * FROM withdrawals WHERE id=? AND status='pending'", (wid,))
    if not w:
        await cb.answer("Уже обработана", show_alert=True)
        return
    await execute("UPDATE withdrawals SET status='paid' WHERE id=?", (wid,))
    await cb.message.edit_text(cb.message.html_text + "\n\n✅ <b>Выплачено</b>")
    try:
        await bot.send_message(w["user_id"], f"✅ Заявка #{wid} на {n(w['amount'])} ⭐ выплачена!")
    except Exception:
        pass
    await cb.answer()


@admin_r.callback_query(F.data.startswith("wd_no:"))
async def wd_no(cb: CallbackQuery):
    wid = int(cb.data.split(":")[1])
    w = await fetchone("SELECT * FROM withdrawals WHERE id=? AND status='pending'", (wid,))
    if not w:
        await cb.answer("Уже обработана", show_alert=True)
        return
    await execute("UPDATE withdrawals SET status='rejected' WHERE id=?", (wid,))
    await execute("UPDATE users SET balance=balance+? WHERE id=?", (w["amount"], w["user_id"]))
    await cb.message.edit_text(cb.message.html_text + "\n\n❌ <b>Отклонено (звёзды возвращены)</b>")
    try:
        await bot.send_message(
            w["user_id"], f"❌ Заявка #{wid} отклонена, {n(w['amount'])} ⭐ возвращены на баланс."
        )
    except Exception:
        pass
    await cb.answer()


# ---- обязательные каналы (подписка при старте)
async def resolve_channel(text: str):
    ref = re.sub(r"^https?://t\.me/", "", text.strip())
    if ref.startswith("+") or "joinchat" in ref:
        return None, "Приватную инвайт-ссылку бот не может распознать. Пришли ID канала (-100...)."
    if ref.lstrip("-").isdigit():
        ref = int(ref)
    elif not ref.startswith("@"):
        ref = "@" + ref
    try:
        chat = await bot.get_chat(ref)
    except Exception:
        return None, "❌ Канал не найден. Добавь бота в канал админом и пришли снова."
    try:
        me = await bot.get_chat_member(chat.id, bot.id)
        ok = me.status == "administrator"
    except Exception:
        ok = False
    if not ok:
        return None, "❌ Бот не админ в этом канале. Сделай его админом и пришли канал снова."
    return chat, None


@admin_r.callback_query(F.data == "adm:req")
async def adm_req(cb: CallbackQuery):
    rows = await fetchall("SELECT * FROM required_channels ORDER BY id")
    kb = InlineKeyboardBuilder()
    text = "🔒 <b>Обязательные каналы</b>\nБез подписки на них бот не работает.\n\n"
    if not rows:
        text += "Список пуст — подписка при старте не требуется.\n"
    for r in rows:
        text += f"• {esc(r['title'])}\n"
        kb.row(InlineKeyboardButton(text=f"🗑 {r['title']}", callback_data=f"adm:reqdel:{r['id']}"))
    kb.row(InlineKeyboardButton(text="➕ Добавить канал", callback_data="adm:reqadd"))
    kb.row(InlineKeyboardButton(text="⬅️ Назад", callback_data="adm:menu"))
    await cb.message.edit_text(text, reply_markup=kb.as_markup())
    await cb.answer()


@admin_r.callback_query(F.data.startswith("adm:reqdel:"))
async def adm_req_del(cb: CallbackQuery):
    rid = int(cb.data.split(":")[2])
    await execute("DELETE FROM required_channels WHERE id=?", (rid,))
    await adm_req(cb)


@admin_r.callback_query(F.data == "adm:reqadd")
async def adm_req_add(cb: CallbackQuery, state: FSMContext):
    await state.set_state(AddReq.channel)
    await cb.message.answer(
        "Пришли @username канала или его ID (-100...).\n"
        "⚠️ Бот должен быть админом в этом канале."
    )
    await cb.answer()


async def save_req(m: Message, state: FSMContext, chat_id, title, link):
    await execute(
        "INSERT INTO required_channels(chat_id,title,link) VALUES(?,?,?)",
        (chat_id, title, link),
    )
    await state.clear()
    await m.answer(f"✅ Канал «{esc(title)}» добавлен в обязательные.", reply_markup=admin_menu())


@admin_r.message(AddReq.channel, F.text)
async def req_channel(m: Message, state: FSMContext):
    chat, err = await resolve_channel(m.text)
    if err:
        await m.answer(err)
        return
    if chat.username:
        await save_req(m, state, chat.id, chat.title, f"https://t.me/{chat.username}")
        return
    await state.update_data(chat_id=chat.id, title=chat.title)
    await state.set_state(AddReq.link)
    await m.answer("Канал приватный. Пришли ссылку-приглашение (https://t.me/+...):")


@admin_r.message(AddReq.link, F.text)
async def req_link(m: Message, state: FSMContext):
    if not m.text.startswith("http"):
        await m.answer("Пришли ссылку, начинающуюся с https://")
        return
    d = await state.get_data()
    await save_req(m, state, d["chat_id"], d["title"], m.text.strip())


# ---- рассылка
@admin_r.callback_query(F.data == "adm:bc")
async def adm_bc(cb: CallbackQuery, state: FSMContext):
    await state.set_state(Broadcast.msg)
    await cb.message.answer("Пришли сообщение для рассылки (текст, фото и т.д.):")
    await cb.answer()


@admin_r.message(Broadcast.msg)
async def do_bc(m: Message, state: FSMContext):
    await state.clear()
    users = await fetchall("SELECT id FROM users")
    ok = fail = 0
    for u in users:
        try:
            await m.copy_to(u["id"])
            ok += 1
        except Exception:
            fail += 1
        await asyncio.sleep(0.05)
    await m.answer(f"📣 Готово. Доставлено: {ok}, не доставлено: {fail}", reply_markup=admin_menu())


# ---- ответ пользователю: просто сделай Reply на сообщение-лог
@admin_r.message(StateFilter(None), F.reply_to_message)
async def admin_reply(m: Message):
    src = m.reply_to_message.text or m.reply_to_message.caption or ""
    found = re.search(r"ID:\s*(\d+)", src)
    if not found:
        return
    try:
        await m.copy_to(int(found.group(1)))
        await m.answer("✉️ Отправлено пользователю")
    except Exception as e:
        await m.answer(f"❌ Не удалось отправить: {esc(e)}")


# ---- всё остальное от пользователей
@user_r.message(StateFilter(None))
async def fallback(m: Message):
    await m.answer("Выбери действие в меню 👇", reply_markup=MENU)


# ================================================================== RUN
async def main():
    global db
    if DATABASE_URL:
        db = await asyncpg.create_pool(DATABASE_URL, min_size=1, max_size=5)
        await db.execute(SCHEMA)
    else:
        log.info("DATABASE_URL не задан — использую SQLite (данные пропадут при redeploy)")
        db = SqliteDB(os.getenv("DB_PATH", "bot.db"))
        await db.connect(SCHEMA)
    dp.include_router(admin_r)
    dp.include_router(user_r)
    await bot.delete_webhook(drop_pending_updates=True)
    log.info("Bot started")
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
