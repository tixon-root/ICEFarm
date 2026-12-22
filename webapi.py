# -*- coding: utf-8 -*-
"""
Дополнительные запросы для сайта (Mini App): кейсы, инвентарь, пасс, задания, чат.
Команды и логика бота не меняются: всё берётся из готовых функций app.py.

Подключение — две строки в app.py перед «# ---------- RUN ----------»:
    import webapi
    webapi.install(globals())
"""
import html
import os
import random
import re
import threading
import time
from datetime import datetime, timedelta, timezone

from flask import request, jsonify, send_file

# Ежедневные задания: id, название, поле в профиле, сколько нужно, награда ICE.
# Это НОВАЯ награда в игре — меняйте числа под свою экономику.
TASKS = [
    ("farm",  "Пофармить 2 раза",    "farm_count",   2, 10),
    ("wins",  "Выиграть 3 боя",      "wins",         3, 10),
    ("burn",  "Сжечь 10 ICE",        "total_burned", 10, 5),
]
TZ = timezone(timedelta(hours=6))   # новый день по Бишкеку
CHAT_PAUSE = 2                      # секунд между сообщениями одного игрока
DUELS_PER_DAY = 10                  # боёв с противником в сутки (RP и победы, без ставок ICE)
DUELS = {}                          # текущие бои: uid -> состояние
DUEL_LOCK = threading.Lock()


def plain(text):
    """Убирает HTML-разметку из сообщений бота."""
    return html.unescape(re.sub(r"<[^>]+>", "", str(text or "")))


