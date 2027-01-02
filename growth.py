"""Рост: бонус за добавление в чат, новички, топ бесед, серия дней, рефералка."""
import time, logging
from pymongo import ReturnDocument
from pymongo.errors import DuplicateKeyError

ADD_BONUS = 2000          # ICE за добавление бота в новый чат
ADD_MIN_MEMBERS = 10      # минимум людей в чате
ADD_MAX_CHATS = 3         # сколько чатов оплачивается одному человеку
NEWBIE_BONUS = 300        # владельцу чата за нового игрока
NEED_FARMS = 5            # после скольких фармов новичок «засчитан»
STREAK = [50, 75, 100, 150, 200, 300, 500]  # награды за дни 1..7, дальше 500
TZ = 3 * 3600             # сутки считаются по МСК

G = {}
log = logging.getLogger("growth")
users = chats = days = None

def day(shift=0):
    return int((time.time() + TZ) // 86400) + shift

def pay(uid, ice, text):
    users.update_one({"_id": uid}, {"$inc": {"balance": ice}})
    try:
        G["bot"].send_message(uid, f"{text}\n💰 <b>+{ice} ICE</b>", parse_mode="HTML")
    except Exception as e:
        log.info(f"не смог написать {uid}: {e}")

def streak(u):
    today, last = day(), u.get("streak_day", 0)
    if last == today:
        return []
    n, grace = u.get("streak", 0), u.get("streak_grace", True)
    if last == today - 1:
        n += 1
    elif last == today - 2 and grace:     # один пропуск за серию прощается
        n, grace = n + 1, False
    else:
        n, grace = 1, True
    bonus = STREAK[min(n, len(STREAK)) - 1]
    res = users.update_one(
        {"_id": u["_id"], "streak_day": u.get("streak_day")},
        {"$set": {"streak": n, "streak_day": today, "streak_grace": grace},
         "$inc": {"balance": bonus}})
    return [f"┃ 🔥 Серия: {n} дн. (+{bonus} ICE)"] if res.modified_count else []

def on_farm(uid, chat, ice):
    """Вызывается после успешного фарма ICE. Возвращает строки для сообщения."""
    try:
        u = users.find_one({"_id": uid}) or {}
        count = u.get("farm_count", 0)
        if chat is not None and chat.type in ("group", "supergroup"):
            if count == 1:   # новичок закрепляется за чатом первого фарма
                users.update_one({"_id": uid}, {"$set": {"home_chat": chat.id}})
                u["home_chat"] = chat.id
            days.update_one(
                {"_id": f"{day()}:{chat.id}"},
                {"$inc": {"ice": ice},
                 "$set": {"day": day(), "title": chat.title, "username": chat.username}},
                upsert=True)

        if count >= NEED_FARMS:
            if u.get("ref_pending") and users.update_one(
                    {"_id": uid, "ref_pending": True},
                    {"$unset": {"ref_pending": ""}}).modified_count:
                ref = users.find_one({"_id": u.get("referrer")})
                if ref:
                    bonus = G["REF_BONUS_VIP"] if ref.get("is_vip") else G["REF_BONUS"]
                    users.update_one({"_id": ref["_id"]}, {"$inc": {"ref_count": 1}})
                    pay(ref["_id"], bonus, "💎 Ваш друг освоился в игре!")
                    G["check_achievements"](ref["_id"])

            if u.get("home_chat") and not u.get("chat_paid"):
                c = chats.find_one({"_id": u["home_chat"]})
                if c and c.get("owner") != uid and users.update_one(
                        {"_id": uid, "chat_paid": {"$ne": True}},
                        {"$set": {"chat_paid": True}}).modified_count:
                    pay(c["owner"], NEWBIE_BONUS, "👤 Новый игрок из вашего чата!")

        lines = streak(u)
        if count < NEED_FARMS:
            lines.append(f"┃ 🎓 Новичок: {count}/{NEED_FARMS} фармов")
        return lines
    except Exception as e:
        log.error(f"on_farm: {e}")
        return []

def on_added(upd):
    chat, who = upd.chat, upd.from_user
    if chat.type not in ("group", "supergroup") or who.is_bot:
        return
    if upd.old_chat_member.status not in ("left", "kicked") or \
       upd.new_chat_member.status not in ("member", "administrator"):
        return
    bot = G["bot"]
    bot.send_message(chat.id, "❄️ Всем привет! Напишите /farm, чтобы добыть первый лёд.\n"
                              "🏆 Топ бесед за сегодня: /chats")
    if bot.get_chat_member_count(chat.id) < ADD_MIN_MEMBERS:
        return
    if chats.count_documents({"owner": who.id}) >= ADD_MAX_CHATS:
        return
    try:
        chats.insert_one({"_id": chat.id, "owner": who.id, "added": int(time.time())})
    except DuplicateKeyError:
        return               # этот чат уже оплачивали
    G["get_user"](who.id, who.username, who.first_name)
    pay(who.id, ADD_BONUS, "🎁 Спасибо, что добавили бота в чат!")

def top_chats(m):
    rows = list(days.find({"day": day()}).sort("ice", -1).limit(10))
    text = "🏅 <b>Беседы: топ дня</b>\n"
    for i, r in enumerate(rows, 1):
        name = G["safe"](r.get("title") or "Чат")
        if r.get("username"):
            name = f'<a href="https://t.me/{r["username"]}">{name}</a>'
        text += f"\n🔸 {i}. {name} — <b>{G['fmt'](r['ice'])} ICE</b>"
    if not rows:
        text += "\nПока пусто. Напишите /farm первыми!"
    text += "\n\n➕ Добавьте бота в свой чат и получите бонус"
    G["bot"].send_message(m.chat.id, text, parse_mode="HTML",
                          message_thread_id=getattr(m, "message_thread_id", None),
                          disable_web_page_preview=True)

def install(g):
    global users, chats, days
    G.update(g)
    users = g["users"]
    chats, days = users.database["group_chats"], users.database["chat_days"]
    bot = g["bot"]
    bot.my_chat_member_handler()(on_added)

    def word(m):
        t = (m.text or "").strip().lower()
        return t.split("@")[0] if t.startswith("/") else t

    bot.message_handler(func=lambda m: word(m) in ("/chats", "топ бесед"))(top_chats)
    bot.message_handler(func=lambda m: word(m) in ("фарм", "ферма", "/farm"))(
        lambda m: G["farm"](m))
    # новые команды должны стоять раньше общего обработчика «на всё»
    h = bot.message_handlers
    h[:] = h[-2:] + h[:-2]
