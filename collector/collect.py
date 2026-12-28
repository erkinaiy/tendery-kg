#!/usr/bin/env python3
"""Сборщик тендеров с порталов госзакупок Кыргызстана.

Читает только публичные списки (без входа), фильтрует по нишам из config.json,
сохраняет docs/data.json для сайта и присылает новые тендеры в Telegram.
Работает на чистом Python 3 без сторонних библиотек.
"""
import html
import http.cookiejar
import json
import os
import re
import ssl
import sys
import time
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BISHKEK = timezone(timedelta(hours=6))
NOW = datetime.now(BISHKEK)
UA = "Mozilla/5.0 (tendery-kg personal tender digest)"
TIMEOUT = 40
QUIET = not 8 <= NOW.hour < 22  # ночью не пишем: новые тендеры уйдут в Telegram утром
PAUSE = 1.0  # пауза между запросами, чтобы не нагружать порталы


def log(*a):
    print(*a, flush=True)


# ---------------------------------------------------------------- HTTP

SSL_HOSTS = ["goszakupki.okmot.kg", "zakupki.gov.kg", "zakupki.okmot.kg", "tenders.kg"]


def add_missing_intermediate(ctx, host):
    """Некоторые порталы не отдают промежуточный сертификат.
    Тогда скачиваем его по адресу из самого сертификата (AIA) и добавляем.
    Проверка сертификатов при этом остаётся включённой."""
    import socket
    try:
        with socket.create_connection((host, 443), timeout=20) as sock:
            with ctx.wrap_socket(sock, server_hostname=host):
                return
    except ssl.SSLCertVerificationError:
        pass
    except Exception as e:  # noqa: BLE001
        log(f"{host}: проверка сертификата не удалась ({type(e).__name__})")
        return
    try:
        pem = ssl.get_server_certificate((host, 443), timeout=20)
        der = ssl.PEM_cert_to_DER_cert(pem)
        urls = re.findall(rb"http://[\x21-\x7e]+?\.(?:crt|cer)", der)
        for u in urls:
            with urllib.request.urlopen(u.decode(), timeout=20) as r:
                blob = r.read()
            ca_pem = blob.decode() if blob.startswith(b"-----") else ssl.DER_cert_to_PEM_cert(blob)
            ctx.load_verify_locations(cadata=ca_pem)
            log(f"{host}: добавил промежуточный сертификат")
            return
        log(f"{host}: адрес промежуточного сертификата не найден")
    except Exception as e:  # noqa: BLE001
        log(f"{host}: не смог добавить сертификат ({type(e).__name__})")


def make_opener():
    ctx = ssl.create_default_context()
    for h in SSL_HOSTS:
        add_missing_intermediate(ctx, h)
    jar = http.cookiejar.CookieJar()
    return urllib.request.build_opener(
        urllib.request.HTTPSHandler(context=ctx),
        urllib.request.HTTPCookieProcessor(jar),
    )


def fetch(opener, url, data=None, headers=None):
    h = {"User-Agent": UA, "Accept-Language": "ru"}
    if headers:
        h.update(headers)
    body = None
    if data is not None:
        body = urllib.parse.urlencode(data).encode("utf-8")
        h.setdefault("Content-Type", "application/x-www-form-urlencoded; charset=UTF-8")
    req = urllib.request.Request(url, data=body, headers=h)
    last = None
    for attempt in range(3):
        try:
            with opener.open(req, timeout=TIMEOUT) as r:
                raw = r.read()
                charset = r.headers.get_content_charset() or "utf-8"
                time.sleep(PAUSE)
                return raw.decode(charset, errors="replace")
        except Exception as e:  # noqa: BLE001
            last = e
            time.sleep(3 * (attempt + 1))
    raise last


# ---------------------------------------------------------------- helpers

def clean(s):
    if s is None:
        return ""
    s = re.sub(r"<[^>]+>", " ", str(s))
    s = html.unescape(s)
    return re.sub(r"\s+", " ", s).strip()


LABELS = ("Наименование закупки", "Наименование организации", "Вид закупок",
          "Метод закупок", "Планируемая сумма", "Номер", "Дата публикации",
          "Срок подачи")