def install(g):
    app, users, db = g["app"], g["users"], g["db"]
    chat = db["web_chat"]
    try:
        chat.create_index("ts")
    except Exception as e:
        g["logger"].warning(f"web_chat index: {e}")

    def route(path, method="GET"):
        """Проверка подписи Telegram + профиль игрока для каждого запроса."""
        def wrap(fn):
            def view():
                try:
                    uid, err, code = g["get_uid_from_request"]()
                    if err:
                        return err, code
                    u = users.find_one({"_id": uid})
                    if not u:
                        return jsonify({"error": "User not found"}), 404
                    return fn(uid, u)
                except Exception as e:
                    g["logger"].error(f"webapi {path}: {e}")
                    return jsonify({"error": "Server error"}), 500
            app.add_url_rule(path, f"web_{method}_{path}", view, methods=[method])
            return fn
        return wrap

    # Забаненные в боте не должны играть и через сайт
    @app.before_request
    def block_banned():
        if request.method == "OPTIONS" or not request.path.startswith("/api/"):
            return None
        if not request.headers.get("X-Init-Data"):
            return None
        uid, err, _ = g["get_uid_from_request"]()
        if not err and uid != g["ADMIN_ID"] and g["is_banned_uid"](uid):
            return jsonify({"error": "Вы заблокированы"}), 403
        return None

    # ── профиль: игровой ник и сезонный пасс ─────────────────
    @route("/api/me")
    def me(uid, u):
        cfg = g["pass_cfg"]()
        burned, rank, _ = g["pass_state"](u, cfg)
        ranks = cfg.get("ranks", [])
        banner = str(cfg.get("banner") or "")
        return jsonify({"nick": g["disp_name"](u), "pass": {
            "name": cfg.get("name", "Season Pass"), "rank": rank, "ranks": len(ranks),
            "burned": round(burned, 2), "total": ranks[-1]["need"] if ranks else 0,
            "banner": banner if banner.startswith("https://") and cfg.get("banner_type", "photo") == "photo" else "",
        }})

    # ── кейсы ────────────────────────────────────────────────
    def case_state(uid):
        u = users.find_one({"_id": uid}) or {}
        owned = u.get("cases") or {}
        return {
            "cases": [{"key": k, "name": v["name"], "owned": int(owned.get(k, 0)),
                       "price": g["CASE_PRICES"].get(k, 0)} for k, v in g["CASE_TYPES"].items()],
            "balance": round(float(u.get("balance", 0)), 2),
            "snow_jewels": round(float(u.get("snow_jewels", 0)), 2),
        }

    @route("/api/cases")
    def cases(uid, u):
        return jsonify(case_state(uid))

    def body():
        return request.get_json(silent=True) or {}

    @route("/api/cases/buy", "POST")
    def buy(uid, u):
        ok, msg = g["buy_case_for_user"](uid, body().get("type"))
        if not ok:
            return jsonify({"error": plain(msg)}), 400
        return jsonify(case_state(uid))

    @route("/api/cases/open", "POST")
    def open_(uid, u):
        data = body()
        ctype = data.get("type")
        if ctype not in g["CASE_TYPES"]:
            return jsonify({"error": "Неизвестный кейс"}), 400
        try:
            count = max(1, min(10, int(data.get("count", 1))))
        except (TypeError, ValueError):
            count = 1
        results, error = [], ""
        for _ in range(count):
            ok, msg, card = g["open_case_for_user"](uid, ctype)
            if not ok:
                error = plain(msg)
                break
            name, hp, dmg, _, _ = g["card_stats"](card)
            tier = g["card_tier"](card)
            dup = "повторка" in msg
            results.append({
                "kind": card["kind"], "key": card["key"], "level": card["level"], "name": name, "tier": tier, "atk": dmg, "hp": hp,
                "rarity": g["CARD_RARITY_NAME"].get(tier, ""), "dup": dup,
                "jewel": g["card_convert_value"](card) if dup else 0,
            })
        if not results:
            return jsonify({"error": error or "Не удалось открыть"}), 400
        g["check_achievements"](uid)
        return jsonify(dict(case_state(uid), results=results, note=error))

    @app.route("/api/card_img/<kind>/<key>/<int:level>")
    def card_img(kind, key, level):
        known = g["CARD_DATA"] if kind == "mob" else g["CLASS_DATA"] if kind == "class" else {}
        if key not in known or not 1 <= level <= 99:
            return "", 404
        path = g["card_image_path"]({"kind": kind, "key": key, "level": level})
        if not os.path.isfile(path):
            return "", 404
        return send_file(path, max_age=86400)

    # ── инвентарь (только просмотр) ──────────────────────────
    @route("/api/inventory")
    def inventory(uid, u):
        active = {v.get("iid") for v in (u.get("active") or {}).values() if isinstance(v, dict)}
        groups = {}
        for it in u.get("inventory") or []:
            if not isinstance(it, dict):
                continue
            iid = it.get("iid")
            key = ("i", iid) if iid else ("g", it.get("name"), it.get("rarity"), it.get("pick_key"))
            if key in groups:
                groups[key]["n"] += 1
            else:
                groups[key] = {"cat": g["inv_category"](it), "rarity": it.get("rarity") or "",
                               "name": str(it.get("name", "?")), "n": 1, "on": bool(iid and iid in active)}
        order = g["INV_RARITY_ORDER"]
        items = sorted(groups.values(), key=lambda x: (order.get(x["rarity"], 3), x["name"].lower()))
        cats = [{"key": k, "name": n} for k, _, n in g["INV_CATS"] if k != "all"]
        return jsonify({"cats": cats, "items": items})

    # ── ежедневные задания ───────────────────────────────────
    def day_state(uid, u):
        day = datetime.now(TZ).strftime("%Y-%m-%d")
        state = u.get("web_daily") or {}
        if state.get("date") != day:
            fresh = {"date": day, "claimed": [],
                     "base": {f: float(u.get(f, 0) or 0) for _, _, f, _, _ in TASKS}}
            users.update_one({"_id": uid, "web_daily.date": {"$ne": day}}, {"$set": {"web_daily": fresh}})
            u = users.find_one({"_id": uid})
            state = u["web_daily"]
        out = []
        for tid, title, field, need, reward in TASKS:
            progress = max(0, float(u.get(field, 0) or 0) - state["base"].get(field, 0))
            out.append({"id": tid, "title": title, "need": need, "reward": reward,
                        "progress": round(min(progress, need), 2), "done": progress >= need,
                        "claimed": tid in state.get("claimed", [])})
        return state["date"], out

    @route("/api/daily")
    def daily(uid, u):
        return jsonify({"tasks": day_state(uid, u)[1]})

    @route("/api/daily/claim", "POST")
    def claim(uid, u):
        day, tasks = day_state(uid, u)
        task = next((t for t in tasks if t["id"] == body().get("id")), None)
        if not task or not task["done"]:
            return jsonify({"error": "Задание ещё не выполнено"}), 400
        # атомарно: награду нельзя забрать дважды
        res = users.update_one(
            {"_id": uid, "web_daily.date": day, "web_daily.claimed": {"$ne": task["id"]}},
            {"$addToSet": {"web_daily.claimed": task["id"]}, "$inc": {"balance": task["reward"]}})
        if res.modified_count == 0:
            return jsonify({"error": "Награда уже получена"}), 400
        nu = users.find_one({"_id": uid}) or {}
        return jsonify({"reward": task["reward"], "new_balance": round(float(nu.get("balance", 0)), 2)})

    # ── общий чат ────────────────────────────────────────────
    @route("/api/chat")
    def chat_get(uid, u):
        try:
            after = float(request.args.get("after", 0))
        except ValueError:
            after = 0
        rows = list(chat.find({"ts": {"$gt": after}}, {"_id": 0, "web_ts": 0}).sort("ts", -1).limit(50))
        return jsonify({"messages": rows[::-1]})

    @route("/api/chat", "POST")
    def chat_post(uid, u):
        text = str(body().get("text", "")).strip()[:300]
        if not text:
            return jsonify({"error": "Пустое сообщение"}), 400
        if g["is_bad_text"](text):
            return jsonify({"error": "Сообщение не прошло фильтр"}), 400
        now = time.time()
        res = users.update_one(
            {"_id": uid, "$or": [{"web_chat_ts": {"$exists": False}}, {"web_chat_ts": {"$lt": now - CHAT_PAUSE}}]},
            {"$set": {"web_chat_ts": now}})
        if res.modified_count == 0:
            return jsonify({"error": "Не так быстро"}), 429
        chat.insert_one({"uid": uid, "name": g["disp_name"](u), "level": u.get("level", 1),
                         "text": text, "ts": now})
        return jsonify({"success": True})

    # ── бой с противником ────────────────────────────────────
    def card_view(card):
        name, hp, dmg, _, rng = g["card_stats"](card)
        return {"kind": card["kind"], "key": card["key"], "level": card["level"], "name": name,
                "tier": g["card_tier"](card), "hp": hp, "max_hp": hp, "atk": dmg, "rng": rng}

    def duel_public(d):
        return {"name": d["name"], "rp": d["rp"], "me": d["me"], "foe": d["foe"], "started": d["started"]}

    def today():
        return datetime.now(TZ).strftime("%Y-%m-%d")

    def duels_left(u):
        st = u.get("web_duel") or {}
        return DUELS_PER_DAY - (st.get("count", 0) if st.get("date") == today() else 0)

    @route("/api/duel")
    def duel_state(uid, u):
        card = g["get_active_card"](uid)
        d = DUELS.get(uid)
        return jsonify({"card": card_view(card) if card else None, "left": max(0, duels_left(u)),
                        "duel": duel_public(d) if d else None})

    @route("/api/duel/find", "POST")
    def duel_find(uid, u):
        card = g["get_active_card"](uid)
        if not card:
            return jsonify({"error": "Нет карточки. Сначала откройте кейс."}), 400
        with DUEL_LOCK:
            d = DUELS.get(uid)
            if d and d["started"]:          # начатый бой нельзя бросить и взять другого
                return jsonify({"duel": duel_public(d)})
            if duels_left(u) <= 0:
                return jsonify({"error": "На сегодня бои закончились"}), 400
            rows = list(users.find({"_id": {"$ne": uid}, "banned": {"$ne": True}, "cards.0": {"$exists": True}},
                                   {"nick": 1, "first_name": 1, "username": 1, "rp": 1, "cards": 1, "active_card_id": 1}).limit(500))
            if not rows:
                return jsonify({"error": "Пока нет соперников с карточками"}), 400
            rows.sort(key=lambda x: abs(x.get("rp", 0) - u.get("rp", 0)))
            foe = random.choice(rows[:10])
            foe_card = next((c for c in foe["cards"] if c["id"] == foe.get("active_card_id")), foe["cards"][0])
            d = DUELS[uid] = {"name": g["disp_name"](foe), "rp": foe.get("rp", 0),
                              "me": card_view(card), "foe": card_view(foe_card), "started": False}
            return jsonify({"duel": duel_public(d)})

    def hit(a, b):
        dmg = a["atk"] if a["rng"] is None else random.randint(max(0, a["atk"] - a["rng"]), a["atk"] + a["rng"])
        dmg = max(0, int(dmg))
        b["hp"] = max(0, b["hp"] - dmg)
        return dmg

    @route("/api/duel/attack", "POST")
    def duel_attack(uid, u):
        with DUEL_LOCK:
            d = DUELS.get(uid)
            if not d:
                return jsonify({"error": "Сначала найдите противника"}), 400
            if not d["started"]:
                if duels_left(u) <= 0:
                    return jsonify({"error": "На сегодня бои закончились"}), 400
                users.update_one({"_id": uid}, {"$set": {"web_duel": {"date": today(), "count": DUELS_PER_DAY - duels_left(u) + 1}}})
                d["started"] = True
            dealt, taken, result = hit(d["me"], d["foe"]), 0, None
            if d["foe"]["hp"] <= 0:
                result = "win"
            else:
                taken = hit(d["foe"], d["me"])
                if d["me"]["hp"] <= 0:
                    result = "lose"
            if result:
                DUELS.pop(uid, None)
        if result:   # те же RP и победы, что в боте за Fight; соперник ничего не теряет
            inc = {"wins": 1, "rp": g["RP_WIN"]} if result == "win" else {"rp": g["RP_LOSS"]}
            users.update_one({"_id": uid}, {"$inc": inc})
            g["check_achievements"](uid)
        nu = users.find_one({"_id": uid}) or {}
        return jsonify({"dealt": dealt, "taken": taken, "me": d["me"], "foe": d["foe"], "result": result,
                        "wins": nu.get("wins", 0), "rp": nu.get("rp", 0), "left": max(0, duels_left(nu))})

    # ── боссы (та же логика, что у «👹 Боссы» в боте) ────────
    def boss_view(uid, u, inst):
        cards, mx, _ = g["boss_squad"](u)
        now, k = int(time.time()), str(uid)
        pool = (inst.get("pool") or {}).get(k, mx)
        rec = int((inst.get("rec") or {}).get(k, 0))
        if rec <= now and pool <= 0:
            pool = mx
        cd = int((inst.get("last") or {}).get(k, 0) + float(inst.get("atk_cd_min", 0) or 0) * 60)
        top, _ = g["boss_top"](inst)
        names = g["user_names"]([x[0] for x in top])
        media = str(inst.get("media") or "")
        return {"id": inst["_id"], "scope": inst["scope"], "name": inst["name"],
                "hp": max(0, inst["hp"]), "hp_max": inst["hp_max"], "left": max(0, inst["end_ts"] - now),
                "squad": pool, "squad_max": mx, "cards": len(cards), "wait": max(0, rec - now, cd - now),
                "my": int((inst.get("dmg") or {}).get(k, 0)),
                "top": [{"name": names.get(t, str(t)), "dmg": v} for t, v in top],
                "media": media if media.startswith("https://") else "",
                "media_type": inst.get("media_type", "photo")}

    @route("/api/bosses")
    def bosses(uid, u):
        clan = g["get_user_clan"](uid)
        found = [g["boss_active"]("world"), g["boss_active"]("clan", clan["_id"]) if clan else None]
        now = time.time()
        return jsonify({"bosses": [boss_view(uid, u, i) for i in found if i and i["end_ts"] > now]})

    @route("/api/bosses/attack", "POST")
    def boss_hit(uid, u):
        iid = str(body().get("id", ""))
        ok, text, final = g["boss_attack"](iid, uid)
        if not ok:
            return jsonify({"error": plain(text)}), 400
        if final:   # раздача наград идёт долго — в фоне
            threading.Thread(target=g["boss_finalize"], args=(final,), daemon=True).start()
        return jsonify({"text": plain(text), "killed": bool(final)})

    # ── турнир и клановый бой (просмотр; атака — в боте) ─────
    @route("/api/tournament")
    def tournament(uid, u):
        now = int(time.time())
        t, clan = g["t_current"](), g["get_user_clan"](uid)
        info = None
        if t:
            info = {"name": t.get("name", "Турнир"), "status": t.get("status"), "phase": t.get("phase"),
                    "left": max(0, int(t.get("phase_end") or 0) - now), "clans": len(t.get("clans", [])),
                    "joined": bool(clan and clan["_id"] in t.get("clans", []))}
        battle = None
        b = g["clan_battles"].find_one({"status": "active", "end_ts": {"$gt": now},
                                        "$or": [{"ra.uid": uid}, {"rb.uid": uid}]})
        if b:
            side = "a" if any(x["uid"] == uid for x in b["ra"]) else "b"
            other = "b" if side == "a" else "a"
            mine = next(x for x in b["r" + side] if x["uid"] == uid)
            names = {c["_id"]: c.get("name", "?") for c in g["clans"].find({"_id": {"$in": [b["a"], b["b"]]}})}
            battle = {"kind": {"war": "Клановая война", "ranked": "Рейтинговая война"}.get(b.get("tid"), "Бой турнира"),
                      "us": names.get(b[side], "?"), "them": names.get(b[other], "?"),
                      "score": b["s" + side], "their": b["s" + other],
                      "attack": mine.get("att") == 1, "left": max(0, b["end_ts"] - now)}
        return jsonify({"tournament": info, "battle": battle})

    # ── пасс ─────────────────────────────────────────────────
    @route("/api/pass")
    def season_pass(uid, u):
        g["pass_sync"](uid)                       # как в боте: выдаёт неполученные награды
        u = users.find_one({"_id": uid})
        cfg = g["pass_cfg"]()
        burned, _, _ = g["pass_state"](u, cfg)

        def reward(r):
            return plain(g["reward_text"](r)) if r and r.get("type") not in (None, "none") else ""
        return jsonify({"name": cfg.get("name", ""), "desc": cfg.get("desc", ""), "burned": round(burned, 2),
                        "vip": bool(u.get("is_vip")),
                        "ranks": [{"need": r["need"], "reward": reward(r.get("reward")), "bonus": reward(r.get("vip")),
                                   "done": burned >= r["need"]} for r in cfg.get("ranks", [])]})

    # ── друзья и клан ────────────────────────────────────────
    bot_name = {}

    @route("/api/social")
    def social(uid, u):
        if not bot_name:
            bot_name["u"] = g["bot"].get_me().username
        friends = [{"name": g["disp_name"](f), "level": f.get("level", 1)}
                   for f in users.find({"referrer": uid}).limit(50)]
        clan = g["get_user_clan"](uid)
        data = None
        if clan:
            people = list(users.find({"_id": {"$in": clan.get("members", [])}}, {"nick": 1, "first_name": 1, "username": 1, "level": 1}))
            role = lambda i: "лидер" if i == clan.get("leader") else "зам" if i in clan.get("deputies", []) else ""
            treasury = clan.get("treasury") or {}
            data = {"name": clan.get("name", ""), "desc": clan.get("desc", ""), "level": g["clan_level"](clan),
                    "max": g["clan_max_members"](clan), "ice": treasury.get("ice", 0), "jewel": treasury.get("jewel", 0),
                    "members": [{"name": g["disp_name"](p), "level": p.get("level", 1), "role": role(p["_id"])} for p in people]}
        return jsonify({"bot": bot_name["u"], "link": f"https://t.me/{bot_name['u']}?start=ref_{uid}",
                        "count": u.get("ref_count", 0),
                        "bonus": g["REF_BONUS_VIP"] if u.get("is_vip") else g["REF_BONUS"],
                        "friends": friends, "clan": data})
