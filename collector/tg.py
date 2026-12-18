"""Общие функции Telegram-бота: запросы к Bot API, карточки тендеров, хранение подписчиков.

Подписчики и избранное хранятся в data/bot_state.enc в зашифрованном виде.
Ключ шифрования получается из токена бота (секрет в GitHub), поэтому в
публичном репозитории никто не увидит, кто подписан. Если токен сменить,
список подписчиков начнётся заново.
"""
import base64
import hashlib
import html
import json
import os
import time
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
STATE_PATH = os.path.join(ROOT, "data", "bot_state.enc")
BISHKEK = timezone(timedelta(hours=6))


def log(*a):
    print(*a, flush=True)


def token():
    return os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()


def owner_chat():
    return os.environ.get("TELEGRAM_CHAT_ID", "").strip()


def site_url():
    return os.environ.get("SITE_URL", "").strip()


# ---------------------------------------------------------------- Bot API

def api(method, params=None, timeout=40):
    """Вызов Bot API. Возвращает result или None. Токен и текст ошибки не печатаем."""
    tok = token()
    if not tok:
        return None
    body = json.dumps(params or {}).encode()
    req = urllib.request.Request(
        f"https://api.telegram.org/bot{tok}/{method}", data=body,
        headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            j = json.loads(r.read().decode())
        return j.get("result") if j.get("ok") else None
    except urllib.error.HTTPError as e:
        try:
            desc = json.loads(e.read().decode()).get("description", "")[:120]
        except Exception:  # noqa: BLE001
            desc = ""
        desc = desc.replace(tok, "***")
        log(f"Telegram {method}: ошибка {e.code} {desc}")
        return None
    except Exception as e:  # noqa: BLE001
        log(f"Telegram {method}: не удалось ({type(e).__name__})")
        return None


def send(chat, text, buttons=None, silent=False):
    p = {"chat_id": chat, "text": text, "parse_mode": "HTML",
         "disable_web_page_preview": True, "disable_notification": silent}
    if buttons:
        p["reply_markup"] = {"inline_keyboard": buttons}
    res = api("sendMessage", p)
    time.sleep(0.4)
    return res


# ---------------------------------------------------------------- карточки

def place(t):
    d = t.get("district")
    if d and d != "Не определён":
        return d if d.startswith(("Бишкек", "г. ")) else f"{d}, {t.get('region', '')}"
    return t.get("region") or "Регион не указан"


def fmt_money(a):
    if a is None:
        return "сумма не указана"
    return f"{a:,.0f}".replace(",", " ") + " сом"


def hours_left(t, now=None):
    if not t.get("deadline"):
        return None
    now = now or datetime.now(BISHKEK)
    return (datetime.fromisoformat(t["deadline"]) - now).total_seconds() / 3600


def fmt_deadline(t):
    if not t.get("deadline"):
        return "—"
    return datetime.fromisoformat(t["deadline"]).astimezone(BISHKEK).strftime("%d.%m.%Y %H:%M")


def card_text(t, head=None):
    h = hours_left(t)
    left = f" (осталось {int(h // 24)} дн.)" if h is not None and h >= 0 else ""
    lines = []
    if head:
        lines.append(head)
    lines += [
        f"<b>{html.escape(t['title'][:300])}</b>",
        html.escape(t.get("org", "")[:150]),
        f"💰 {fmt_money(t.get('amount'))} · 📍 {html.escape(place(t))}",
        f"⏳ до {fmt_deadline(t)}{left}",
    ]
    if t.get("niches"):
        lines.append(f"🏷 {html.escape(', '.join(t['niches']))}")
    return "\n".join(lines)


def card_buttons(t, is_fav=False):
    row1 = [{"text": "★ В избранном" if is_fav else "☆ В избранное", "callback_data": f"fav:{t['id']}"}]
    site = site_url()
    if site:
        sep = "&" if "?" in site else "?"
        row1.append({"text": "📱 Открыть", "web_app": {"url": f"{site}{sep}t={urllib.parse.quote(t['id'])}"}})
    return [row1, [{"text": f"Открыть на {t.get('portal', 'портале')}", "url": t["url"]}]]


NUM = "①②③④⑤⑥⑦⑧⑨⑩"
PER_MSG = 10


def list_item(t, n):
    h = hours_left(t)
    left = f" · осталось {int(h // 24)} дн." if h is not None and h >= 0 else ""
    url = html.escape(t.get("url", ""), quote=True)
    return (f"{n}. <b>{html.escape(t['title'][:160])}</b>\n"
            f"   💰 {fmt_money(t.get('amount'))} · 📍 {html.escape(place(t))}\n"
            f"   ⏳ до {fmt_deadline(t)}{left} · <a href=\"{url}\">портал</a>")


def list_messages(items, favs=None, head=None):
    """Тендеры списком: до 10 в одном сообщении, под списком кнопки ☆1…☆10.
    Возвращает [(текст, кнопки), …]."""
    favs = favs or {}
    out, chunk, n = [], [], 0
    def flush(first):
        if not chunk:
            return
        lines = ([f"<b>{head}</b>"] if head and first else []) + [list_item(t, k) for k, t in chunk]
        row, rows = [], []
        for k, t in chunk:
            row.append({"text": ("★" if t["id"] in favs else "☆") + str(k), "callback_data": f"fav:{t['id']}"})
            if len(row) == 5:
                rows.append(row)
                row = []
        if row:
            rows.append(row)
        out.append(("\n\n".join(lines), rows))
    for t in items:
        n += 1
        chunk.append((n, t))
        text_len = sum(len(list_item(x, k)) for k, x in chunk) + len(head or "") + 40
        if len(chunk) >= PER_MSG or text_len > 3600:
            flush(not out)
            chunk = []
    flush(not out)
    return out


def flip_markup(markup, tid, on):
    """Меняет ☆ на ★ (или обратно) у кнопки нужного тендера, остальные кнопки не трогает."""
    rows = (markup or {}).get("inline_keyboard") or []
    for row in rows:
        for b in row:
            if b.get("callback_data") == f"fav:{tid}":
                txt = b["text"]
                rest = txt[1:]
                if rest.strip() in ("В избранное", "В избранном"):
                    rest = " В избранном" if on else " В избранное"
                b["text"] = ("★" if on else "☆") + rest
    return rows


# ---------------------------------------------------------------- состояние

def _fernet():
    tok = token()
    if not tok:
        return None
    try:
        from cryptography.fernet import Fernet
    except ImportError:
        log("Нет библиотеки cryptography: подписчики недоступны, пишу только владельцу")
        return None
    key = base64.urlsafe_b64encode(hashlib.sha256(b"tendery-kg-state:" + tok.encode()).digest())
    return Fernet(key)


def empty_state():
    return {"offset": 0, "subs": {}, "favs": {}}


def load_state():
    st = empty_state()
    f = _fernet()
    if f and os.path.exists(STATE_PATH):
        try:
            with open(STATE_PATH, "rb") as fh:
                st.update(json.loads(f.decrypt(fh.read().strip()).decode()))
        except Exception as e:  # noqa: BLE001
            log(f"Не удалось прочитать список подписчиков ({type(e).__name__}), начинаю заново")
    return st


def save_state(st):
    f = _fernet()
    if not f:
        return False
    os.makedirs(os.path.dirname(STATE_PATH), exist_ok=True)
    with open(STATE_PATH, "wb") as fh:
        fh.write(f.encrypt(json.dumps(st, ensure_ascii=False, sort_keys=True).encode()) + b"\n")
    return True


def recipients(st):
    """Владелец всегда получает уведомления, плюс все, кто нажал Start."""
    out = []
    own = owner_chat()
    if own:
        out.append(own)
    for cid in st.get("subs", {}):
        if cid not in out:
            out.append(cid)
    return out