KINDS = {"PRODUCT": "Товары", "SERVICE": "Услуги", "WORK": "Работы",
         "CONSULTING": "Консультационные услуги"}
METHODS = {"REQUEST_FOR_QUOTATION": "Запрос котировок",
           "REQUEST_FOR_QUOTATION_FRAMEWORK_AGREEMENT": "Запрос котировок (рамочное соглашение)",
           "TWO_PACKAGE_UNLIMITED": "Двухэтапный конкурс",
           "SIMPLIFIED": "Упрощённый метод", "SINGLE_SOURCE": "Прямое заключение",
           "NEGOTIATION_UNLIMITED_PHASE2": "Переговоры"}


def unlabel(s):
    """Убирает подпись колонки, которую портал вставляет в ячейку таблицы."""
    for lab in LABELS:
        if s.startswith(lab + " "):
            return s[len(lab) + 1:].strip()
    return s


def is_goods_only_excluded(t):
    """True, если это работы или услуги, а не поставка товаров."""
    k = (t.get("kind") or "").lower()
    return k in ("работы", "услуги", "консультационные услуги")


def parse_amount(s):
    if s is None:
        return None
    if isinstance(s, (int, float)):
        return float(s)
    t = clean(s).replace("\u00a0", "").replace(" ", "")
    t = re.sub(r"[^\d.,]", "", t)
    if not t:
        return None
    if "," in t and "." in t:
        t = t.replace(",", "")
    else:
        t = t.replace(",", ".")
    try:
        return float(t)
    except ValueError:
        return None


def parse_date(s):
    s = clean(s)
    for fmt in ("%d.%m.%Y %H:%M", "%d.%m.%Y %H:%M:%S", "%d.%m.%Y",
                "%Y-%m-%d %H:%M", "%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S"):
        try:
            return datetime.strptime(s[:19] if "T" in s else s, fmt).replace(tzinfo=BISHKEK)
        except ValueError:
            continue
    m = re.search(r"(\d{2}\.\d{2}\.\d{4})(?:\s+(\d{2}:\d{2}))?", s)
    if m:
        return parse_date((m.group(1) + " " + (m.group(2) or "00:00")).strip())
    return None


def iso(d):
    return d.isoformat(timespec="minutes") if d else None


# ---------------------------------------------------------------- регионы

REGIONS = [
    ("Бишкек", ["бишкек"]),
    ("Ош (город)", ["г. ош", "г.ош", "города ош", "мэрии ош", "город ош"]),
    ("Чуйская", ["чуй", "сокулук", "аламедин", "ысык-ата", "кант", "токмок", "кемин", "жайыл", "кара-балт", "москов", "панфилов", "чон-арык"]),
    ("Иссык-Кульская", ["иссык", "ысык-көл", "ысык-кол", "каракол", "балыкч", "чолпон-ата", "тюп", "түп", "джети-огуз", "жети-огуз"]),
    ("Нарынская", ["нарын", "ат-баш", "кочкор", "ак-талаа", "жумгал"]),
    ("Таласская", ["талас", "бакай-ата", "кара-буур"]),
    ("Джалал-Абадская", ["джалал", "жалал", "таш-кумыр", "кара-куль", "майлуу", "базар-коргон", "сузак", "ноокен", "аксы", "токтогул", "чаткал", "тогуз-торо", "ала-бук"]),
    ("Ошская", ["ошск", "ош облус", "узген", "өзгөн", "кара-суу", "ноокат", "алай", "араван", "кара-кулжа", "чон-алай"]),
    ("Баткенская", ["баткен", "кызыл-кия", "сулюкта", "лейлек", "кадамжай"]),
]


