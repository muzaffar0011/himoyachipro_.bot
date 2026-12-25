import asyncio
import logging
import os
import sqlite3
import time
from collections import defaultdict, deque

from aiogram import Bot, Dispatcher, F
from aiogram.filters import Command, CommandObject
from aiogram.types import ChatMemberUpdated, ChatPermissions, Message

# ---------- Sozlamalar ----------
TOKEN = os.getenv("BOT_TOKEN")
DEFAULT_LIMIT = 5              # yozish uchun nechta odam qo'shish kerak
FLOOD = (6, 10)                # 10 soniyada 6 tadan ko'p xabar = flood
RAID = (15, 60)                # 60 soniyada 15 tadan ko'p havola orqali kirish = hujum
MASS_KICK = (5, 60)            # bitta admin 60 soniyada 5 kishini chiqarsa = xavf
LOCK_SECONDS = 600             # hujumda yopilish va floodda mute vaqti
BAD_WORDS = ["kazino", "1xbet", "porno", "tez pul ishlash"]

db = sqlite3.connect(os.path.join(os.getenv("RAILWAY_VOLUME_MOUNT_PATH", "."), "bot.db"))
db.execute("CREATE TABLE IF NOT EXISTS invites(chat INT, inviter INT, invitee INT, PRIMARY KEY(chat, invitee))")
db.execute("CREATE TABLE IF NOT EXISTS settings(chat INT PRIMARY KEY, need INT)")
db.commit()

dp = Dispatcher()
events = defaultdict(deque)    # vaqt bo'yicha hisoblagichlar
locked = {}                    # chat -> yopilish tugash vaqti
admin_cache = {}
warned = {}


def too_many(key, rule):
    limit, window = rule
    now, q = time.time(), events[key]
    q.append(now)
    while q and now - q[0] > window:
        q.popleft()
    return len(q) > limit


def need(chat):
    row = db.execute("SELECT need FROM settings WHERE chat=?", (chat,)).fetchone()
    return row[0] if row else DEFAULT_LIMIT


def count(chat, user):
    return db.execute("SELECT COUNT(*) FROM invites WHERE chat=? AND inviter=?", (chat, user)).fetchone()[0]


async def admins(bot, chat):
    cached = admin_cache.get(chat)
    if not cached or time.time() - cached[0] > 60:
        members = await bot.get_chat_administrators(chat)
        cached = admin_cache[chat] = (time.time(), {m.user.id: m.status for m in members})
    return cached[1]


async def is_admin(message: Message):
    if message.sender_chat and message.sender_chat.id == message.chat.id:
        return True            # anonim admin
    if message.sender_chat or not message.from_user:
        return False
    return message.from_user.id in await admins(message.bot, message.chat.id)


async def safe(coro):
    try:
        await coro
        return True
    except Exception as e:
        logging.warning("Amal bajarilmadi: %s", e)
        return False


async def notify_owner(bot, chat, text):
    for user, status in (await admins(bot, chat)).items():
        if status == "creator":
            await safe(bot.send_message(user, text))


async def temp_warn(message: Message, text):
    chat = message.chat.id
    if time.time() - warned.get(chat, 0) < 10:   # bot o'zi spam qilmasin
        return
    warned[chat] = time.time()
    sent = await message.answer(text)

    async def remove():
        await asyncio.sleep(20)
        await safe(sent.delete())

    asyncio.create_task(remove())


# ---------- Buyruqlar ----------
@dp.message(Command("start", "help"))
async def start(message: Message):
    if message.chat.type == "private":
        await message.answer(
            "Meni guruh yoki kanalga admin qiling.\n"
            "/limit 5 - nechta odam qo'shish kerakligi (admin, 0 = o'chirish)\n"
            "/stat - nechta odam qo'shganingiz"
        )
    elif not await is_admin(message):
        await safe(message.delete())


@dp.message(Command("limit"), F.chat.type.in_({"group", "supergroup"}))
async def set_limit(message: Message, command: CommandObject):
    if not await is_admin(message):
        await safe(message.delete())
        return
    arg = (command.args or "").strip()
    if not arg.isdecimal() or int(arg) > 100:
        await message.answer("Masalan: /limit 5")
        return
    db.execute("INSERT OR REPLACE INTO settings VALUES(?,?)", (message.chat.id, int(arg)))
    db.commit()
    await message.answer(f"Endi yozish uchun {arg} ta odam qo'shish kerak.")


