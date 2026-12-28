# -*- coding: utf-8 -*-
"""
Дополнительные запросы для сайта (Mini App): кейсы, инвентарь, пасс, задания, чат.
Команды и логика бота не меняются: всё берётся из готовых функций app.py.

Подключение — две строки в app.py перед «# ---------- RUN ----------»:
    import webapi
    webapi.install(globals())
"""
import hashlib
import hmac
import html
import os
import random
import re
import threading
import time
from datetime import datetime, timedelta, timezone

from flask import request, jsonify, send_file, redirect, Response

# Ежедневные задания: id, название, поле в профиле, сколько нужно, награда ICE.
# Это НОВАЯ награда в игре — меняйте числа под свою экономику.
TASKS = [
    ("farm",  "Пофармить 2 раза",    "farm_count",   2, 10),
    ("wins",  "Выиграть 3 боя",      "wins",         3, 10),
    ("burn",  "Сжечь 10 ICE",        "total_burned", 10, 5),
]
TZ = timezone(timedelta(hours=6))   # новый день по Бишкеку
TURN_SEC = 20                       # секунд на ход в онлайн-бою (потом удар сам)
QUEUE_TTL = 8                       # игрок вышел из поиска, если столько секунд молчит
GONE_SEC = 30                       # вышел из боя -> поражение
RATED_PER_PAIR = 3                  # боёв в день с одним соперником идут в рейтинг
TEAM_SIZE = 5
QUEUE = {"1x1": {}, "5x5": {}}      # кто ищет бой: uid -> заявка
BATTLES = {}                        # uid -> бой (один объект на двоих)
PAIRS = {}                          # (день, uid, uid) -> сколько боёв
PVP_LOCK = threading.RLock()
MEDIA = {}                          # кэш картинок из Telegram


def plain(text):
    """Убирает HTML-разметку из сообщений бота."""
    return html.unescape(re.sub(r"<[^>]+>", "", str(text or "")))