# Районы и города: (название, область, корни слов).
# Корень с "+р" срабатывает, только если рядом слово «район» (району, районунун...),
# чтобы «Нарынский район» не путать с городом Нарын и областью.
CITY = r"(?:г\.\s*|город[а-я]*\s+|мэри[а-я]*\s+(?:г\.\s*|города\s+)?)"
DISTRICTS = [
    # Бишкек
    ("Бишкек, Ленинский р-н", "Бишкек", ["ленинск+р"]),
    ("Бишкек, Октябрьский р-н", "Бишкек", ["октябрьск+р"]),
    ("Бишкек, Первомайский р-н", "Бишкек", ["первомайск+р"]),
    ("Бишкек, Свердловский р-н", "Бишкек", ["свердловск+р"]),
    # Чуйская
    ("Аламудунский р-н", "Чуйская", ["аламүдүн", "аламудун", "аламедин", "лебединов"]),
    ("Ысык-Атинский р-н", "Чуйская", ["ысык-ат", "иссык-ат", "кант"]),
    ("Жайылский р-н", "Чуйская", ["жайыл", "кара-балт"]),
    ("Кеминский р-н", "Чуйская", ["кемин"]),
    ("Московский р-н", "Чуйская", ["москов", "беловод"]),
    ("Панфиловский р-н", "Чуйская", ["панфилов", "кайынд"]),
    ("Сокулукский р-н", "Чуйская", ["сокулук"]),
    ("Чуйский р-н", "Чуйская", ["чуйск+р", "чүй+р"]),
    ("г. Токмок", "Чуйская", ["токмок"]),
    # Иссык-Кульская
    ("Ак-Суйский р-н", "Иссык-Кульская", ["ак-суй", "ак-суу", "теплоключ"]),
    ("Джети-Огузский р-н", "Иссык-Кульская", ["джети-огуз", "жети-огуз", "жети-өгүз", "кызыл-суу"]),
    ("Иссык-Кульский р-н", "Иссык-Кульская", ["иссык-кульск+р", "ысык-көл+р", "чолпон-ат", "чолпон ат"]),
    ("Тонский р-н", "Иссык-Кульская", ["тонск", "тон+р", "боконбаев"]),
    ("Тюпский р-н", "Иссык-Кульская", ["тюп", "түп"]),
    ("г. Каракол", "Иссык-Кульская", ["каракол"]),
    ("г. Балыкчы", "Иссык-Кульская", ["балыкч"]),
    # Нарынская
    ("Ак-Талинский р-н", "Нарынская", ["ак-тал", "баетов"]),
    ("Ат-Башинский р-н", "Нарынская", ["ат-баш"]),
    ("Жумгальский р-н", "Нарынская", ["жумгал", "чаек"]),
    ("Кочкорский р-н", "Нарынская", ["кочкорск", "кочкор+р", "кочкор айыл"]),
    ("Нарынский р-н", "Нарынская", ["нарынск+р", "нарын+р"]),
    ("г. Нарын", "Нарынская", ["=нарын"]),
    # Таласская
    ("Бакай-Атинский р-н", "Таласская", ["бакай-ат"]),
    ("Кара-Бууринский р-н", "Таласская", ["кара-буур", "кировк"]),
    ("Манасский р-н", "Таласская", ["манасск+р", "манас+р"]),
    ("Таласский р-н", "Таласская", ["таласск+р", "талас+р"]),
    ("г. Талас", "Таласская", ["=талас"]),
    # Джалал-Абадская
    ("Аксыйский р-н", "Джалал-Абадская", ["аксы", "кербен"]),
    ("Ала-Букинский р-н", "Джалал-Абадская", ["ала-бук"]),
    ("Базар-Коргонский р-н", "Джалал-Абадская", ["базар-коргон", "базар-курган"]),
    ("Ноокенский р-н", "Джалал-Абадская", ["ноокен", "кочкор-ат"]),
    ("Сузакский р-н", "Джалал-Абадская", ["сузак", "сузак"]),
    ("Тогуз-Тороуский р-н", "Джалал-Абадская", ["тогуз-тор"]),
    ("Токтогульский р-н", "Джалал-Абадская", ["токтогул"]),
    ("Чаткальский р-н", "Джалал-Абадская", ["чаткал"]),
    ("г. Таш-Кумыр", "Джалал-Абадская", ["таш-кумыр", "таш-көмүр"]),
    ("г. Кара-Куль", "Джалал-Абадская", ["кара-куль", "кара-көл"]),
    ("г. Майлуу-Суу", "Джалал-Абадская", ["майлуу", "майли-с"]),
    ("г. Джалал-Абад", "Джалал-Абадская", ["=джалал-абад", "=жалал-абад"]),
    # Ошская
    ("Чон-Алайский р-н", "Ошская", ["чон-алай", "дароот"]),
    ("Алайский р-н", "Ошская", ["алай", "гульч", "гүлчө"]),
    ("Араванский р-н", "Ошская", ["араван"]),
    ("Кара-Кулжинский р-н", "Ошская", ["кара-кулж"]),
    ("Кара-Сууйский р-н", "Ошская", ["кара-суу", "кара-суй"]),
    ("Ноокатский р-н", "Ошская", ["ноокат"]),
    ("Узгенский р-н", "Ошская", ["узген", "өзгөн"]),
    # Баткенская
    ("Кадамжайский р-н", "Баткенская", ["кадамжай"]),
    ("Лейлекский р-н", "Баткенская", ["лейлек", "исфан"]),
    ("Баткенский р-н", "Баткенская", ["баткенск+р", "баткен+р"]),
    ("г. Кызыл-Кия", "Баткенская", ["кызыл-кия", "кызыл-кыя"]),
    ("г. Сулюкта", "Баткенская", ["сулюкт", "сүлүкт"]),
    ("г. Баткен", "Баткенская", ["=баткен"]),
]
DISTRICT_NAMES = ["г. Ош"] + [d for d, _, _ in DISTRICTS]
_B = r"(?<![а-яёөүңa-z])"


