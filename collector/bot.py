"""Бот отвечает на кнопки и команды. Запускается в GitHub Actions каждые 15 минут.

Что делает за один запуск:
1. Забирает новые сообщения боту (getUpdates).
2. /start — подписывает человека и сразу присылает актуальные тендеры.
   /stop — отписка, /fav — список избранного, /help — подсказка.
3. Кнопка ☆ под тендером — добавляет в избранное или убирает.
4. Напоминает о сроке подачи по избранному: за 3 дня и за 1 день (с 9 до 21 по Бишкеку).
"""
import html
import json
import os
from datetime import datetime

import tg

NOW = datetime.now(tg.BISHKEK)
WELCOME_CARDS = 5


def load_tenders():
    try:
        with open(os.path.join(tg.ROOT, "docs", "data.json"), encoding="utf-8") as fh:
            return {t["id"]: t for t in json.load(fh).get("tenders", [])}
    except Exception:  # noqa: BLE001
        return {}


def load_min_days():
    try:
        with open(os.path.join(tg.ROOT, "config.json"), encoding="utf-8") as fh:
            return float(json.load(fh).get("filters", {}).get("min_days_left", 1) or 0)
    except Exception:  # noqa: BLE001
        return 1


def snapshot(t):
    keys = ("id", "title", "org", "amount", "deadline", "url", "portal", "number",
            "region", "district", "niches")
    return {k: t.get(k) for k in keys}


def who(u):
    name = " ".join(x for x in (u.get("first_name"), u.get("last_name")) if x) or "без имени"
    if u.get("username"):
        name += f" (@{u['username']})"
    return name


def site_button(text="📱 Все тендеры"):
    site = tg.site_url()
    return [[{"text": text, "web_app": {"url": site}}]] if site else None


def on_start(st, chat, user, tenders, min_days):
    is_new = chat not in st["subs"] and chat != tg.owner_chat()
    if chat != tg.owner_chat():
        st["subs"].setdefault(chat, {"name": who(user), "since": NOW.isoformat(timespec="minutes")})
    tg.send(chat, "👋 Привет! Буду присылать новые государственные тендеры Кыргызстана по нишам: "
                  "мыломоющие средства, хозтовары, канцтовары, электротовары.\n\n"
                  "Проверяю порталы каждые 3 часа с 8 до 20. Нажми ☆ под тендером, и я напомню о сроке подачи.\n"
                  "Команды: /fav — избранное, /stop — отписаться.")
    mine = [t for t in tenders.values() if t.get("niches")
            and (tg.hours_left(t, NOW) or 0) >= min_days * 24]
    mine.sort(key=lambda t: t.get("deadline") or "9")
    favs = st["favs"].get(chat, {})
    if mine:
        tg.send(chat, f"<b>Сейчас открыты: {len(mine)}. Вот {min(WELCOME_CARDS, len(mine))} с ближайшим сроком:</b>",
                silent=True)
        for t in mine[:WELCOME_CARDS]:
            tg.send(chat, tg.card_text(t), tg.card_buttons(t, t["id"] in favs), silent=True)
    tg.send(chat, "Все тендеры с фильтрами по региону, бюджету и сроку — в приложении.", site_button(), silent=True)
    if is_new and tg.owner_chat():
        tg.send(tg.owner_chat(), f"👤 Новый подписчик: {html.escape(who(user))}. Всего подписчиков: {len(st['subs'])}.",
                silent=True)


def on_stop(st, chat):
    if chat == tg.owner_chat():
        tg.send(chat, "Ты владелец бота, тебе уведомления приходят всегда.")
        return
    st["subs"].pop(chat, None)
    st["favs"].pop(chat, None)
    tg.send(chat, "Ты отписан(а). Чтобы снова получать тендеры, нажми /start.")


def on_fav_list(st, chat):
    favs = st["favs"].get(chat, {})
    if not favs:
        tg.send(chat, "Избранное пока пусто. Нажми ☆ под тендером в сообщениях бота.")
        return
    items = sorted(favs.values(), key=lambda f: f["t"].get("deadline") or "9")
    tg.send(chat, f"<b>★ Избранное: {len(items)}</b>", silent=True)
    for f in items[:20]:
        t = f["t"]
        h = tg.hours_left(t, NOW)
        head = "⌛ Срок подачи прошёл" if h is not None and h < 0 else None
        tg.send(chat, tg.card_text(t, head), tg.card_buttons(t, True), silent=True)