def install(g):
    app, users, db = g["app"], g["users"], g["db"]
    try:
        db["web_chat"].create_index("ts")
        db["web_chat"].create_index("upd")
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
        return jsonify({"nick": g["disp_name"](u), "pass": {
            "name": cfg.get("name", "Season Pass"), "rank": rank, "ranks": len(ranks),
            "burned": round(burned, 2), "total": ranks[-1]["need"] if ranks else 0,
            "banner": pass_banner(cfg),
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

    # ── картинки из Telegram (фон профиля, баннер клана, предметы) ──
    def sign(key):
        return hmac.new(g["TOKEN"].encode(), key.encode(), hashlib.sha256).hexdigest()[:20]

    def media(key, file_id, media_type="photo"):
        """Ссылка на картинку для сайта. Токен бота наружу не попадает."""
        if not file_id:
            return None
        video = media_type in ("animation", "video")
        if str(file_id).startswith("https://"):
            return {"url": file_id, "video": video and not str(file_id).lower().endswith(".gif")}
        v = hashlib.md5(str(file_id).encode()).hexdigest()[:8]
        return {"url": f"/api/media/{key}?s={sign(key)}&v={v}", "video": video}

    avatars = {}

    def avatar(uid):
        hit = avatars.get(uid)
        if not hit or time.time() - hit[1] > 3600:
            try:
                photos = g["bot"].get_user_profile_photos(uid, limit=1)
                fid = photos.photos[0][0].file_id if photos.photos else None
            except Exception:
                fid = None
            hit = avatars[uid] = (fid, time.time())
        return hit[0]

    def pass_banner(cfg):
        """Баннер сезона: ссылка или файл, загруженный админом в Telegram."""
        return media("pass-banner", cfg.get("banner"), cfg.get("banner_type", "photo"))

    def media_source(key):
        kind, _, rest = key.partition("-")
        if kind == "pass":
            return g["pass_cfg"]().get("banner")
        if kind == "con":
            return g["web_console_file"](rest)
        if kind in ("pk", "pt"):
            return g["web_pack_file"](kind, rest)
        if kind == "ava":
            return avatar(int(rest))
        if kind == "frame":
            u = users.find_one({"_id": int(rest)}) or {}
            return ((u.get("active") or {}).get("frame") or {}).get("file_id")
        if kind == "page":
            return (g["shop_pages"].find_one({"_id": rest}) or {}).get("file_id")
        if kind == "bg":
            u = users.find_one({"_id": int(rest)}) or {}
            bg = (u.get("active") or {}).get("bg") or {}
            return bg.get("file_id") or (u.get("vip_background") if u.get("is_vip") else None)
        if kind == "clan":
            clan = next((c for c in g["clans"].find({}, {"file_id": 1}) if str(c["_id"]) == rest), None)
            return (clan or {}).get("file_id")
        if kind == "item":
            owner, _, iid = rest.partition("-")
            u = users.find_one({"_id": int(owner)}) or {}
            it = next((x for x in u.get("inventory") or [] if isinstance(x, dict) and x.get("iid") == iid), None)
            return (it or {}).get("file_id")
        return None

    @app.route("/api/media/<key>")
    def media_get(key):
        if not hmac.compare_digest(request.args.get("s", ""), sign(key)):
            return "", 403
        try:
            fid = media_source(key)
            if not fid:
                return "", 404
            if str(fid).startswith("https://"):
                return redirect(fid)
            if fid not in MEDIA:
                info = g["bot"].get_file(fid)
                ext = info.file_path.rsplit(".", 1)[-1].lower()
                mime = {"mp4": "video/mp4", "png": "image/png", "gif": "image/gif", "webp": "image/webp",
                        "webm": "video/webm", "tgs": "application/gzip"}.get(ext, "image/jpeg")
                if len(MEDIA) >= 250:
                    MEDIA.pop(next(iter(MEDIA)))
                MEDIA[fid] = (g["bot"].download_file(info.file_path), mime)
            data, mime = MEDIA[fid]
            return Response(data, mimetype=mime, headers={"Cache-Control": "max-age=86400"})
        except Exception as e:
            g["logger"].warning(f"webapi media: {e}")
            return "", 404

    # ── карты: персонаж и команда ────────────────────────────
    def card_view(card):
        name, hp, dmg, _, rng = g["card_stats"](card)
        return {"id": card.get("id"), "kind": card["kind"], "key": card["key"], "level": card["level"],
                "name": name, "tier": g["card_tier"](card), "hp": hp, "max_hp": hp, "atk": dmg, "rng": rng}

    def card_state(u):
        cards = u.get("cards") or []
        have = {c.get("id") for c in cards}
        active = g["get_active_card"](u["_id"]) if cards else None
        return {"cards": [card_view(c) for c in cards], "active": active.get("id") if active else None,
                "team": [i for i in u.get("web_team") or [] if i in have], "team_size": TEAM_SIZE}

    @route("/api/cards")
    def cards_list(uid, u):
        return jsonify(card_state(u))

    @route("/api/cards/active", "POST")
    def card_active(uid, u):
        cid = body().get("id")
        if not any(c.get("id") == cid for c in u.get("cards") or []):
            return jsonify({"error": "Карта не найдена"}), 404
        users.update_one({"_id": uid}, {"$set": {"active_card_id": cid}})
        return jsonify(card_state(users.find_one({"_id": uid})))

    @route("/api/cards/team", "POST")
    def card_team(uid, u):
        ids = body().get("ids")
        have = {c.get("id") for c in u.get("cards") or []}
        if not isinstance(ids, list) or len(ids) > TEAM_SIZE or len(set(map(str, ids))) != len(ids) \
                or any(i not in have for i in ids):
            return jsonify({"error": f"В команде до {TEAM_SIZE} разных карт"}), 400
        users.update_one({"_id": uid}, {"$set": {"web_team": ids}})
        return jsonify(card_state(users.find_one({"_id": uid})))

    # ── инвентарь ────────────────────────────────────────────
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
                continue
            cos = it.get("cosmetic")
            groups[key] = {"iid": iid, "cat": g["inv_category"](it), "rarity": it.get("rarity") or "",
                           "name": str(it.get("name", "?")), "desc": str(it.get("desc") or ""), "n": 1,
                           "slot": g["COSMETIC_SLOT"].get(cos), "kind": cos or ("pick" if it.get("pick_key") else ""),
                           "on": bool(iid and iid in active),
                           "media": media(f"item-{uid}-{iid}", it.get("file_id"), it.get("type", "photo")) if iid else None}
        order = g["INV_RARITY_ORDER"]
        items = sorted(groups.values(), key=lambda x: (order.get(x["rarity"], 3), x["name"].lower()))
        cats = [{"key": k, "name": n} for k, _, n in g["INV_CATS"] if k != "all"]
        return jsonify(dict(card_state(u), cats=cats, items=items))

    @route("/api/equip", "POST")
    def equip(uid, u):
        """То же, что «Активировать / Снять» в боте."""
        data = body()
        item = next((x for x in u.get("inventory") or []
                     if isinstance(x, dict) and x.get("iid") and x.get("iid") == data.get("iid")), None)
        kind = (item or {}).get("cosmetic")
        slot = g["COSMETIC_SLOT"].get(kind)
        if not slot:
            return jsonify({"error": "Этот предмет не активируется"}), 400
        if not data.get("on"):
            users.update_one({"_id": uid}, {"$unset": {f"active.{slot}": ""}})
            return jsonify({"success": True})
        val = {"iid": item["iid"]}
        if kind == "emoji":
            val["emoji"] = item.get("emoji") or "✨"
        elif kind == "title":
            val["title"] = item.get("title") or item.get("name")
        else:
            if not item.get("file_id"):
                return jsonify({"error": "У предмета нет картинки"}), 400
            val["file_id"] = item["file_id"]
            val["media_type"] = item.get("type", "photo")
        users.update_one({"_id": uid}, {"$set": {f"active.{slot}": val}})
        return jsonify({"success": True})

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

    # ── онлайн-бой 1х1 и 5х5 между живыми игроками ───────────
    def today():
        return datetime.now(TZ).strftime("%Y-%m-%d")

    def side_of(b, uid):
        return 0 if b["p"][0] == uid else 1

    def reward(winner, loser):
        users.update_one({"_id": winner}, {"$inc": {"wins": 1, "rp": g["RP_WIN"]}})
        users.update_one({"_id": loser}, {"$inc": {"rp": g["RP_LOSS"]}})
        threading.Thread(target=g["check_achievements"], args=(winner,), daemon=True).start()

    def finish(b, w):
        if b["done"] is not None:
            return
        b["done"] = w
        pair = (today(),) + tuple(sorted(b["p"]))
        b["rated"] = PAIRS.get(pair, 0) < RATED_PER_PAIR
        PAIRS[pair] = PAIRS.get(pair, 0) + 1
        if b["rated"]:
            reward(b["p"][w], b["p"][1 - w])

    def strike(b, side, target=None):
        mine, foes = b["teams"][side], b["teams"][1 - side]
        order = [(b["next"][side] + i) % len(mine) for i in range(len(mine))]
        ai = next(i for i in order if mine[i]["hp"] > 0)
        alive = [i for i, c in enumerate(foes) if c["hp"] > 0]
        ti = target if target in alive else random.choice(alive)
        a = mine[ai]
        dmg = a["atk"] if a["rng"] is None else random.randint(max(0, a["atk"] - a["rng"]), a["atk"] + a["rng"])
        dmg = max(0, int(dmg))
        foes[ti]["hp"] = max(0, foes[ti]["hp"] - dmg)
        b["next"][side] = ai + 1
        b["seq"] += 1
        b["last"] = {"side": side, "att": ai, "tgt": ti, "dmg": dmg}
        if not any(c["hp"] > 0 for c in foes):
            finish(b, side)
        elif b["seq"] >= 120:   # затянувшийся бой: побеждает у кого больше здоровья
            hp = [sum(c["hp"] for c in t) for t in b["teams"]]
            finish(b, 0 if hp[0] >= hp[1] else 1)
        else:
            b["turn"] = 1 - side
            b["deadline"] = time.time() + TURN_SEC

    def tick(uid):
        """Обновляет бой игрока: выход из игры, просроченный ход."""
        b = BATTLES.get(uid)
        if not b or b["done"] is not None:
            return b
        now, me = time.time(), side_of(b, uid)
        other = 1 - me
        if now - b["seen"][me] > GONE_SEC and now - b["seen"][other] > GONE_SEC:
            for p in b["p"]:
                BATTLES.pop(p, None)
            return None
        b["seen"][me] = now
        if now - b["seen"][other] > GONE_SEC:
            finish(b, me)
        elif now > b["deadline"]:
            strike(b, b["turn"])
        return b

    def public(uid):
        now = time.time()
        b = tick(uid)
        if b:
            me = side_of(b, uid)
            last = None
            if b["last"]:
                last = dict(b["last"], mine=b["last"]["side"] == me)
            return {"status": "battle", "mode": b["mode"], "me": b["teams"][me], "foe": b["teams"][1 - me],
                    "name": b["names"][1 - me], "rp": b["rps"][1 - me], "turn": b["turn"] == me,
                    "left": max(0, int(b["deadline"] - now)), "seq": b["seq"], "last": last,
                    "result": None if b["done"] is None else "win" if b["done"] == me else "lose",
                    "rated": b.get("rated", True)}
        for mode, q in QUEUE.items():
            for k in [k for k, v in q.items() if now - v["seen"] > QUEUE_TTL]:
                del q[k]
            if uid in q:
                q[uid]["seen"] = now
                return {"status": "queue", "mode": mode, "wait": int(now - q[uid]["since"])}
        return {"status": "idle", "searching": {m: len(q) for m, q in QUEUE.items()}}

    @route("/api/pvp")
    def pvp_state(uid, u):
        with PVP_LOCK:
            state = public(uid)
        nu = users.find_one({"_id": uid}) or {}
        return jsonify(dict(state, my_rp=nu.get("rp", 0), wins=nu.get("wins", 0)))

    @route("/api/pvp/find", "POST")
    def pvp_find(uid, u):
        mode = body().get("mode")
        if mode not in QUEUE:
            return jsonify({"error": "Неизвестный режим"}), 400
        cards = u.get("cards") or []
        if not cards:
            return jsonify({"error": "Нет карт. Сначала откройте кейс."}), 400
        if mode == "1x1":
            team = [g["get_active_card"](uid)]
        else:
            by_id = {c.get("id"): c for c in cards}
            team = [by_id[i] for i in u.get("web_team") or [] if i in by_id]
            if len(team) != TEAM_SIZE:
                return jsonify({"error": f"Соберите команду из {TEAM_SIZE} карт"}), 400
        entry = {"team": [card_view(c) for c in team], "name": g["disp_name"](u), "rp": u.get("rp", 0)}
        now = time.time()
        with PVP_LOCK:
            b = tick(uid)
            if b and b["done"] is None:
                return jsonify(public(uid))
            BATTLES.pop(uid, None)
            for q in QUEUE.values():
                q.pop(uid, None)
            waiting = {k: v for k, v in QUEUE[mode].items() if now - v["seen"] <= QUEUE_TTL}
            if waiting:
                foe = min(waiting, key=lambda k: abs(waiting[k]["rp"] - entry["rp"]))
                other = QUEUE[mode].pop(foe)
                first = random.randint(0, 1)
                b = {"mode": mode, "p": [foe, uid], "names": [other["name"], entry["name"]],
                     "rps": [other["rp"], entry["rp"]], "teams": [other["team"], entry["team"]],
                     "turn": first, "deadline": now + TURN_SEC, "seen": [now, now], "next": [0, 0],
                     "seq": 0, "last": None, "done": None}
                BATTLES[foe] = BATTLES[uid] = b
            else:
                QUEUE[mode][uid] = dict(entry, since=now, seen=now)
            return jsonify(public(uid))

    @route("/api/pvp/attack", "POST")
    def pvp_attack(uid, u):
        with PVP_LOCK:
            b = tick(uid)
            if not b or b["done"] is not None:
                return jsonify(public(uid))
            me = side_of(b, uid)
            if b["turn"] != me:
                return jsonify({"error": "Сейчас ход соперника"}), 400
            target = body().get("target")
            strike(b, me, target if isinstance(target, int) else None)
            return jsonify(public(uid))

    @route("/api/pvp/leave", "POST")
    def pvp_leave(uid, u):
        with PVP_LOCK:
            for q in QUEUE.values():
                q.pop(uid, None)
            b = BATTLES.get(uid)
            if b:
                finish(b, 1 - side_of(b, uid))   # если бой уже окончен, ничего не меняет
                BATTLES.pop(uid, None)
            return jsonify(public(uid))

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
        burned, rank, p = g["pass_state"](u, cfg)

        def reward_view(r):
            if not r or r.get("type") in (None, "none"):
                return None
            text = re.sub(r"[^\w\s\-×.,«»()]", "", plain(g["reward_text"](r))).strip()
            if r["type"] == "jewel":
                text = f"{g['fmt'](r.get('amount', 0))} Jewel"
            return {"type": r["type"], "text": text}
        return jsonify({"name": cfg.get("name", ""), "desc": cfg.get("desc", ""), "burned": round(burned, 2),
                        "vip": bool(u.get("is_vip")), "rank": rank,
                        "banner": pass_banner(cfg),
                        "ranks": [{"need": r["need"], "free": reward_view(r.get("reward")), "bonus": reward_view(r.get("vip")),
                                   "got": i in p.get("claimed", []), "got_vip": i in p.get("vip_claimed", [])}
                                  for i, r in enumerate(cfg.get("ranks", []), 1)]})

    # ── профиль: фон, ранг, статус, друзья и клан ────────────
    bot_name = {}

    @route("/api/profile")
    def profile(uid, u):
        if not bot_name:
            bot_name["u"] = g["bot"].get_me().username
        active = u.get("active") or {}
        bg = active.get("bg") or {}
        if bg.get("file_id"):
            background = media(f"bg-{uid}", bg["file_id"], bg.get("media_type", "photo"))
        elif u.get("is_vip") and u.get("vip_background"):
            background = media(f"bg-{uid}", u["vip_background"], "photo" if u.get("vip_type") == "photo" else "animation")
        else:
            background = None
        friends = [{"uid": f["_id"], "name": g["disp_name"](f), "level": f.get("level", 1)}
                   for f in users.find({"referrer": uid}).limit(50)]
        clan = g["get_user_clan"](uid)
        data = None
        if clan:
            people = list(users.find({"_id": {"$in": clan.get("members", [])}}, {"nick": 1, "first_name": 1, "username": 1, "level": 1}))
            role = lambda i: "лидер" if i == clan.get("leader") else "зам" if i in clan.get("deputies", []) else ""
            people.sort(key=lambda p: {"лидер": 0, "зам": 1}.get(role(p["_id"]), 2))
            treasury = clan.get("treasury") or {}
            title = clan.get("badge") or (clan.get("titles") or [""])[-1]
            data = {"name": clan.get("name", ""), "desc": clan.get("desc", ""), "level": g["clan_level"](clan),
                    "max": g["clan_max_members"](clan), "ice": treasury.get("ice", 0), "jewel": treasury.get("jewel", 0),
                    "title": str(title or ""),
                    "banner": media(f"clan-{clan['_id']}", clan.get("file_id"), clan.get("media_type", "photo")),
                    "members": [{"uid": p["_id"], "name": g["disp_name"](p), "level": p.get("level", 1), "role": role(p["_id"])} for p in people]}
        fr = active.get("frame") or {}
        return jsonify({"frame": media(f"frame-{uid}", fr.get("file_id"), fr.get("media_type", "photo")),
                        "nick": g["disp_name"](u), "level": u.get("level", 1), "rp": u.get("rp", 0),
                        "wins": u.get("wins", 0), "vip": bool(u.get("is_vip")),
                        "emoji": (active.get("emoji") or {}).get("emoji", ""),
                        "title": (active.get("title") or {}).get("title", ""), "background": background,
                        "bot": bot_name["u"], "link": f"https://t.me/{bot_name['u']}?start=ref_{uid}",
                        "count": u.get("ref_count", 0),
                        "bonus": g["REF_BONUS_VIP"] if u.get("is_vip") else g["REF_BONUS"],
                        "friends": friends, "clan": data})

    import webmore
    webmore.install(g, route, media, body, plain)
    import webbridge
    webbridge.install(g, route, media, body, plain)