EXTRA_PLACES = {}


def _district_patterns():
    pats = []
    # свои уточнения из config.json: "слово": "район из списка"
    reg_of = {n: r for n, r, _ in DISTRICTS}
    for word, dist in EXTRA_PLACES.items():
        if dist in reg_of:
            pats.append((dist, reg_of[dist], re.compile(_B + re.escape(norm(word)))))
    for name, region, stems in DISTRICTS:
        rx = []
        for st in stems:
            if st.endswith("+р"):
                rx.append(_B + re.escape(st[:-2]) + r"[а-яёөүң]*\s+район")
            elif st.startswith("="):
                rx.append(CITY + re.escape(st[1:]) + r"(?![а-яёөүң])|"
                          + _B + re.escape(st[1:]) + r"\s+шаар|"
                          + _B + re.escape(st[1:]) + r"[а-яёөүң]*\s+городск")
            else:
                rx.append(_B + re.escape(st))
        pats.append((name, region, re.compile("|".join(rx))))
    return pats


_DPATS = None


def detect_place(*texts):
    """Возвращает (область, район или город). Район может быть «Не определён»."""
    global _DPATS
    if _DPATS is None:
        _DPATS = _district_patterns()
    t = " ".join(x for x in texts if x).lower().replace("ё", "е")
    if re.search(CITY + r"ош(?![а-яёөүң])|" + _B + r"ош\s+шаар|" + _B + r"ошск[а-я]*\s+(?:городск|государствен|межрегион)|" + _B + r"ошгу", t):
        return "Ош (город)", "г. Ош"
    for name, region, rx in _DPATS:
        if rx.search(t):
            return region, name
    return detect_region(*texts), "Не определён"


def detect_region(*texts):
    t = " ".join(x for x in texts if x).lower()
    for name, keys in REGIONS:
        for k in keys:
            if re.search(r"(?<![а-яёөүңa-z])" + re.escape(k), t):
                return name
    return "Не определён"


# ---------------------------------------------------------------- порталы

def collect_goszakupki_api(opener, lookback):
    """goszakupki.okmot.kg — публичный JSON."""
    base = "https://goszakupki.okmot.kg"
    out = []
    for page in range(0, 40):
        url = f"{base}/api/public_tender/published?first={page}&rows=500"
        j = json.loads(fetch(opener, url, headers={"Accept": "application/json"}))
        items = j.get("content") or []
        if not items:
            break
        oldest = None
        for x in items:
            pub = parse_date(x.get("datePublished"))
            oldest = pub if oldest is None or (pub and pub < oldest) else oldest
            out.append({
                "portal": "goszakupki.okmot.kg",
                "id": f"gz-{x.get('id')}",
                "number": str(x.get("number") or ""),
                "title": clean(x.get("name")),
                "org": clean(x.get("companyName")),
                "kind": KINDS.get(x.get("type"), x.get("type")),
                "method": METHODS.get(x.get("method"), x.get("method")),
                "amount": parse_amount(x.get("amount")),
                "published": iso(pub),
                "deadline": iso(parse_date(x.get("dateContest"))),
                "url": f"{base}/public/order/view/{x.get('id')}",
            })
        if j.get("last") or (oldest and oldest < lookback):
            break
    return out