def on_fav_toggle(st, cq, tenders):
    chat = str(cq["message"]["chat"]["id"])
    tid = cq["data"][4:]
    favs = st["favs"].setdefault(chat, {})
    snap = None
    if tid in favs:
        snap = favs.pop(tid)["t"]
        note, on = "Убрал из избранного", False
    else:
        t = tenders.get(tid)
        if not t:
            tg.api("answerCallbackQuery", {"callback_query_id": cq["id"],
                                           "text": "Этого тендера уже нет на порталах"})
            return
        favs[tid] = {"t": snapshot(t), "added": NOW.isoformat(timespec="minutes"), "r3": False, "r1": False}
        note, on = "Добавил в избранное. Напомню за 3 дня и за 1 день до срока", True
    if not favs:
        st["favs"].pop(chat, None)
    # ответ на нажатие может опоздать (бот проверяет раз в 15 минут), тогда Telegram его не покажет
    tg.api("answerCallbackQuery", {"callback_query_id": cq["id"], "text": note})
    t = tenders.get(tid) or snap or {"id": tid, "url": "", "portal": ""}
    if t.get("url"):
        tg.api("editMessageReplyMarkup", {"chat_id": chat, "message_id": cq["message"]["message_id"],
                                          "reply_markup": {"inline_keyboard": tg.card_buttons(t, on)}})
    if on:
        tg.send(chat, f"★ В избранном: {html.escape(t['title'][:120])}. Напомню о сроке подачи.", silent=True)


def reminders(st, tenders):
    """За 3 дня и за 1 день до срока. Ночью не пишем."""
    if not 9 <= NOW.hour < 21:
        return
    for chat, favs in list(st["favs"].items()):
        for tid, f in list(favs.items()):
            t = tenders.get(tid) or f["t"]
            f["t"]["deadline"] = t.get("deadline") or f["t"].get("deadline")
            h = tg.hours_left(f["t"], NOW)
            if h is None:
                continue
            if h < -24 * 7:
                favs.pop(tid)  # срок давно прошёл, убираем
                continue
            if h <= 0:
                continue
            if h <= 24 and not f.get("r1"):
                head = "🔥 <b>Остался последний день подачи</b>" if h <= 12 else "🔥 <b>До конца подачи меньше суток</b>"
                tg.send(chat, tg.card_text(f["t"], head), tg.card_buttons(f["t"], True))
                f["r1"] = f["r3"] = True
            elif h <= 72 and not f.get("r3"):
                tg.send(chat, tg.card_text(f["t"], f"⏰ <b>До конца подачи {max(1, round(h / 24))} дн.</b>"),
                        tg.card_buttons(f["t"], True))
                f["r3"] = True
        if not favs:
            st["favs"].pop(chat, None)


def main():
    if not tg.token():
        tg.log("Нет токена бота")
        return
    st = tg.load_state()
    before = json.dumps(st, sort_keys=True, ensure_ascii=False)
    tenders = load_tenders()
    min_days = load_min_days()

    updates = tg.api("getUpdates", {"offset": st.get("offset", 0), "timeout": 0,
                                    "allowed_updates": ["message", "callback_query"]}) or []
    tg.log(f"Новых событий: {len(updates)}")
    for u in updates:
        st["offset"] = u["update_id"] + 1
        try:
            if "callback_query" in u:
                cq = u["callback_query"]
                if cq.get("data", "").startswith("fav:") and cq.get("message"):
                    on_fav_toggle(st, cq, tenders)
                continue
            m = u.get("message") or {}
            if m.get("chat", {}).get("type") != "private":
                continue
            chat, text = str(m["chat"]["id"]), (m.get("text") or "").strip()
            cmd = text.split()[0].split("@")[0].lower() if text else ""
            if cmd == "/start":
                on_start(st, chat, m.get("from", {}), tenders, min_days)
            elif cmd == "/stop":
                on_stop(st, chat)
            elif cmd in ("/fav", "/izbrannoe"):
                on_fav_list(st, chat)
            else:
                tg.send(chat, "Я присылаю тендеры сам. Команды: /start — подписаться и получить актуальные, "
                              "/fav — избранное, /stop — отписаться.", site_button())
        except Exception as e:  # noqa: BLE001
            tg.log(f"Ошибка при обработке события: {type(e).__name__}")

    reminders(st, tenders)

    if json.dumps(st, sort_keys=True, ensure_ascii=False) != before:
        if tg.save_state(st):
            tg.log(f"Сохранено. Подписчиков: {len(st['subs'])}, с избранным: {len(st['favs'])}")


if __name__ == "__main__":
    main()
