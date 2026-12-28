# -*- coding: utf-8 -*-
"""
Вторая часть API сайта: весь /shop, чат-мессенджер, рамки профиля, чужие профили,
капсула, ячейки фарма, улучшения. Подключается из webapi.py, app.py не меняется.
"""
import random
import re
import threading
import time
import uuid

from flask import request, jsonify

CHAT_KEEP = 500            # сколько последних сообщений хранить
CHAT_DAYS = 7              # и не дольше стольких дней
CHAT_PAUSE = 1             # секунд между сообщениями
NOTIFY_PAUSE = 20          # не чаще одного уведомления одному игроку за столько секунд
WAIT_MAX = 20              # сколько секунд держать запрос в ожидании нового сообщения
WAITERS = 150              # больше стольких ожидающих — отвечаем сразу
REACTIONS = ["👍", "❤️", "🔥", "😂", "😮", "😢", "👎", "🎉"]
PACK = {}                  # кэш пака стикеров


def install(g, route, media, body, plain):
    users, db, bot, types = g["users"], g["db"], g["bot"], g["types"]
    chat, pack = db["web_chat"], db["web_pack"]

    # ── рамки: новый тип предмета. /items, /shopadmin и /passadmin видят его сами ──
    g["ITEM_KINDS"]["frame"] = "💠 Рамка аватарки"
    g["KIND_ICON"]["frame"] = "💠"
    g["COSMETIC_SLOT"]["frame"] = "frame"
    if "frame" not in g["MEDIA_REQUIRED_KINDS"]:
        g["MEDIA_REQUIRED_KINDS"] = tuple(g["MEDIA_REQUIRED_KINDS"]) + ("frame",)

    def fail(msg, code=400):
        return jsonify({"error": plain(msg)}), code

    def me_doc(uid):
        return users.find_one({"_id": uid}) or {}

    # ── кто это: имя, аватарка, рамка ────────────────────────
    def person(u):
        uid = u.get("_id")
        active = u.get("active") or {}
        fr = active.get("frame") or {}
        return {"uid": uid, "name": g["disp_name"](u), "level": u.get("level", 1), "vip": bool(u.get("is_vip")),
                "emoji": (active.get("emoji") or {}).get("emoji", ""),
                "ava": media(f"ava-{uid}", f"ava{uid}")["url"],
                "frame": media(f"frame-{uid}", fr.get("file_id"), fr.get("media_type", "photo"))}

    FIELDS = {"nick": 1, "first_name": 1, "username": 1, "level": 1, "is_vip": 1, "active": 1}

    def people(ids):
        return {u["_id"]: person(u) for u in users.find({"_id": {"$in": list(ids)}}, FIELDS)}

    @route("/api/whoami")
    def whoami(uid, u):
        return jsonify(dict(person(u), admin=uid == g["ADMIN_ID"]))

    @route("/api/player")
    def player(uid, u):
        try:
            pid = int(request.args.get("uid", 0))
        except ValueError:
            return fail("Игрок не найден", 404)
        p = users.find_one({"_id": pid})
        if not p:
            return fail("Игрок не найден", 404)
        active = p.get("active") or {}
        bg = active.get("bg") or {}
        if bg.get("file_id"):
            back = media(f"bg-{pid}", bg["file_id"], bg.get("media_type", "photo"))
        elif p.get("is_vip") and p.get("vip_background"):
            back = media(f"bg-{pid}", p["vip_background"], "photo" if p.get("vip_type") == "photo" else "animation")
        else:
            back = None
        clan = g["get_user_clan"](pid)
        return jsonify(dict(person(p), rp=p.get("rp", 0), wins=p.get("wins", 0), background=back,
                            title=(active.get("title") or {}).get("title", ""),
                            clan=None if not clan else {
                                "name": clan.get("name", ""), "level": g["clan_level"](clan),
                                "banner": media(f"clan-{clan['_id']}", clan.get("file_id"), clan.get("media_type", "photo"))}))

    @route("/api/web/top")
    def top(uid, u):
        field = request.args.get("field", "balance")
        if field not in ("balance", "level", "wins", "rp"):
            field = "balance"
        rows = users.find({}, dict(FIELDS, balance=1, wins=1, rp=1)).sort(field, -1).limit(20)
        return jsonify({"top": [dict(person(x), balance=round(float(x.get("balance", 0)), 2),
                                     wins=x.get("wins", 0), rp=x.get("rp", 0)) for x in rows]})

    # ── магазин: всё, что есть в /shop ───────────────────────
    def shop_state(uid):
        u = me_doc(uid)
        price = g["gold_price"]
        prices = {}
        for key, base in (("vip", g["VIP_ITEM_PRICE_GOLD"]), ("ice", g["GOLD_PER_ICE_N"]), ("jewel", g["GOLD_PER_JEWEL_N"])):
            p, d = price(base)
            prices[key] = {"price": p, "old": base if d else 0}
        pages = []
        for pg in g["shop_pages_list"]():
            items = []
            for i, it in enumerate(pg.get("items", [])):
                p, d = price(int(it["price"]), pg.get("discount", 0))
                items.append({"i": i, "label": it["label"], "kind": it["kind"], "price": p,
                              "old": int(it["price"]) if d else 0, "stock": it.get("stock")})
            fid = pg.get("file_id")
            pages.append({"id": pg["_id"], "title": pg["title"], "desc": pg.get("desc", ""), "items": items,
                          "media": media(f"page-{pg['_id']}", fid, pg.get("media_type", "photo")) if fid else None})
        stars = [{"n": n, "bonus": g["star_bonus_pct"](n), "ice": g["star_reward"]("ice", n)[1],
                  "jewel": g["star_reward"]("jewel", n)[1]} for n in g["STAR_PACKS"]]
        return {"gold": g["gold_get"](uid), "balance": round(float(u.get("balance", 0)), 2),
                "snow_jewels": round(float(u.get("snow_jewels", 0)), 2), "prices": prices,
                "cells": dict(g["CELL_PRICE"]), "capsule": g["CAPSULE_PRICE"],
                "has_capsule": bool((u.get("capsule") or {}).get("owned")),
                "pages": pages, "stars": stars, "bank": g["BANK_BOT_URL"],
                "rate": {"ice": g["STARS_ICE_RATE"], "jewel": g["STARS_JEWEL_RATE"]}}

    @route("/api/shop")
    def shop(uid, u):
        return jsonify(shop_state(uid))

    def int_of(value, lo, hi):
        try:
            n = int(value)
        except (TypeError, ValueError):
            return None
        return n if lo <= n <= hi else None

    @route("/api/shop/buy", "POST")
    def shop_buy(uid, u):
        d = body()
        what = d.get("what")
        if what == "vip":
            p, _ = g["gold_price"](g["VIP_ITEM_PRICE_GOLD"])
            ok, msg = g["shop_buy_gold"](uid, p, "vip", label="👑 VIP (предмет)")
            if ok:
                msg = "VIP в инвентаре. Откройте его и активируйте."
        elif what in ("ice", "jewel"):
            n = int_of(d.get("qty"), 1, 1_000_000)
            if not n:
                return fail("Количество от 1 до 1 000 000")
            base = g["GOLD_PER_ICE_N"] if what == "ice" else g["GOLD_PER_JEWEL_N"]
            p, _ = g["gold_price"](base * n)
            ok, msg = g["shop_buy_gold"](uid, p, what, qty=n, label=f"{n} {'ICE' if what == 'ice' else 'Jewel'}")
        elif what in ("cell_ice", "cell_jewel"):
            res = what.split("_")[1]
            price = g["CELL_PRICE"][res]
            r = users.update_one({"_id": uid, "balance": {"$gte": price}},
                                 {"$inc": {"balance": -price}, "$push": {"inventory": g["make_cell_item"](res)}})
            ok, msg = r.modified_count == 1, "Ячейка в инвентаре" if r.modified_count else f"Нужно {price} ICE"
        elif what == "cap":
            if (u.get("capsule") or {}).get("owned"):
                return fail("Капсула у вас уже есть")
            cost = g["CAPSULE_PRICE"]
            r = users.update_one({"_id": uid, "balance": {"$gte": cost}},
                                 {"$inc": {"balance": -cost}, "$set": {"capsule": {"owned": True, "level": 1, "last_farm": 0}}})
            ok, msg = r.modified_count == 1, "Капсула куплена" if r.modified_count else f"Нужно {cost} ICE"
        elif what == "page":
            pid = str(d.get("page", ""))
            pg = g["shop_pages"].find_one({"_id": pid})
            i = int_of(d.get("i"), 0, 10_000)
            if not pg or not pg.get("active", True) or i is None or i >= len(pg.get("items", [])):
                return fail("Товар недоступен")
            it = pg["items"][i]
            p, _ = g["gold_price"](int(it["price"]), pg.get("discount", 0))
            limited = it.get("stock") is not None
            if limited:
                r = g["shop_pages"].update_one({"_id": pid, f"items.{i}.stock": {"$gt": 0}}, {"$inc": {f"items.{i}.stock": -1}})
                if r.modified_count == 0:
                    return fail("Товар закончился")
            ok, msg = g["shop_buy_gold"](uid, p, it["kind"], qty=it.get("qty", 1), tpl_id=it.get("tpl"),
                                         ice=it.get("ice", 0), jewel=it.get("jewel", 0), label=it["label"])
            if not ok and limited:
                g["shop_pages"].update_one({"_id": pid}, {"$inc": {f"items.{i}.stock": 1}})
        else:
            return fail("Неизвестный товар")
        if not ok:
            return fail(msg)
        return jsonify(dict(shop_state(uid), message=plain(msg)))

    @route("/api/shop/stars", "POST")
    def shop_stars(uid, u):
        res = body().get("res")
        n = int_of(body().get("n"), 1, 10000)
        if res not in ("ice", "jewel") or not n:
            return fail("От 1 до 10000 звёзд")
        base, got = g["star_reward"](res, n)
        unit = f"{g['fmt'](got)} Snow Jewel" if res == "jewel" else f"{g['fmt'](got)} ICE"
        link = bot.create_invoice_link(
            title=unit[:32], description=f"{n} звёзд: {base} + бонус {g['star_bonus_pct'](n)}% = {unit}",
            payload=f"stars:{res}:{n}", provider_token="", currency="XTR",
            prices=[types.LabeledPrice(label=unit[:32], amount=n)])
        return jsonify({"link": link})

    # ── фарм: уровень, капсула, ячейки ───────────────────────
    def mine_state(uid):
        u = me_doc(uid)
        now = int(time.time())
        level = int(u.get("level", 1) or 1)
        cap = u.get("capsule") or {}
        out = {"balance": round(float(u.get("balance", 0)), 2), "snow_jewels": round(float(u.get("snow_jewels", 0)), 2),
               "level": level, "price": g["upgrade_price"](level), "capsule": None, "cells": []}
        if cap.get("owned"):
            lv = cap.get("level", 1)
            got, cd = g["capsule_stats"](lv)
            out["capsule"] = {"level": lv, "yield": got, "wait": max(0, cd - (now - cap.get("last_farm", 0))),
                              "price": g["capsule_upgrade_price"](lv + 1)}
        for res in ("ice", "jewel"):
            top_lv = g["cell_level_cap"](u, res)
            for i, lv in enumerate(g["cell_levels"](u, res)):
                out["cells"].append({"res": res, "i": i, "n": i + 2, "level": lv, "max": lv >= top_lv,
                                     "price": g["cell_upgrade_price"](res, lv)})
        return out

    @route("/api/mine")
    def mine(uid, u):
        return jsonify(mine_state(uid))

    @route("/api/mine", "POST")
    def mine_act(uid, u):
        act = body().get("act")
        if act == "level":
            level = int(u.get("level", 1) or 1)
            price = g["upgrade_price"](level)
            r = users.update_one({"_id": uid, "level": level, "balance": {"$gte": price}},
                                 {"$inc": {"balance": -price, "level": 1}})
            if not r.modified_count:
                return fail(f"Нужно {price} ICE")
            g["check_achievements"](uid)
        elif act in ("cap_farm", "cap_up"):
            cap = u.get("capsule") or {}
            if not cap.get("owned"):
                return fail("Сначала купите капсулу в магазине")
            lv = cap.get("level", 1)
            if act == "cap_farm":
                got, cd = g["capsule_stats"](lv)
                now = int(time.time())
                r = users.update_one({"_id": uid, "capsule.last_farm": {"$lte": now - cd}},
                                     {"$inc": {"snow_jewels": got}, "$set": {"capsule.last_farm": now}})
                if not r.modified_count:
                    return fail("Ещё рано")
            else:
                price = g["capsule_upgrade_price"](lv + 1)
                r = users.update_one({"_id": uid, "capsule.level": lv, "balance": {"$gte": price}},
                                     {"$inc": {"balance": -price, "capsule.level": 1}})
                if not r.modified_count:
                    return fail(f"Нужно {price} ICE")
        elif act == "cell_up":
            res, i = body().get("res"), int_of(body().get("i"), 0, 10)
            if res not in ("ice", "jewel") or i is None:
                return fail("Ячейка не найдена")
            lv = g["cell_levels"](u, res)
            if i >= len(lv):
                return fail("Ячейка не найдена")
            if lv[i] >= g["cell_level_cap"](u, res):
                return fail("Сначала улучшите основную")
            price = g["cell_upgrade_price"](res, lv[i])
            if (u.get("cell_levels") or {}).get(res) != lv:
                users.update_one({"_id": uid}, {"$set": {f"cell_levels.{res}": lv}})
            r = users.update_one({"_id": uid, "balance": {"$gte": price}, f"cell_levels.{res}.{i}": lv[i]},
                                 {"$inc": {"balance": -price, f"cell_levels.{res}.{i}": 1}})
            if not r.modified_count:
                return fail(f"Нужно {price} ICE")
        else:
            return fail("Неизвестное действие")
        return jsonify(mine_state(uid))

    @route("/api/use", "POST")
    def use_item(uid, u):
        """Активация ячейки фарма и смена ника предметом ID Changer."""
        d = body()
        item = next((x for x in u.get("inventory") or [] if isinstance(x, dict) and x.get("iid") and x.get("iid") == d.get("iid")), None)
        kind = str((item or {}).get("cosmetic") or "")
        iid = (item or {}).get("iid")
        if kind.startswith("farm_cell_"):
            res = kind.rsplit("_", 1)[1]
            cap = (g["MAX_ICE_CELLS"] if res == "ice" else g["MAX_JEWEL_CELLS"]) - 1
            if res == "jewel" and not (u.get("capsule") or {}).get("owned"):
                return fail("Сначала купите капсулу")
            field = f"farm_cells.{res}"
            cur = int((u.get("farm_cells") or {}).get(res, 0) or 0)
            if cur >= cap:
                return fail(f"Уже максимум ячеек: {cap}")
            lv = g["cell_levels"](u, res) + [1]
            cond = {field: cur} if cur > 0 else {"$or": [{field: {"$exists": False}}, {field: 0}]}
            r = users.update_one({"_id": uid, "inventory.iid": iid, **cond},
                                 {"$set": {field: cur + 1, f"cell_levels.{res}": lv}, "$pull": {"inventory": {"iid": iid}}})
            return jsonify({"message": "Ячейка активирована"}) if r.modified_count else fail("Попробуйте ещё раз")
        if kind == "id_changer":
            nick = str(d.get("nick", "")).strip()
            ok, err = g["validate_nick"](nick)
            if not ok:
                return fail(err)
            other = users.find_one({"nick_lower": nick.lower()}, {"_id": 1})
            if other and other["_id"] != uid:
                return fail("Этот ник уже занят")
            r = users.update_one({"_id": uid, "inventory.iid": iid},
                                 {"$set": {"nick": nick, "nick_lower": nick.lower()}, "$pull": {"inventory": {"iid": iid}}})
            return jsonify({"message": "Ник изменён"}) if r.modified_count else fail("Предмет недоступен")
        return fail("Этот предмет не используется здесь")

    @route("/api/cards/upgrade", "POST")
    def card_up(uid, u):
        cid = body().get("id")
        cards = u.get("cards") or []
        idx = next((i for i, x in enumerate(cards) if x.get("id") == cid), None)
        if idx is None:
            return fail("Карта не найдена", 404)
        ice, jewel, maxed = g["card_upgrade_cost"](cards[idx])
        if maxed:
            return fail("Уже максимальный уровень")
        q = {"_id": uid, "cards": {"$elemMatch": {"id": cid, "level": cards[idx]["level"]}},
             "balance": {"$gte": ice}}
        if jewel:
            q["snow_jewels"] = {"$gte": jewel}
        r = users.update_one(q, {"$inc": {"balance": -ice, "snow_jewels": -jewel, "cards.$.level": 1}})
        if not r.modified_count:
            return fail(f"Нужно {ice} ICE" + (f" и {jewel} Jewel" if jewel else ""))
        return jsonify({"message": "Карта улучшена"})

    @route("/api/cards/convert", "POST")
    def card_conv(uid, u):
        cid = body().get("id")
        card = next((x for x in u.get("cards") or [] if x.get("id") == cid), None)
        if not card:
            return fail("Карта не найдена", 404)
        value = g["card_convert_value"](card)
        up = {"$pull": {"cards": {"id": cid}}, "$inc": {"snow_jewels": value}}
        if u.get("active_card_id") == cid:
            up["$set"] = {"active_card_id": None}
        r = users.update_one({"_id": uid, "cards.id": cid}, up)
        return jsonify({"message": f"+{value} Jewel"}) if r.modified_count else fail("Карта не найдена", 404)

    # ── пак стикеров / гифок / премиум-эмодзи (наполняет админ командой /setpack) ──
    def pack_all():
        if time.time() - PACK.get("at", 0) > 20:
            PACK["rows"] = {x["_id"]: x for x in pack.find().sort("added", 1)}
            PACK["at"] = time.time()
        return PACK["rows"]

    def pack_view(x):
        out = {"id": x["_id"], "t": x["t"], "kind": x["kind"], "prem": bool(x.get("prem")),
               "url": media(f"pk-{x['_id']}", x["file_id"], "photo")["url"]}
        if x.get("thumb"):
            out["thumb"] = media(f"pt-{x['_id']}", x["thumb"], "photo")["url"]
        return out

    g["web_pack_file"] = lambda kind, key: (pack_all().get(key) or {}).get("thumb" if kind == "pt" else "file_id")

    @route("/api/chat/pack")
    def chat_pack(uid, u):
        return jsonify({"items": [pack_view(x) for x in pack_all().values()], "reactions": REACTIONS,
                        "vip": bool(u.get("is_vip"))})

    def add_pack(t, file_id, unique, kind, thumb=None, prem=False):
        if pack.find_one({"unique": unique}):
            return 0
        pack.insert_one({"_id": uuid.uuid4().hex[:8], "unique": unique, "t": t, "file_id": file_id, "kind": kind,
                         "thumb": thumb, "prem": prem, "added": time.time()})
        PACK["at"] = 0
        return 1

    def add_sticker(st, t, prem):
        kind = "tgs" if st.is_animated else "video" if st.is_video else "img"
        thumb = getattr(st, "thumbnail", None) or getattr(st, "thumb", None)
        return add_pack(t, st.file_id, st.file_unique_id, kind, thumb.file_id if thumb else None, prem)

    def add_set(name, prem):
        s = bot.get_sticker_set(name)
        t = "emoji" if getattr(s, "sticker_type", "") == "custom_emoji" else "sticker"
        return sum(add_sticker(st, t, prem or t == "emoji") for st in s.stickers[:100])

    def pack_step(m, prem):
        try:
            if g["adm_cancelled"](m):
                return bot.send_message(m.chat.id, "✅ Готово.")
            text = (m.text or "").strip()
            link = re.search(r"t\.me/(?:addstickers|addemoji)/(\w+)", text)
            ids = [e.custom_emoji_id for e in (m.entities or []) if e.type == "custom_emoji"]
            n = None
            if link:
                n = add_set(link.group(1), prem)
            elif ids:
                n = sum(add_sticker(st, "emoji", True) for st in bot.get_custom_emoji_stickers(ids))
            elif m.content_type == "sticker":
                n = add_sticker(m.sticker, "sticker", prem)
            elif m.content_type == "animation":
                a = m.animation
                thumb = getattr(a, "thumbnail", None) or getattr(a, "thumb", None)
                n = add_pack("gif", a.file_id, a.file_unique_id, "video", thumb.file_id if thumb else None, prem)
            reply = "Не понял. Пришлите стикер, гиф, ссылку на набор или премиум-эмодзи." if n is None else f"➕ Добавлено: {n}. Шлите ещё."
        except Exception as e:
            g["logger"].warning(f"setpack: {e}")
            reply = "❌ Не получилось добавить. Проверьте ссылку."
        g["adm_ask"](m.chat.id, reply, pack_step, prem)

    @bot.message_handler(commands=["setpack"])
    def setpack_cmd(m):
        if m.from_user.id != g["ADMIN_ID"]:
            return
        arg = (m.text or "").split()[1:]
        if arg[:1] == ["clear"]:
            pack.delete_many({})
            PACK["at"] = 0
            return bot.send_message(m.chat.id, "🗑 Пак очищен.")
        prem = arg[:1] == ["vip"]
        g["adm_ask"](m.chat.id, "💬 <b>Пак чата</b>" + (" (только для VIP)" if prem else "") +
                     "\nПришлите стикер, гиф, ссылку t.me/addstickers/… или t.me/addemoji/…, либо премиум-эмодзи."
                     "\nЭмодзи из наборов всегда только для VIP.", pack_step, prem)

    # обработчик должен стоять раньше «неизвестной команды»
    bot.message_handlers.insert(0, bot.message_handlers.pop())

    # ── чат ──────────────────────────────────────────────────
    def cleanup():
        chat.delete_many({"ts": {"$lt": time.time() - CHAT_DAYS * 86400}})
        old = list(chat.find({}, {"ts": 1}).sort("ts", -1).skip(CHAT_KEEP).limit(1))
        if old:
            chat.delete_many({"ts": {"$lte": old[0]["ts"]}})

    def view(rows, uid):
        who = people({r["uid"] for r in rows})
        items = pack_all()
        out = []
        for r in rows:
            m = {"id": r["_id"], "uid": r["uid"], "ts": r["ts"], "upd": r["upd"], "deleted": bool(r.get("deleted"))}
            if not m["deleted"]:
                p = who.get(r["uid"]) or {"name": "Игрок", "level": 1}
                item = items.get(r.get("media"))
                m.update(who=p, type=r.get("type", "text"), text=r.get("text", ""), reply=r.get("reply"),
                         media=pack_view(item) if item else None,
                         react=[{"key": k, "n": len(v), "mine": uid in v} for k, v in (r.get("react") or {}).items() if v])
            out.append(m)
        return out

    changed = threading.Condition()
    version = [0]
    waiting = [0]

    def wake():
        with changed:
            version[0] += 1
            changed.notify_all()

    def chat_get(uid, u):
        try:
            after = float(request.args.get("after", 0))
            wait = min(WAIT_MAX, max(0.0, float(request.args.get("wait", 0))))
        except ValueError:
            after, wait = 0, 0
        q = {"upd": {"$gt": after}}
        if after and wait:
            with changed:
                seen = version[0]
                if waiting[0] < WAITERS and not chat.find_one(q, {"_id": 1}):
                    waiting[0] += 1
                    try:
                        changed.wait_for(lambda: version[0] != seen, timeout=wait)
                    finally:
                        waiting[0] -= 1
        if not after:
            q["deleted"] = {"$ne": True}
        rows = list(chat.find(q).sort("ts", -1).limit(60))[::-1]
        return jsonify({"messages": view(rows, uid), "now": max([r["upd"] for r in rows], default=after or time.time() - 1),
                        "admin": uid == g["ADMIN_ID"]})

    notified = {}

    def notify(target, text):
        now = time.time()
        if now - notified.get(target, 0) < NOTIFY_PAUSE:
            return
        notified[target] = now

        def run():
            try:
                kb = None
                url = g["WEBAPP_URL"]
                if url.startswith("https://"):
                    kb = types.InlineKeyboardMarkup()
                    kb.add(types.InlineKeyboardButton("💬 Открыть чат", web_app=types.WebAppInfo(url=url + ("&" if "?" in url else "?") + "p=chat")))
                bot.send_message(target, text, reply_markup=kb)
            except Exception as e:
                g["logger"].info(f"notify {target}: {e}")
        threading.Thread(target=run, daemon=True).start()

    def preview(r):
        if r.get("type") == "sticker":
            return "стикер"
        if r.get("type") == "gif":
            return "GIF"
        return re.sub(r"\[ce:\w+\]", "✨", r.get("text", ""))[:80]

    def chat_post(uid, u):
        d = body()
        kind = d.get("type", "text")
        vip = bool(u.get("is_vip")) or uid == g["ADMIN_ID"]
        items = pack_all()
        row = {"_id": uuid.uuid4().hex[:12], "uid": uid, "type": kind}
        if kind == "text":
            text = str(d.get("text", "")).strip()[:500]
            if not text:
                return fail("Пустое сообщение")
            used = re.findall(r"\[ce:(\w+)\]", text)
            if used and not vip:
                return fail("Премиум эмодзи — только для VIP", 403)
            if len(used) > 20:
                return fail("Слишком много эмодзи")
            row["text"] = text
        elif kind in ("sticker", "gif"):
            item = items.get(str(d.get("media", "")))
            if not item or item["t"] != kind:
                return fail("Нет такого в паке")
            if item.get("prem") and not vip:
                return fail("Только для VIP", 403)
            row["media"] = item["_id"]
        else:
            return fail("Неизвестный тип")
        now = time.time()
        res = users.update_one(
            {"_id": uid, "$or": [{"web_chat_ts": {"$exists": False}}, {"web_chat_ts": {"$lt": now - CHAT_PAUSE}}]},
            {"$set": {"web_chat_ts": now}})
        if res.modified_count == 0:
            return fail("Не так быстро", 429)
        name = g["disp_name"](u)
        answered = None
        if d.get("reply"):
            src = chat.find_one({"_id": str(d["reply"]), "deleted": {"$ne": True}})
            if src:
                who = users.find_one({"_id": src["uid"]}, FIELDS) or {}
                row["reply"] = {"id": src["_id"], "uid": src["uid"], "name": g["disp_name"](who), "text": preview(src)}
                answered = src["uid"]
        row.update(ts=now, upd=now)
        chat.insert_one(row)
        wake()
        if answered and answered != uid:
            notify(answered, f"💬 {name} ответил вам в чате:\n{preview(row)}")
        for nick in set(re.findall(r"@([^\W_]{3,20})", row.get("text", ""))[:5]):
            t = users.find_one({"nick_lower": nick.lower()}, {"_id": 1})
            if t and t["_id"] not in (uid, answered):
                notify(t["_id"], f"📣 {name} упомянул вас в чате:\n{preview(row)}")
        if random.random() < 0.05:
            cleanup()
        return jsonify({"success": True, "message": view([row], uid)[0]})

    g["app"].add_url_rule("/api/chat", "web_GET_chat", _wrap(g, chat_get), methods=["GET"])
    g["app"].add_url_rule("/api/chat", "web_POST_chat", _wrap(g, chat_post), methods=["POST"])

    @route("/api/chat/react", "POST")
    def chat_react(uid, u):
        d = body()
        key = str(d.get("key", ""))
        item = pack_all().get(key[3:]) if key.startswith("ce:") else None
        if key not in REACTIONS:
            if not item or item["t"] != "emoji":
                return fail("Нет такой реакции")
            if not (u.get("is_vip") or uid == g["ADMIN_ID"]):
                return fail("Премиум реакции — только для VIP", 403)
        r = chat.find_one({"_id": str(d.get("id", "")), "deleted": {"$ne": True}})
        if not r:
            return fail("Сообщение не найдено", 404)
        had = uid in (r.get("react") or {}).get(key, [])
        # один игрок — одна реакция на сообщение, как в Telegram без Premium
        react = {k: [x for x in v if x != uid] for k, v in (r.get("react") or {}).items()}
        if not had:
            react.setdefault(key, []).append(uid)
        chat.update_one({"_id": r["_id"]}, {"$set": {"react": {k: v for k, v in react.items() if v}, "upd": time.time()}})
        wake()
        return jsonify({"success": True})

    @route("/api/chat/delete", "POST")
    def chat_delete(uid, u):
        q = {"_id": str(body().get("id", ""))}
        if uid != g["ADMIN_ID"]:
            q["uid"] = uid
        r = chat.update_one(q, {"$set": {"deleted": True, "upd": time.time()},
                                "$unset": {"text": "", "react": "", "media": "", "reply": ""}})
        wake()
        return jsonify({"success": True}) if r.modified_count else fail("Нельзя удалить", 403)


def _wrap(g, fn):
    """Та же проверка входа, что и у route(), для адреса с двумя методами."""
    def handler():
        try:
            uid, err, code = g["get_uid_from_request"]()
            if err:
                return err, code
            u = g["users"].find_one({"_id": uid})
            if not u:
                return jsonify({"error": "User not found"}), 404
            return fn(uid, u)
        except Exception as e:
            g["logger"].error(f"webmore {fn.__name__}: {e}")
            return jsonify({"error": "Server error"}), 500
    return handler