def collect_primefaces(opener, host, lookback):
    """zakupki.gov.kg и zakupki.okmot.kg — публичная таблица объявлений."""
    base = f"https://{host}"
    list_url = f"{base}/popp/view/order/list.xhtml"
    page_html = fetch(opener, list_url)
    m = re.search(r'id="([\w:]+:table)"', page_html)
    if not m:
        raise RuntimeError("не нашёл таблицу на странице списка")
    table_id = m.group(1)
    form_id = table_id.split(":")[0]
    fm = re.search(r'<form id="%s"[^>]*action="([^"]+)"' % re.escape(form_id), page_html)
    action = urllib.parse.urljoin(list_url, html.unescape(fm.group(1))) if fm else list_url
    vm = re.search(r'name="javax\.faces\.ViewState"[^>]*value="([^"]+)"', page_html) or \
        re.search(r'value="([^"]+)"[^>]*name="javax\.faces\.ViewState"', page_html)
    if not vm:
        raise RuntimeError("не нашёл ViewState")
    view_state = html.unescape(vm.group(1))

    rows_per = 200
    out = []
    seen = set()
    for first in range(0, 30000, rows_per):
        data = {
            "javax.faces.partial.ajax": "true",
            "javax.faces.source": table_id,
            "javax.faces.partial.execute": table_id,
            "javax.faces.partial.render": table_id,
            table_id: table_id,
            f"{table_id}_pagination": "true",
            f"{table_id}_first": str(first),
            f"{table_id}_rows": str(rows_per),
            f"{table_id}_encodeFeature": "true",
            form_id: form_id,
            "javax.faces.ViewState": view_state,
        }
        resp = fetch(opener, action, data=data, headers={
            "Faces-Request": "partial/ajax",
            "X-Requested-With": "XMLHttpRequest",
        })
        chunks = resp.split("<tr data-ri=")[1:]
        if not chunks:
            break
        new_here = 0
        oldest = None
        for ch in chunks:
            idm = re.search(r"view\.xhtml\?id=(\d+)", ch) or re.search(r'data-rk="(\d+)"', ch)
            cells = [unlabel(clean(c)) for c in re.findall(r'<td role="gridcell"[^>]*>([\s\S]*?)</td>', ch)]
            if not idm or len(cells) < 9:
                continue
            tid = idm.group(1)
            if tid in seen:
                continue
            seen.add(tid)
            new_here += 1
            pub = parse_date(cells[7])
            oldest = pub if oldest is None or (pub and pub < oldest) else oldest
            out.append({
                "portal": host,
                "id": f"{host.split('.')[1][:2]}-{tid}",
                "number": re.sub(r"^№\s*", "", cells[0]),
                "title": cells[3],
                "org": cells[1],
                "kind": cells[2],
                "method": cells[5],
                "amount": parse_amount(cells[6]),
                "published": iso(pub),
                "deadline": iso(parse_date(cells[8])),
                "url": f"{base}/popp/view/order/view.xhtml?id={tid}",
            })
        if new_here == 0 or (oldest and oldest < lookback):
            break
    return out