@dp.message(Command("stat"), F.chat.type.in_({"group", "supergroup"}))
async def stat(message: Message):
    if message.from_user:
        chat = message.chat.id
        await temp_warn(message, f"Siz {count(chat, message.from_user.id)}/{need(chat)} ta odam qo'shgansiz.")
    await safe(message.delete())


# ---------- Xabarlarni nazorat qilish ----------
@dp.message(F.new_chat_members | F.left_chat_member)
async def service(message: Message):
    await safe(message.delete())


@dp.edited_message(F.chat.type.in_({"group", "supergroup"}))
@dp.message(F.chat.type.in_({"group", "supergroup"}))
async def moderate(message: Message):
    if message.is_automatic_forward or await is_admin(message):
        return
    if message.sender_chat:    # kanal nomidan yozilgan begona xabar
        await safe(message.delete())
        return

    user, chat = message.from_user, message.chat.id

    if not message.edit_date and not message.media_group_id and too_many(("flood", chat, user.id), FLOOD):
        await safe(message.delete())
        await safe(message.bot.restrict_chat_member(
            chat, user.id, ChatPermissions(can_send_messages=False),
            until_date=int(time.time()) + LOCK_SECONDS))
        return

    text = (message.text or message.caption or "").lower()
    entities = message.entities or message.caption_entities or []
    spam = (
        any(e.type in ("url", "text_link", "mention") for e in entities)
        or message.forward_origin is not None
        or message.via_bot is not None
        or any(w in text for w in BAD_WORDS)
    )
    if spam:
        await safe(message.delete())
        await temp_warn(message, f"{user.full_name}, reklama va havolalar taqiqlangan.")
        return

    have, required = count(chat, user.id), need(chat)
    if have < required:
        await safe(message.delete())
        await temp_warn(message, f"{user.full_name}, yozish uchun guruhga {required} ta odam qo'shing. "
                                 f"Hozir: {have}/{required}")


# ---------- A'zolar harakati (guruh va kanal) ----------
def inside(member):
    if member.status == "restricted":
        return member.is_member
    return member.status in ("member", "administrator", "creator")


@dp.chat_member()
async def members(event: ChatMemberUpdated):
    bot, chat = event.bot, event.chat.id
    actor, target = event.from_user, event.new_chat_member.user
    was, now = inside(event.old_chat_member), inside(event.new_chat_member)
    admin_cache.pop(chat, None)

    if not was and now:
        if actor.id != target.id:            # kimdir qo'shdi
            if target.is_bot:
                if actor.id not in await admins(bot, chat):
                    await safe(bot.ban_chat_member(chat, target.id))
            else:                            # bir odam faqat bir marta hisoblanadi
                db.execute("INSERT OR IGNORE INTO invites VALUES(?,?,?)", (chat, actor.id, target.id))
                db.commit()
            return
        attack = too_many(("raid", chat), RAID)
        if attack and locked.get(chat, 0) < time.time():
            locked[chat] = time.time() + LOCK_SECONDS
            await notify_owner(bot, chat, f"⚠️ {event.chat.title}: ommaviy kirish aniqlandi. "
                                          "10 daqiqa davomida yangi kirganlar chiqariladi.")
        if locked.get(chat, 0) > time.time():
            # vaqtinchalik ban: keyin qayta kira oladi
            await safe(bot.ban_chat_member(chat, target.id, until_date=int(time.time()) + LOCK_SECONDS))

    elif was and not now and actor.id not in (target.id, bot.id):
        if too_many(("kick", chat, actor.id), MASS_KICK):
            events[("kick", chat, actor.id)].clear()
            # Telegram faqat bot o'zi tayinlagan adminni olib tashlashga ruxsat beradi
            ok = await safe(bot.promote_chat_member(
                chat, actor.id, can_manage_chat=False, can_restrict_members=False,
                can_delete_messages=False, can_promote_members=False, can_invite_users=False,
                can_change_info=False))
            result = "Adminlik huquqi olindi." if ok else "DARHOL uning adminligini qo'lda olib tashlang!"
            await notify_owner(bot, chat, f"🚨 {event.chat.title}: {actor.full_name} (ID {actor.id}) "
                                          f"a'zolarni ommaviy chiqaryapti. {result}")


async def main():
    if not TOKEN:
        raise SystemExit("BOT_TOKEN o'rnatilmagan")
    logging.basicConfig(level=logging.INFO)
    await dp.start_polling(Bot(TOKEN), allowed_updates=dp.resolve_used_update_types())


if __name__ == "__main__":
    asyncio.run(main())
