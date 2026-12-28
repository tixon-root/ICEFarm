# -*- coding: utf-8 -*-
"""
Все команды и кнопки бота на сайте, включая админку.

Сайт присылает текст или нажатие кнопки, они проходят через те же обработчики app.py,
что и сообщения из Telegram. То, что бот отвечает самому игроку, не уходит в Telegram,
а показывается на сайте. Сообщения другим игрокам отправляются как обычно.
app.py не меняется.
"""
import io
import itertools
import random
import secrets
import threading
import time
from collections import OrderedDict

from flask import request, jsonify, Response

BASE = 1_900_000_000          # номера «сайтовых» сообщений, у настоящих в личке таких не бывает
KEEP = 30                     # сколько сообщений держать на экране
BLOB_KEEP = 80
MAX_UPLOAD = 15 * 1024 * 1024
CHAT_ONLY = ("/fight", "/batle")


def install(g, route, media, body, plain):
    bot, types, users, app = g["bot"], g["types"], g["users"], g["app"]
    ctx = threading.local()
    screens, locks, blobs = {}, {}, OrderedDict()
    seq = itertools.count(BASE + int(time.time()) % 100_000_000)
    bot_info = {}

    def bot_name():
        if "name" not in bot_info:
            me = bot.get_me()
            bot_info.update(name=me.username, id=getattr(me, "id", 1))
        return bot_info["name"]

    def web(chat_id):
        return getattr(ctx, "uid", None) is not None and chat_id == ctx.uid

    # ── картинки из ответов бота ─────────────────────────────
    def keep(value):
        key = secrets.token_hex(12)
        blobs[key] = value
        while len(blobs) > BLOB_KEEP:
            blobs.popitem(last=False)
        return key

    def pic(obj, kind):
        """file_id, ссылка или открытый файл -> (ссылка для сайта, file_id)."""
        obj = getattr(obj, "file", obj)            # telebot.types.InputFile
        video = kind in ("animation", "video")
        if isinstance(obj, str):
            if obj.startswith("http"):
                return {"url": obj, "video": video and not obj.lower().endswith(".gif")}, None
            return media(f"con-{keep(obj)}", obj, kind), obj
        try:
            data = obj if isinstance(obj, bytes) else obj.read()
        except Exception:
            return None, None
        return {"url": f"/api/blob/{keep(data)}", "video": video}, None

    g["web_console_file"] = lambda key: blobs.get(key) if isinstance(blobs.get(key), str) else None

    @app.route("/api/blob/<key>")
    def web_blob(key):
        data = blobs.get(key)
        if not isinstance(data, bytes):
            return "", 404
        head = data[:12]
        mime = ("image/png" if head.startswith(b"\x89PNG") else "image/jpeg" if head.startswith(b"\xff\xd8")
                else "image/gif" if head.startswith(b"GIF8") else "image/webp" if head[8:12] == b"WEBP"
                else "video/mp4" if head[4:8] == b"ftyp" else "application/octet-stream")
        return Response(data, mimetype=mime, headers={"Cache-Control": "private, max-age=3600",
                                                      "X-Content-Type-Options": "nosniff"})

    # ── клавиатуры и экран ───────────────────────────────────
    def keyboard(markup):
        rows = getattr(markup, "keyboard", None)
        if not rows:
            return []
        inline = isinstance(markup, types.InlineKeyboardMarkup)
        if not inline and not getattr(markup, "one_time_keyboard", False):
            return []                              # главное меню бота на сайте уже есть
        out = []
        for row in rows:
            line = []
            for b in row:
                if isinstance(b, dict):
                    b_text, data, url, app_info = b.get("text"), b.get("callback_data"), b.get("url"), b.get("web_app")
                else:
                    b_text, data = b.text, getattr(b, "callback_data", None)
                    url, app_info = getattr(b, "url", None), getattr(b, "web_app", None)
                if data is not None:
                    line.append({"t": b_text, "d": data})
                elif url:
                    line.append({"t": b_text, "url": url})
                elif app_info is not None:
                    line.append({"t": b_text, "app": True})
                elif not inline:
                    line.append({"t": b_text, "say": b_text})
            if line:
                out.append(line)
        return out

    def screen(uid):
        return screens.setdefault(uid, [])

    def find(uid, mid):
        return next((x for x in screen(uid) if x["id"] == mid), None)

    def as_message(uid, item):
        """Наше сообщение в виде telebot.types.Message: обработчикам нужен настоящий объект."""
        d = {"message_id": item["id"], "date": int(time.time()), "chat": {"id": uid, "type": "private"},
             "from": {"id": bot_info.get("id", 1), "is_bot": True, "first_name": "ICECOIN"}}
        if item.get("kind"):
            f = {"file_id": item.get("fid") or "web", "file_unique_id": "web", "width": 1, "height": 1,
                 "duration": 1, "file_name": "file"}
            d[item["kind"]] = [f] if item["kind"] == "photo" else f
            d["caption"] = plain(item["text"])
        else:
            d["text"] = plain(item["text"]) or "."
        return types.Message.de_json(d)

    def push(uid, text="", parse_mode=None, markup=None, **extra):
        item = dict({"id": next(seq), "text": text or "", "html": str(parse_mode).upper() == "HTML",
                     "kb": keyboard(markup)}, **extra)
        items = screen(uid)
        items.append(item)
        del items[:-KEEP]
        return item

    def arg(a, kw, index, name):
        return kw[name] if name in kw else a[index] if len(a) > index else None

    def wrap(name, make):
        orig = getattr(bot, name)
        setattr(bot, name, make(orig))
        return orig

    def text_sender(orig):
        def send(chat_id, text, *a, **kw):
            if not web(chat_id):
                return orig(chat_id, text, *a, **kw)
            return as_message(chat_id, push(chat_id, text, arg(a, kw, 0, "parse_mode"), kw.get("reply_markup")))
        return send

    def media_sender(kind):
        def make(orig):
            def send(chat_id, obj=None, *a, **kw):
                if obj is None:
                    obj = kw.pop(kind, None)
                    if not web(chat_id):
                        kw[kind] = obj
                        return orig(chat_id, **kw)
                if not web(chat_id):
                    return orig(chat_id, obj, *a, **kw)
                view, fid = pic(obj, kind)
                caption = kw.get("caption") or (a[0] if a and kind == "photo" else "")
                return as_message(chat_id, push(chat_id, caption, kw.get("parse_mode"), kw.get("reply_markup"),
                                                media=view, kind=kind, fid=fid))
            return send
        return make

    originals = {"send_message": wrap("send_message", text_sender)}
    for kind in ("photo", "animation", "video", "document"):
        originals[kind] = wrap("send_" + kind, media_sender(kind))

    def dice_sender(orig):
        def send(chat_id, *a, **kw):
            if not web(chat_id):
                return orig(chat_id, *a, **kw)
            value = random.randint(1, 6)
            msg = as_message(chat_id, push(chat_id, f"🎲 {value}"))
            msg.dice = types.Dice(value, "🎲")
            return msg
        return send
    wrap("send_dice", dice_sender)

    def invoice_sender(orig):
        def send(*a, **kw):
            names = ("chat_id", "title", "description", "invoice_payload", "provider_token", "currency", "prices")
            p = dict(zip(names, a), **kw)
            if not web(p.get("chat_id")):
                return orig(*a, **kw)
            link = bot.create_invoice_link(title=p["title"], description=p["description"],
                                           payload=p["invoice_payload"], provider_token=p.get("provider_token", ""),
                                           currency=p["currency"], prices=p["prices"])
            item = push(p["chat_id"], f"{p['title']}\n{p['description']}")
            item["kb"] = [[{"t": "Оплатить", "invoice": link}]]
            return as_message(p["chat_id"], item)
        return send
    wrap("send_invoice", invoice_sender)

    def edit(item, text=None, parse_mode=None, markup=None, field=True):
        if field:
            item["text"], item["html"] = text or "", str(parse_mode).upper() == "HTML"
        item["kb"] = keyboard(markup)            # как в Telegram: без клавиатуры она исчезает
        return as_message(ctx.uid, item) if getattr(ctx, "uid", None) else True

    def editor(with_text):
        def make(orig):
            def run(value=None, chat_id=None, message_id=None, *a, **kw):
                key = "text" if with_text else "caption"
                value = kw.pop(key, value)
                if not (isinstance(message_id, int) and message_id >= BASE):
                    return orig(value, chat_id, message_id, *a, **kw)
                item = find(chat_id, message_id)
                return edit(item, value, kw.get("parse_mode"), kw.get("reply_markup")) if item else True
            return run
        return make
    wrap("edit_message_text", editor(True))
    wrap("edit_message_caption", editor(False))

    def markup_editor(orig):
        def run(chat_id=None, message_id=None, inline_message_id=None, reply_markup=None, *a, **kw):
            if not (isinstance(message_id, int) and message_id >= BASE):
                return orig(chat_id, message_id, inline_message_id, reply_markup, *a, **kw)
            item = find(chat_id, message_id)
            return edit(item, markup=reply_markup, field=False) if item else True
        return run
    wrap("edit_message_reply_markup", markup_editor)

    def media_editor(orig):
        def run(media_obj=None, chat_id=None, message_id=None, inline_message_id=None, reply_markup=None, *a, **kw):
            media_obj = kw.pop("media", media_obj)
            if not (isinstance(message_id, int) and message_id >= BASE):
                return orig(media_obj, chat_id, message_id, inline_message_id, reply_markup, *a, **kw)
            item = find(chat_id, message_id)
            if not item:
                return True
            kind = getattr(media_obj, "type", "photo")
            obj = media_obj.media
            view, fid = pic(obj, kind)
            item.update(media=view, kind=kind, fid=fid)
            return edit(item, media_obj.caption, media_obj.parse_mode, reply_markup)
        return run
    wrap("edit_message_media", media_editor)

    def deleter(orig):
        def run(chat_id, message_id, *a, **kw):
            if not (isinstance(message_id, int) and message_id >= BASE):
                return orig(chat_id, message_id, *a, **kw)
            screens[chat_id] = [x for x in screen(chat_id) if x["id"] != message_id]
            return True
        return run
    wrap("delete_message", deleter)

    def answerer(orig):
        def run(callback_query_id, text=None, show_alert=None, *a, **kw):
            if not str(callback_query_id).startswith("web"):
                return orig(callback_query_id, text, show_alert, *a, **kw)
            if text:
                ctx.toast, ctx.alert = text, bool(show_alert)
            return True
        return run
    wrap("answer_callback_query", answerer)

    # ── запуск обработчиков бота ─────────────────────────────
    def sender(uid):
        u = users.find_one({"_id": uid}, {"username": 1, "first_name": 1}) or {}
        out = {"id": uid, "is_bot": False, "first_name": u.get("first_name") or "Игрок"}
        if u.get("username"):
            out["username"] = u["username"]
        return out

    def run(uid, update):
        ctx.uid, ctx.toast, ctx.alert = uid, None, False
        try:
            bot.process_new_updates([types.Update.de_json(dict(update, update_id=0))])
        finally:
            ctx.uid = None

    def incoming(uid, content):
        msg = dict({"message_id": next(seq), "date": int(time.time()), "chat": {"id": uid, "type": "private"},
                    "from": sender(uid)}, **content)
        run(uid, {"message": msg})

    def state(uid):
        waiting = bool(bot.next_step_backend.handlers.get(uid))
        out = []
        for x in screen(uid):
            out.append({k: x.get(k) for k in ("id", "text", "html", "kb", "media", "mine")})
        return jsonify({"messages": out, "waiting": waiting, "bot": bot_name(),
                        "toast": plain(getattr(ctx, "toast", None) or ""), "alert": getattr(ctx, "alert", False)})

    def locked(uid, fn):
        lock = locks.setdefault(uid, threading.Lock())
        if not lock.acquire(timeout=3):
            return jsonify({"error": "Подождите, выполняется прошлое действие"}), 429
        try:
            bot_name()
            ctx.toast, ctx.alert = None, False
            fn()
            return state(uid)
        finally:
            lock.release()

    @route("/api/console")
    def console(uid, u):
        return locked(uid, lambda: None)

    @route("/api/console/send", "POST")
    def console_send(uid, u):
        text = str(body().get("text", "")).strip()[:3000]
        if not text:
            return jsonify({"error": "Пустое сообщение"}), 400
        fresh = bool(body().get("fresh"))        # нажата кнопка меню: начинаем с чистого экрана

        def go():
            if fresh:
                screens[uid] = []
                bot.clear_step_handler_by_chat_id(uid)
            else:
                push(uid, text, mine=True)
            word = text.split()[0].split("@")[0].lower()
            if word in CHAT_ONLY:
                push(uid, "Эта игра идёт только в чате Telegram: нужен ответ на сообщение соперника.")
                return
            content = {"text": text}
            if text.startswith("/"):
                content["entities"] = [{"type": "bot_command", "offset": 0, "length": len(text.split()[0])}]
            incoming(uid, content)
        return locked(uid, go)

    @route("/api/console/click", "POST")
    def console_click(uid, u):
        d = body()
        try:
            item = find(uid, int(d.get("id")))
            row, col = int(d.get("r")), int(d.get("c"))
            if row < 0 or col < 0:
                raise IndexError
            data = item["kb"][row][col]["d"]     # только кнопки, которые бот действительно показал
        except (TypeError, ValueError, IndexError, KeyError):
            return jsonify({"error": "Кнопка устарела"}), 400

        def go():
            message = as_message(uid, item).json
            message["reply_markup"] = {"inline_keyboard": [
                [{"text": b["t"], "callback_data": b.get("d", "x")} for b in line] for line in item["kb"]]}
            run(uid, {"callback_query": {"id": f"web{next(seq)}", "from": sender(uid), "chat_instance": "web",
                                         "data": data, "message": message}})
        return locked(uid, go)

    @route("/api/console/upload", "POST")
    def console_upload(uid, u):
        f = request.files.get("file")
        if not f:
            return jsonify({"error": "Выберите файл"}), 400
        data = f.stream.read(MAX_UPLOAD + 1)
        if len(data) > MAX_UPLOAD:
            return jsonify({"error": "Файл больше 15 МБ"}), 400
        caption = request.form.get("caption", "")[:900]
        ext = (f.filename or "").rsplit(".", 1)[-1].lower()
        kind = ("document" if request.form.get("as_file") else "animation" if ext in ("gif",)
                else "video" if ext in ("mp4", "mov", "webm") else "photo" if ext in ("jpg", "jpeg", "png", "webp")
                else "document")

        def go():
            # файл один раз отправляется в чат с ботом: так Telegram выдаёт file_id, который нужен боту
            stream = io.BytesIO(data)
            stream.name = f.filename or ("file." + ext)
            sent = originals[kind](uid, stream, disable_notification=True)
            raw = sent.json
            real = next(k for k in ("photo", "animation", "video", "sticker", "document") if raw.get(k))
            try:
                bot.delete_message(uid, sent.message_id)
            except Exception:
                pass
            view, _ = pic(data, "video" if real in ("animation", "video") else "photo")
            push(uid, caption, media=view, mine=True)
            content = {real: raw[real]}
            if real == "animation" and raw.get("document"):
                content["document"] = raw["document"]
            if caption:
                content["caption"] = caption
            incoming(uid, content)
        return locked(uid, go)

    @route("/api/find")
    def find_player(uid, u):
        q = request.args.get("q", "").strip().lstrip("@")
        p = None
        if q.isdigit():
            p = users.find_one({"_id": int(q)})
        if not p and q:
            p = users.find_one({"nick_lower": q.lower()})
        if not p:
            return jsonify({"error": "Игрок не найден"}), 404
        return jsonify({"uid": p["_id"], "name": g["disp_name"](p)})