def collect_tenders_kg(opener, lookback):
    """tenders.kg — гостевой список объявлений (без суммы)."""
    base = "https://tenders.kg"
    fetch(opener, f"{base}/menu.php")
    out = []
    seen = set()
    flt = urllib.parse.quote("(status~equals~published)")
    for page in range(1, 15):
        resp = fetch(opener, f"{base}/Announcements_list.php?f={flt}&pagesize=200&goto={page}")
        keys = list(dict.fromkeys(re.findall(r"Announcements_view\.php\?editid1=(\d+)", resp)))
        fresh = [k for k in keys if k not in seen]
        if not fresh:
            break
        rids = re.findall(r'id="edit(\d+)_Header"', resp)

        def field(rid, name):
            fm = re.search(r'id="edit%s_%s"[^>]*val="([^"]*)"' % (rid, name), resp)
            if fm:
                return clean(fm.group(1))
            fm = re.search(r'id="edit%s_%s"[^>]*>([\s\S]*?)</' % (rid, name), resp)
            return clean(fm.group(1)) if fm else ""

        for rid in rids:
            seg_start = resp.find(f'id="edit{rid}_Header"')
            km = re.search(r"Announcements_view\.php\?editid1=(\d+)", resp[max(0, seg_start - 3000):seg_start + 3000])
            if not km or km.group(1) in seen:
                continue
            key = km.group(1)
            seen.add(key)
            out.append({
                "portal": "tenders.kg",
                "id": f"tk-{key}",
                "number": "№" + key,
                "title": field(rid, "Header"),
                "org": field(rid, "Organization"),
                "kind": field(rid, "AnnouncementType") or field(rid, "Category"),
                "method": "",
                "amount": None,
                "published": iso(parse_date(field(rid, "PublishDate"))),
                "deadline": iso(parse_date(field(rid, "Deadline"))),
                "location": field(rid, "Location"),
                "url": f"{base}/Announcements_view.php?editid1={key}",
            })
        if len(keys) < 200:
            break
    return out


PORTALS = [
    ("goszakupki.okmot.kg", lambda o, lb: collect_goszakupki_api(o, lb)),
    ("zakupki.gov.kg", lambda o, lb: collect_primefaces(o, "zakupki.gov.kg", lb)),
    ("zakupki.okmot.kg", lambda o, lb: collect_primefaces(o, "zakupki.okmot.kg", lb)),
    ("tenders.kg", lambda o, lb: collect_tenders_kg(o, lb)),
]


# ---------------------------------------------------------------- ниши и фильтры

def norm(s):
    return (s or "").lower().replace("ё", "е")


def build_matchers(config):
    out = {}
    for niche, words in config.get("niches", {}).items():
        pats = []
        for w in words:
            w = norm(w).strip()
            if not w:
                continue
            parts = [re.escape(p) + r"[а-яa-z0-9.\-]*" for p in w.split()]
            pats.append(r"(?<![а-яa-z0-9])" + r"\s+".join(parts))
        if pats:
            out[niche] = re.compile("|".join(pats))
    return out


def match_niches(t, matchers, exclude):
    text = norm(t["title"])
    if any(norm(x) in text for x in exclude):
        return []
    return [n for n, rx in matchers.items() if rx.search(text)]


# Раздел «ИИ» на сайте. Живёт отдельно от ниш (поле "ai", а не "niches"),
# поэтому не влияет на ниши и на рассылку подписчикам.
# Новые тендеры раздела бот шлёт отдельным списком только владельцу.
_L = "а-яөүңa-z0-9"  # с кыргызскими буквами


def _ai_regex(words):
    """(без учёта регистра, точные слова с большими буквами) или None, если слов нет."""
    soft, exact = [], []
    for w in words or []:
        w = w.strip()
        if w.startswith("="):
            # точное слово: «ИИ», «AI». Бензин «AI-92» не подходит
            exact.append(re.escape(w[1:].strip()) + r"(?!\s*-?\s*\d)")
        elif w:
            soft.append(r"\s+".join(re.escape(p) + rf"[{_L}.\-]*" for p in norm(w).split()))
    b, e = r"(?<![А-Яа-яЁёӨөҮүҢңA-Za-z0-9])", r"(?![А-Яа-яЁёӨөҮүҢңA-Za-z0-9])"
    return (re.compile(rf"(?<![{_L}])(?:{'|'.join(soft)})") if soft else None,
            re.compile(f"{b}(?:{'|'.join(exact)}){e}") if exact else None)


def build_ai_matcher(config):
    sec = config.get("ai_section") or {}
    return {k: _ai_regex(sec.get(k)) for k in ("direct", "can", "can_exclude")}


def match_ai(t, m, exclude=()):
    """"direct": ИИ прямо назван. "can": услуга, которую можно сделать с ИИ. Иначе None."""
    title = t.get("title") or ""
    text = norm(title)
    if any(norm(x) in text for x in exclude):
        return None

    def hit(k):
        soft, exact = m[k]
        return bool((soft and soft.search(text)) or (exact and exact.search(title)))

    if hit("direct"):
        return "direct"
    kind = norm(t.get("kind"))
    if "товар" in kind or "работ" in kind:
        return None
    return "can" if hit("can") and not hit("can_exclude") else None


def days_left(t):
    if not t.get("deadline"):
        return None
    d = datetime.fromisoformat(t["deadline"])
    return (d - NOW).total_seconds() / 86400


def passes_filters(t, f):
    amt = t.get("amount")
    if f.get("min_budget") and amt is not None and amt < f["min_budget"]:
        return False
    if f.get("max_budget") and amt is not None and amt > f["max_budget"]:
        return False
    regs = f.get("regions") or []
    if regs and not any(norm(r) in norm(t["region"]) for r in regs):
        return False
    dists = f.get("districts") or []
    if dists and not any(norm(d) in norm(t.get("district", "")) for d in dists):
        return False
    dl = days_left(t)
    if f.get("min_days_left") and dl is not None and dl < f["min_days_left"]:
        return False
    return True


# ---------------------------------------------------------------- Telegram

import tg  # noqa: E402

place = tg.place
fmt_money = tg.fmt_money
MAX_CARDS = 20


def send_telegram(items, head=None, chats=None, button="📱 Открыть все тендеры", query=""):
    """Каждому подписчику (или только тем, кто в chats): тендеры списком (до 10 в сообщении), под списком кнопки ☆1…☆10.
    Первое сообщение со звуком, остальные без звука."""
    if not tg.token() or not tg.owner_chat():
        log("Telegram: токен или chat id не заданы, уведомления пропущены")
        return
    if not items:
        return
    st = tg.load_state()
    head = head or f"🔔 Новые тендеры по твоим нишам: {len(items)}"
    shown = items[:MAX_CARDS]
    site = tg.site_url()
    chats = tg.recipients(st) if chats is None else chats
    for chat in chats:
        favs = st.get("favs", {}).get(chat, {})
        msgs = tg.list_messages(shown, favs, head)
        for i, (text, rows) in enumerate(msgs):
            last = i == len(msgs) - 1
            if last:
                if len(items) > len(shown):
                    text += f"\n\n…и ещё {len(items) - len(shown)} в приложении."
                text += "\n\nНажми ☆ с номером тендера, и я напомню о сроке подачи за 3 дня и за 1 день."
                if site:
                    rows = rows + [[{"text": button, "web_app": {"url": site + query}}]]
            tg.send(chat, text, rows, silent=i > 0)
    log(f"Telegram: отправлено {len(chats)} получателям")


# ---------------------------------------------------------------- main

def main():
    with open(os.path.join(ROOT, "config.json"), encoding="utf-8") as fh:
        config = json.load(fh)
    lookback = NOW - timedelta(days=int(config.get("lookback_days", 45)))
    matchers = build_matchers(config)
    EXTRA_PLACES.update({k: v for k, v in (config.get("extra_places") or {}).items()
                         if not k.startswith("_")})
    ai_matcher = build_ai_matcher(config)
    exclude = config.get("exclude_words", [])
    filters = config.get("filters", {})

    state_path = os.path.join(ROOT, "data", "seen.json")
    seen = {}
    if os.path.exists(state_path):
        with open(state_path, encoding="utf-8") as fh:
            seen = json.load(fh)
    first_run = not seen

    opener = make_opener()
    all_items, status = [], {}
    for name, fn in PORTALS:
        try:
            items = fn(opener, lookback)
            status[name] = {"ok": True, "count": len(items)}
            log(f"{name}: {len(items)} объявлений")
            all_items.extend(items)
        except Exception as e:  # noqa: BLE001
            status[name] = {"ok": False, "error": f"{type(e).__name__}: {str(e)[:200]}"}
            log(f"{name}: ОШИБКА {type(e).__name__}: {e}")

    active, by_id = [], {}
    for t in all_items:
        dl = days_left(t)
        if dl is not None and dl < 0:
            continue
        t["region"], t["district"] = detect_place(t.get("location"), t.get("org"), t.get("title"))
        t["niches"] = match_niches(t, matchers, exclude)
        if t["niches"] and filters.get("only_goods", True) and is_goods_only_excluded(t):
            t["niches"] = []
        ai = match_ai(t, ai_matcher, exclude)
        if ai:
            t["ai"] = ai
        t.pop("location", None)
        by_id[t["id"]] = t
    active = sorted(by_id.values(), key=lambda x: x.get("published") or "", reverse=True)

    new_for_me, new_ai = [], []
    now_s = iso(NOW)
    for t in active:
        if t["id"] not in seen:
            t["first_seen"] = now_s
            to_send = (t["niches"] or t.get("ai")) and passes_filters(t, filters)
            if to_send and QUIET and not first_run:
                continue  # не отмечаем как виденный, утренний сбор его пришлёт
            seen[t["id"]] = now_s
            if to_send:
                # если тендер уже в нише, в список ИИ второй раз не попадёт
                (new_for_me if t["niches"] else new_ai).append(t)
        else:
            t["first_seen"] = seen[t["id"]]

    # чистим старые записи «уже видели» (старше 120 дней)
    cutoff = iso(NOW - timedelta(days=120))
    seen = {k: v for k, v in seen.items() if v >= cutoff}

    mine = [t for t in active if t["niches"]]
    log(f"Активных: {len(active)}, по нишам: {len(mine)}, новых по нишам и фильтрам: {len(new_for_me)}")
    ai_n = [t.get("ai") for t in active]
    log(f"Раздел ИИ: про ИИ {ai_n.count('direct')}, можно сделать с ИИ {ai_n.count('can')}, новых {len(new_ai)}")

    if first_run:
        log("Первый запуск: запоминаю текущие тендеры, в Telegram шлю только сводку")
        if new_for_me:
            new_for_me.sort(key=lambda x: x.get("deadline") or "")
        send_telegram(new_for_me[:15])
    else:
        send_telegram(new_for_me)
        if new_ai and (config.get("ai_section") or {}).get("notify_owner") and tg.owner_chat():
            # только владельцу, другим подписчикам не отправляем
            new_ai.sort(key=lambda x: x["ai"] != "direct")
            send_telegram(new_ai, head=f"🤖 Новые тендеры из раздела «ИИ»: {len(new_ai)}",
                          chats=[tg.owner_chat()], button="📱 Открыть раздел «ИИ»", query="?tab=ai")

    if os.environ.get("TEST_TELEGRAM", "").lower() == "true":
        soon = sorted([t for t in mine if passes_filters(t, filters)],
                      key=lambda x: x.get("deadline") or "")[:10]
        log(f"Проверка бота: шлю {len(soon)} тендеров с ближайшим сроком")
        send_telegram(soon, head="✅ Бот подключён. Ближайшие сроки по твоим нишам:")

    os.makedirs(os.path.join(ROOT, "data"), exist_ok=True)
    with open(state_path, "w", encoding="utf-8") as fh:
        json.dump(seen, fh, ensure_ascii=False)
    site_data = {
        "updated": now_s,
        "portals": status,
        "niches": list(config.get("niches", {}).keys()),
        "regions": [r for r, _ in REGIONS] + ["Не определён"],
        "districts": [{"name": "г. Ош", "region": "Ош (город)"}] + [{"name": n, "region": r} for n, r, _ in DISTRICTS],
        "tenders": active,
    }
    with open(os.path.join(ROOT, "docs", "data.json"), "w", encoding="utf-8") as fh:
        json.dump(site_data, fh, ensure_ascii=False, separators=(",", ":"))

    if not any(s["ok"] for s in status.values()):
        log("Ни один портал не ответил")
        sys.exit(1)


if __name__ == "__main__":
    main()
