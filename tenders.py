#!/usr/bin/env python3
"""Бот тендеров Solaris: ищет тендеры на СЭС, панели, инверторы, АКБ и резервное
питание и шлёт их в группу Telegram.

Источник: Prozorro (открытый API).
Запуск: python tenders.py [check|test|help|status]
Переменные окружения: TELEGRAM_TOKEN, TELEGRAM_CHAT_ID, STATE_DIR (по умолчанию ./state).
"""
import email
import email.header
import email.utils
import glob
import hashlib
import hmac
import html
import imaplib
import json
import os
import re
import subprocess
import sys
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

KYIV = ZoneInfo("Europe/Kyiv")
NEW_YORK = ZoneInfo("America/New_York")
HERE = os.path.dirname(os.path.abspath(__file__))
STATE_DIR = os.environ.get("STATE_DIR", os.path.join(HERE, "state"))
STATE_FILE = os.path.join(STATE_DIR, "state.json")
TG_LIMIT = 3900          # длина одного сообщения (Telegram режет на 4096 UTF-16, эмодзи считаются за 2)
TG_GAP_SEC = 3.1         # в группу Telegram разрешает ~20 сообщений в минуту
TG_MAX_WAIT = 60         # дольше ждать 429 не будем — отложим до следующей проверки
STOP_AFTER_SEC = int(os.environ.get("STOP_AFTER_SEC", str(14 * 60)))  # GitHub убивает задание через 20 минут
API = "https://public-api.prozorro.gov.ua/api/2.5"
TENDER_URL = "https://prozorro.gov.ua/tender/{}"
PLAN_URL = "https://prozorro.gov.ua/plan/{}"
MONTHS = ["январь", "февраль", "март", "апрель", "май", "июнь", "июль", "август", "сентябрь",
          "октябрь", "ноябрь", "декабрь"]
PROC_CATEGORY = {"goods": "📦 Поставка товара", "works": "🛠 Работы (монтаж, строительство)",
                 "services": "🔧 Услуги"}
UA = "Solaris-tenders-bot/1.0 (+https://github.com)"

RUN_BUDGET_SEC = int(os.environ.get("RUN_BUDGET_SEC", "600"))   # сколько секунд можно работать за запуск
FEED_BUDGET_SEC = 240
ACTIVE_STATUSES = {"active.enquiries", "active.tendering"}
FINAL_STATUSES = {"complete", "cancelled", "unsuccessful"}
AWARD_STATUSES = {"active.qualification", "active.awarded", "complete"}
CHECKED_KEEP_DAYS = 60
SENT_KEEP_DAYS = 120

METHOD_NAMES = {
    "aboveThreshold": "Открытые торги (с особенностями)",
    "aboveThresholdUA": "Открытые торги",
    "aboveThresholdEU": "Открытые торги (англ.)",
    "belowThreshold": "Упрощённая закупка",
    "priceQuotation": "Запрос цены (Prozorro Market)",
    "competitiveDialogueUA": "Конкурентный диалог",
    "competitiveDialogueEU": "Конкурентный диалог (англ.)",
    "competitiveOrdering": "Конкурентный отбор",
    "closeFrameworkAgreementSelectionUA": "Отбор по рамочному соглашению",
    "closeFrameworkAgreementUA": "Рамочное соглашение",
    "requestForProposal": "Запрос предложений",
    "esco": "ESCO (энергосервис)",
    "simple.defense": "Оборонная закупка",
}
STATUS_NAMES = {
    "active.enquiries": "уточнения",
    "active.tendering": "приём предложений",
    "active.pre-qualification": "преквалификация",
    "active.auction": "аукцион",
    "active.qualification": "квалификация",
    "active.awarded": "победитель определён",
    "complete": "завершён",
    "cancelled": "отменён",
    "unsuccessful": "не состоялся",
}

# ---------------------------------------------------------------- утилиты


def log(*a):
    print(datetime.now(KYIV).strftime("%H:%M:%S"), *a, flush=True)


def now_ts():
    return time.time()


def esc(s):
    return html.escape(str(s or ""), quote=False)


def esc_attr(s):
    """Для href="…": кавычка в ссылке иначе ломает всё сообщение."""
    return html.escape(str(s or ""), quote=True)


def http(url, data=None, headers=None, timeout=30, retries=3):
    hdrs = {"User-Agent": UA, "Accept": "application/json"}
    if headers:
        hdrs.update(headers)
    body = None
    if data is not None:
        if isinstance(data, (dict, list)):
            body = json.dumps(data).encode()
            hdrs.setdefault("Content-Type", "application/json")
        elif isinstance(data, str):
            body = data.encode()
        else:
            body = data
    last = None
    for attempt in range(retries):
        try:
            req = urllib.request.Request(url, data=body, headers=hdrs)
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.read()
        except urllib.error.HTTPError as e:
            last = e
            if e.code == 429:
                time.sleep(10 * (attempt + 1))
                continue
            if e.code < 500:
                raise  # 4xx не исправится от повтора
        except Exception as e:  # сеть, таймаут
            last = e
        if attempt + 1 < retries:
            time.sleep(2 * (attempt + 1))
    raise last


def http_json(url, **kw):
    return json.loads(http(url, **kw).decode("utf-8"))


def parse_dt(s):
    if not s:
        return None
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
    except (ValueError, AttributeError, TypeError):
        return None
    # время без пояса — киевское; иначе сравнение с datetime.now(timezone.utc) падает с TypeError
    return dt if dt.tzinfo else dt.replace(tzinfo=KYIV)


def with_kyiv(dt):
    """Пояс Киева только если его нет (не затираем смещение, которое прислала площадка)."""
    return dt if dt is None or dt.tzinfo else dt.replace(tzinfo=KYIV)


def fmt_dt(dt):
    if not dt:
        return "—"
    return dt.astimezone(KYIV).strftime("%d.%m.%Y %H:%M")


def fmt_money(amount, currency="UAH"):
    if amount is None:
        return "не указана"
    s = f"{amount:,.0f}".replace(",", " ")
    cur = {"UAH": "грн", "USD": "$", "EUR": "€"}.get(currency, currency)
    return f"{s} {cur}"


def days_left(dt):
    if not dt:
        return ""
    d = (dt - datetime.now(timezone.utc)).total_seconds() / 86400
    if d < 0:
        return " (срок прошёл)"
    if d < 1:
        h = int(d * 24)
        return f" (осталось {h} ч)"
    return f" (осталось {int(d)} дн.)"


# ---------------------------------------------------------------- состояние

class StateCorrupt(Exception):
    pass


def state_file():
    # читаем при каждом вызове: тесты и запуски могут менять STATE_DIR
    return os.path.join(os.environ.get("STATE_DIR", STATE_DIR), "state.json")


def load_state():
    """Нет файла — первый запуск ({}). Файл есть, но не читается — останавливаемся:
    иначе бот «забудет» всё, пришлёт тендеры заново и перезапишет память пустой."""
    try:
        with open(state_file(), encoding="utf-8") as f:
            st = json.load(f)
    except FileNotFoundError:
        return {}
    except Exception as e:
        raise StateCorrupt(f"state.json не читается: {e}") from e
    if not isinstance(st, dict):
        raise StateCorrupt("state.json не словарь")
    return st


def save_state(st):
    path = state_file()
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(st, f, ensure_ascii=False, separators=(",", ":"))
    os.replace(tmp, path)


RUN = {"start": time.time(), "st": None, "saved": 0.0}


def out_of_time():
    """Пора заканчивать: дальше рискуем, что GitHub убьёт задание и отправленное не запишется в память."""
    return now_ts() - RUN["start"] > STOP_AFTER_SEC


def checkpoint(st, every=20):
    """Промежуточное сохранение памяти после отправки — если запуск оборвётся, карточки не повторятся."""
    if RUN.get("st") is st and now_ts() - RUN["saved"] >= every:
        save_state(st)
        RUN["saved"] = now_ts()


def cb_key(key):
    """Ключ для кнопок коммерческого тендера: хэш полного ключа (первые 16 символов у Zakupivli совпадают)."""
    return "c~" + hashlib.sha1(key.encode()).hexdigest()[:20]


_TAG = re.compile(r"<(/?)([a-zA-Z][a-zA-Z0-9-]*)[^>]*>")


def split_html(text, limit=TG_LIMIT):
    """Делит HTML-сообщение на части по строкам; открытые теги закрываются в конце части и
    открываются заново в следующей, так что разметка и сущности (&amp;) никогда не режутся."""
    if len(text) <= limit:
        return [text]
    lines = []
    for ln in text.split("\n"):
        if len(ln) <= limit - 300:
            lines.append(ln)
        else:  # одна огромная строка — режем её простой текст
            plain = html.unescape(re.sub(r"<[^>]+>", "", ln))
            lines += [esc(plain[i:i + 600]) for i in range(0, len(plain), 600)]
    chunks, cur, stack, started = [], "", [], False
    for ln in lines:
        cand = cur + "\n" + ln if started else cur + ln
        if started and len(cand) > limit - 150:
            chunks.append(cur + "".join(f"</{n}>" for n, _ in reversed(stack)))
            cur = "".join(o for _, o in stack) + ln
        else:
            cur = cand
        started = True
        for m in _TAG.finditer(ln):
            name = m.group(2).lower()
            if m.group(1):
                for i in range(len(stack) - 1, -1, -1):
                    if stack[i][0] == name:
                        del stack[i]
                        break
            else:
                stack.append((name, m.group(0)))
    chunks.append(cur)
    return [c for c in chunks if c.strip()]


def fit_html(text, limit=TG_LIMIT):
    """Для правки сообщения (одно сообщение): обрезаем по целым строкам."""
    parts = split_html(text, limit - 10)
    return parts[0] + ("\n…" if len(parts) > 1 else "")


CFG_ERRORS = []


def _rx(p, default=None):
    """Регулярка из config.json; ошибка в одном слове не должна останавливать бота."""
    try:
        return re.compile(p, re.I)
    except re.error as e:
        CFG_ERRORS.append(f"{p[:60]} — {e}")
        return re.compile(default, re.I) if default else None


def load_config():
    with open(os.path.join(HERE, "config.json"), encoding="utf-8") as f:
        c = json.load(f)
    CFG_ERRORS.clear()
    c["_kw"] = [(r, label) for r, label in ((_rx(p), label) for p, label in c["keywords"]) if r]
    c["_ex"] = [r for r in (_rx(p) for p in c["exclude_words"]) if r]
    c["_cat"] = [(name, r, bool(main)) for name, r, main in ((n, _rx(p), m) for n, p, m in c.get("categories", [])) if r]
    c["_deye"] = _rx(c.get("deye_words") or "deye", "deye")
    c["_install"] = _rx(c.get("install_words") or "монтаж", "монтаж")
    CFG_LOGIN["on"] = bool((c.get("commercial") or {}).get("etender_login"))
    return c


# ---------------------------------------------------------------- Telegram

class TG:
    thread, err = None, ""

    def __init__(self):
        self.token = os.environ.get("TELEGRAM_TOKEN", "").strip()
        # «-100123» — группа, «-100123/3» — раздел № 3 этой группы
        self.chat, _, th = os.environ.get("TELEGRAM_CHAT_ID", "").strip().partition("/")
        self.chat, self.thread = self.chat.strip(), int(th) if th.strip().isdigit() else None
        self.err = ""
        self.dry = not (self.token and self.chat)
        self.sent_now = 0

    def call(self, method, payload, quiet=False):
        if not self.token:
            return None
        url = f"https://api.telegram.org/bot{self.token}/{method}"
        for attempt in range(4):
            try:
                return http_json(url, data=payload, timeout=30, retries=1)
            except urllib.error.HTTPError as e:
                body = e.read().decode("utf-8", "replace")
                if e.code == 429:
                    try:
                        wait = int(json.loads(body)["parameters"]["retry_after"])
                    except Exception:
                        wait = 5
                    if wait > TG_MAX_WAIT:
                        log("Telegram", method, f"429: ждать {wait} с — откладываю до следующей проверки")
                        return None
                    time.sleep(wait + 1)
                    continue
                if e.code >= 500:
                    time.sleep(3)
                    continue
                self.err = body[:300]
                if not quiet and "message is not modified" not in body:
                    log("Telegram", method, e.code, body[:300])
                return None
            except Exception as e:
                log("Telegram", method, e)
                # таймаут ответа: сообщение могло уже уйти — не повторяем сразу, иначе карточка придёт дважды
                if method.startswith("send") and "timed out" in str(e).lower():
                    return None
                time.sleep(3)
        return None

    def send(self, text, buttons=None, chat=None, reply_to=None):
        """Длинный текст уходит несколькими сообщениями; кнопки — под первым. Возвращает id первого."""
        if not self.token or not (chat or self.chat):
            log("[dry-run]\n" + re.sub(r"<[^>]+>", "", text))
            return None
        first = None
        for i, part in enumerate(split_html(text)):
            payload = {"chat_id": chat or self.chat, "text": part, "parse_mode": "HTML",
                       "disable_web_page_preview": True}
            if buttons and i == 0:
                payload["reply_markup"] = {"inline_keyboard": buttons}
            if self.thread and (chat or self.chat) == self.chat:
                payload["message_thread_id"] = self.thread
            if first or (reply_to and reply_to > 0):  # отрицательный номер — карточка осталась в прежней группе
                payload["reply_to_message_id"] = first or reply_to
                payload["allow_sending_without_reply"] = True
            if self.sent_now:
                time.sleep(TG_GAP_SEC)  # лимит Telegram для групп
            self.sent_now += 1
            self.err = ""
            r = self.call("sendMessage", payload)
            if not r and payload.get("message_thread_id") and "thread not found" in self.err:  # раздел удалили — пишем в общий
                payload.pop("message_thread_id")
                r = self.call("sendMessage", payload)
            mid = r["result"]["message_id"] if r and r.get("ok") else None
            if i == 0:
                if mid is None:
                    return None
                first = mid
        return first


def chat_moved(st, tg):
    """Бота перевели в другую группу. Номера старых карточек там означают чужие сообщения, поэтому помечаем их
    минусом: обновления придут новым сообщением, а не ответом. В новую группу — список открытых тендеров."""
    if not tg.token or not tg.chat:
        return False
    mark = hashlib.sha1(tg.chat.encode()).hexdigest()[:12]  # память лежит в открытой ветке: айди группы туда не пишем
    old = st.get("chat")
    if old == mark:
        return False
    if old is None and not tg.thread:
        st["chat"] = mark
        return False
    cards = [v for part in ("sent", "comm_sent", "plans_sent") for v in st.get(part, {}).values() if isinstance(v, dict)]
    now, rows = datetime.now(timezone.utc), []
    for v in cards:
        end = parse_dt(v.get("end"))
        if v.get("mid") and not v.get("final") and not v.get("silent") and v.get("title") and end and end > now:
            rows.append((end, v))
    rows.sort(key=lambda x: x[0])
    text = "✅ <b>Бот тендеров теперь работает в этом разделе.</b> Новые тендеры будут приходить сюда."
    if rows:
        text += f"\n\n<b>Сейчас открыты: {len(rows)}</b>\n" + "\n".join(
            f"• <a href=\"{esc(v.get('url') or TENDER_URL.format(v.get('tid')))}\">{esc(short(v['title'], 110))}</a> — до {fmt_dt(e)}" for e, v in rows[:30])
    if tg.send(text) is None:
        log("Новая группа не приняла сообщение: бот ещё не добавлен?", tg.err)
        return None
    for v in cards:
        if (v.get("mid") or 0) > 0:
            v["mid"] = -v["mid"]
    (st.get("digest") or {}).pop("msgs", None)
    st["chat"] = mark
    return True


def alert_once(st, tg, key, text, every_hours=12):
    al = st.setdefault("alerts", {})
    if now_ts() - al.get(key, 0) < every_hours * 3600:
        return
    al[key] = now_ts()
    tg.send(text)


# ---------------------------------------------------------------- фильтр

# «генератор інверторний», «інверторних бензинових генераторів» — это генератор, а не инвертор:
# слово «інвертор» в таком сочетании не делает тендер гибридной станцией и не сопоставляется с прайсом инверторов
GEN_INV = re.compile(r"(генератор\w*(?:\s+[\w'’-]+){0,2}?\s+)інверторн\w*|інверторн\w*((?:\s+[\w'’-]+){0,2}?\s+генератор)", re.I)


def no_gen_inverter(s):
    return GEN_INV.sub(lambda m: (m.group(1) or "") + "_" + (m.group(2) or ""), s or "")


def tender_texts(t):
    """Текст для поиска слов: название, описание, лоты и позиции.

    В больших закупках (много позиций) одно слово в мелкой позиции («ролик інвертора»
    среди 140 позиций оргтехники) — не повод присылать тендер. Поэтому позиции
    учитываются, только если их немного или подходящих среди них не меньше трети.
    """
    head = [t.get("title"), t.get("description"), t.get("title_en")]
    for lot in t.get("lots") or []:
        head += [lot.get("title"), lot.get("description")]
    items = [" ".join(filter(None, [it.get("description"), it.get("description_en")])) for it in t.get("items") or []]
    return no_gen_inverter(" \n ".join(p for p in head if p).lower()), [no_gen_inverter(i.lower()) for i in items if i]


def text_hits(t, cfg):
    head, items = tender_texts(t)
    labels = []
    for rx, label in cfg["_kw"]:
        if rx.search(head):
            labels.append(label)
    item_labels = {}
    matched_items = 0
    for it in items:
        hit = False
        for rx, label in cfg["_kw"]:
            if rx.search(it):
                item_labels[label] = 1
                hit = True
        matched_items += hit
    if items and matched_items and (len(items) <= 3 or matched_items / len(items) >= 1 / 3):
        labels += [l for l in item_labels if l not in labels]
    return labels


def tender_cpvs(t):
    out = []
    for it in t.get("items") or []:
        c = (it.get("classification") or {})
        if c.get("id"):
            out.append((c["id"], c.get("description") or ""))
    return out


def tender_regions(t):
    regs = []
    addr = ((t.get("procuringEntity") or {}).get("address") or {})
    regs.append(" ".join(filter(None, [addr.get("region"), addr.get("locality")])))
    for it in t.get("items") or []:
        a = it.get("deliveryAddress") or {}
        regs.append(" ".join(filter(None, [a.get("region"), a.get("locality")])))
    return [r for r in regs if r.strip()]


def is_home(t, cfg):
    words = cfg["home_region_words"]
    place = (t.get("_place") or (None,))[0]
    if place and any(w in place.lower() for w in words):
        return True  # объект в Одесской области по описанию/документации
    return any(any(w in r.lower() for w in words) for r in tender_regions(t))


def tender_value(t):
    v = t.get("value") or {}
    amount, cur = v.get("amount"), v.get("currency") or "UAH"
    if amount is None and t.get("lots"):
        s = [((l.get("value") or {}).get("amount") or 0) for l in t["lots"]]
        amount = sum(s) or None
        cur = ((t["lots"][0].get("value") or {}).get("currency")) or cur
    return amount, cur, v.get("valueAddedTaxIncluded")


RATES = {"UAH": 1.0, "USD": 42.0, "EUR": 48.0}  # запасные курсы, если НБУ недоступен


def load_rates():
    try:
        data = http_json("https://bank.gov.ua/NBUStatService/v1/statdirectory/exchange?json", retries=2, timeout=15)
        for r in data:
            if r.get("cc") in ("USD", "EUR", "GBP", "PLN", "CHF"):
                RATES[r["cc"]] = float(r["rate"])
    except Exception as e:
        log("Курсы НБУ недоступны, беру запасные:", e)


def to_uah(amount, cur):
    """None — сумма не указана или валюта неизвестна (раньше молча считалась по курсу доллара)."""
    if amount is None:
        return None
    rate = RATES.get(cur or "UAH")
    if rate is None:
        log("Неизвестная валюта, сумма не пересчитана:", cur)
        return None
    return amount * rate


VAT = 0.20


def budget_net_uah(t):
    """Бюджет тендера в грн без НДС — для сравнения с прайсом (цены прайса и оценка без НДС).
    Prozorro: valueAddedTaxIncluded=False — сумма уже без НДС; True или не указано — считаем, что с НДС."""
    amount, cur, vat = tender_value(t)
    uah = to_uah(amount, cur) if amount else None
    if uah is None:
        return None
    return uah if vat is False else uah / (1 + VAT)


# «встановлення ділових відносин», «встановлення ціни» и т.п. — это не монтаж
NOT_INSTALL = re.compile(r"встановлен\w*\s+(ділових|договірних|партнерських|господарських|відносин|цін|ціни|термін|строк|вимог|порядк|факт|особ|контакт)\w*", re.I)

WORK_KIND = {"install": "🛠 <b>Монтаж</b> (с установкой)", "supply": "📦 <b>Поставка</b> (без монтажа)",
             "services": "🔧 <b>Услуги</b>", "unclear": "❓ <b>Поставка или монтаж — не указано</b>, смотрите документацию"}


def work_kind(t, cfg):
    """install / supply / services / unclear — что именно заказывают."""
    head, items = tender_texts(t)
    if cfg["_install"].search(NOT_INSTALL.sub(" ", head + " " + " ".join(items))):
        return "install"
    cat = proc_category(t)
    if cat == "works":
        return "install"
    if cat == "services":
        return "services"
    if cat == "goods" or t.get("_pieces"):
        return "supply"
    return "unclear"


def proc_category(t):
    """goods / works / services. У планов поля нет — определяем по CPV: 45… работы, 50… и выше услуги."""
    if t.get("mainProcurementCategory"):
        return t["mainProcurementCategory"]
    cpvs = [c for c, _ in tender_cpvs(t) if c]
    if not cpvs:
        # без CPV (донорские, часть коммерческих): «Procurement of … / Закупівля …» без слов о монтаже — поставка
        if re.match(r"\s*(procurement|supply|purchase|закупівля|придбання|поставка)\b", t.get("title") or "", re.I):
            return "goods"
        return None
    if any(c.startswith("45") for c in cpvs):
        return "works"
    if all(int(c[:2]) >= 50 for c in cpvs if c[:2].isdigit()):
        return "services"
    return "goods"


def match_tender(t, cfg):
    """Возвращает (подходит_ли, причины, домашний_регион, сумма_в_грн, пояснение_отказа)."""
    if t.get("procurementMethodType") in cfg["skip_method_types"]:
        return False, [], False, None, "тип без конкуренции"
    title = (t.get("title") or "").lower()
    reasons = []
    cpvs = tender_cpvs(t)
    for cid, desc in cpvs:
        code = cid.split("-")[0]
        for pref, label in cfg["cpv_strong"].items():
            if code.startswith(pref):
                r = f"CPV {cid} ({label})"
                if r not in reasons:
                    reasons.append(r)
    for label in text_hits(t, cfg):
        r = f"слово «{label}»"
        if r not in reasons:
            reasons.append(r)
    if not reasons:
        return False, [], False, None, "нет кодов CPV и слов из фильтра"
    for rx in cfg["_ex"]:
        if rx.search(title):
            return False, reasons, False, None, f"в названии есть исключённое слово ({rx.pattern})"
    # покупка электроэнергии, где «сонячн» встретилось случайно
    el = cfg.get("exclude_only_electricity_cpv") or []
    if cpvs and el and all(any(c.startswith(p) for p in el) for c, _ in cpvs) and not any(r.startswith("CPV") for r in reasons):
        return False, reasons, False, None, "закупка электроэнергии"
    if cfg.get("skip_goods") and proc_category(t) == "goods":
        head, items = tender_texts(t)
        if not cfg["_install"].search(NOT_INSTALL.sub(" ", head + " " + " ".join(items))):
            return False, reasons, False, None, "чистая поставка товара без монтажа"
    home = is_home(t, cfg)
    amount, cur, _ = tender_value(t)
    uah = to_uah(amount, cur)
    # сумма в неизвестной валюте: порог проверить нельзя — не отсеиваем, пусть решит человек
    cmp_uah = uah if uah is not None else (None if amount is None else float("inf"))
    if home:
        if cfg.get("home_min_uah") and (cmp_uah or 0) < cfg["home_min_uah"]:
            return False, reasons, home, uah, "сумма ниже порога для Одесской области"
        return True, reasons, home, uah, ""
    if cfg.get("only_home"):
        return False, reasons, home, uah, "не Одесская область"
    if not cfg.get("outside_min_uah"):
        return True, reasons, home, uah, ""
    if cmp_uah is None or cmp_uah < cfg["outside_min_uah"]:
        return False, reasons, home, uah, f"не Одесская область и сумма {fmt_money(uah)} меньше {fmt_money(cfg['outside_min_uah'])}"
    return True, reasons, home, uah, ""


# ---------------------------------------------------------------- сообщения

def plural(n, one, few, many):
    n = abs(int(n)) % 100
    if 11 <= n <= 14:
        return many
    return {1: one, 2: few, 3: few, 4: few}.get(n % 10, many)


def short(s, n):
    s = re.sub(r"\s+", " ", str(s or "")).strip()
    return s if len(s) <= n else s[: n - 1] + "…"


_RU_CACHE = {}


def _lat_cyr(s):
    return len(re.findall(r"[A-Za-z]", s)), len(re.findall(r"[А-Яа-яІіЇїЄєҐґЁё]", s))


def to_ru(s, n=None):
    """Английский текст карточки — по-русски. «Укр / English» — берём украинскую часть.
    Остальное (украинский, русский) не трогаем. Если перевод не получился — оставляем как есть."""
    s = re.sub(r"\s+", " ", str(s or "")).strip()
    if not s:
        return s
    parts = [x.strip() for x in re.split(r"\s+/\s+", s) if x.strip()]
    if len(parts) > 1:
        cyr = [x for x in parts if _lat_cyr(x)[1] > _lat_cyr(x)[0]]
        if cyr:
            s = " / ".join(dict.fromkeys(cyr))
    lat, cyr = _lat_cyr(s)
    if lat > max(8, cyr) and os.environ.get("NO_TRANSLATE") != "1":
        if s not in _RU_CACHE:
            try:
                q = urllib.parse.urlencode({"client": "gtx", "sl": "auto", "tl": "ru", "dt": "t", "q": s[:1500]})
                data = http_json("https://translate.googleapis.com/translate_a/single?" + q, timeout=15, retries=2)
                _RU_CACHE[s] = "".join(seg[0] for seg in (data[0] or []) if seg and seg[0]).strip() or s
            except Exception as e:
                log("перевод:", type(e).__name__, e)
                _RU_CACHE[s] = s
        s = _RU_CACHE[s]
    return short(s, n) if n else s


def short_address(a, brief=False):
    """Адрес заказчика без «Україна», индекса и лишних слов; brief — только населённый пункт и область."""
    parts = []
    for p in re.split(r"\s*,\s*", str(a or "")):
        p = p.strip()
        if not p or re.fullmatch(r"(?i)україна|ukraine|\d{5}", p):
            continue
        p = re.sub(r"(?i)^місто\s+", "м. ", p)
        p = re.sub(r"(?i)^село\s+", "с. ", p)
        if re.fullmatch(r"[А-ЯІЇЄҐ][\w'’-]+(?:ська|цька|зька)", p):
            p += " обл."
        street = re.search(r"(?i)\b(вул|вулиця|просп|проспект|пров|провулок|бульв|бульвар|пл|площа|буд|будинок|кв|квартира|оф|офіс)\b|\d", p)
        if street:
            if brief:
                continue
            p = et_street(p)
            p = re.sub(r"(?i)\s+кв(?:\.|артира)?\s*\S+$", "", p)
        if p not in parts:
            parts.append(p)
    return ", ".join(parts)


def region_label(t):
    addr = ((t.get("procuringEntity") or {}).get("address") or {})
    reg = addr.get("region") or ""
    loc = addr.get("locality") or ""
    return ", ".join(x for x in [loc, reg] if x and x not in ("",))


def tender_category(t, cfg):
    """Ярлык по названию (а если не нашёлся — по названию и позициям). Возвращает (ярлык, главный_ли)."""
    head, items = tender_texts(t)
    for text in (head, head + " " + " ".join(items)):
        for name, rx, main in cfg.get("_cat", []):
            if rx.search(text):
                return name, main
    return "📦 Другое", False


def tender_message(t, reasons, home, uah, cfg=None):
    tid = t.get("tenderID") or t.get("id")
    pe = t.get("procuringEntity") or {}
    amount, cur, vat = tender_value(t)
    end = parse_dt((t.get("tenderPeriod") or {}).get("endDate"))
    enq = parse_dt((t.get("enquiryPeriod") or {}).get("endDate"))
    cat, main = tender_category(t, cfg) if cfg else ("☀️ Тендер", False)
    where = "Одесская область" if home else "другая область, крупный"
    head = f"{'🔥 ' if main and home else ''}<b>{esc(cat)}</b> · {where}"
    flags = []
    if end and cfg and (end - datetime.now(timezone.utc)).total_seconds() < cfg.get("urgent_days", 3) * 86400:
        flags.append("⚡ Срочно: мало времени на подготовку")
    if cfg and is_deye(t, cfg):
        flags.append("🟢 Deye — наше оборудование")
    money = fmt_money(amount, cur)
    if cur and cur != "UAH" and uah:
        money += f" (≈ {fmt_money(uah)})"
    if amount is not None:
        money += " с НДС" if vat else (" без НДС" if vat is False else "")
    lines = [head] + flags + ["", f"<b>{esc(short(t.get('title'), 300))}</b>", ""]
    lines.append(f"🏛 Заказчик: {esc(short(pe.get('name'), 150))}")
    reg = region_label(t)
    if reg:
        lines.append(f"📍 {esc(reg)}")
    deliv = sorted({", ".join(filter(None, [(i.get('deliveryAddress') or {}).get('locality'), (i.get('deliveryAddress') or {}).get('region')]))
                    for i in t.get("items") or [] if i.get("deliveryAddress")} - {"", reg})
    if deliv:
        lines.append(f"🚚 Поставка/работы: {esc(short('; '.join(deliv), 150))}")
    lines.append(f"💰 Ожидаемая стоимость: {money}")
    if t.get("lots") and len(t["lots"]) > 1:
        lines.append(f"📦 Лотов: {len(t['lots'])}")
    lines.append(f"📋 {METHOD_NAMES.get(t.get('procurementMethodType'), t.get('procurementMethodType'))}")
    if PROC_CATEGORY.get(proc_category(t)):
        lines.append(PROC_CATEGORY[proc_category(t)])
    if t.get("status") == "active.enquiries" and enq:
        lines.append(f"❓ Вопросы до: {fmt_dt(enq)}")
    lines.append(f"⏳ Предложения до: <b>{fmt_dt(end)}</b>{days_left(end)}")
    items = t.get("items") or []
    if items:
        it_lines = []
        for it in items[:5]:
            q = it.get("quantity")
            unit = ((it.get("unit") or {}).get("name")) or ""
            qs = f" — {q:g} {unit}".rstrip() if isinstance(q, (int, float)) else ""
            it_lines.append(f"• {esc(short(it.get('description'), 120))}{esc(qs)}")
        if len(items) > 5:
            it_lines.append(f"• … и ещё {len(items) - 5}")
        lines += ["", "<b>Что закупают:</b>"] + it_lines
    lines += ["", "🔎 Почему попал: " + esc("; ".join(reasons[:4]))]
    lines.append(f"🆔 {esc(tid)}")
    buttons = vote_keyboard({}, TENDER_URL.format(tid), "t" + (t.get("id") or "")[:16])
    return "\n".join(lines), buttons


def is_deye(t, cfg):
    head, items = tender_texts(t)
    return bool(cfg["_deye"].search(head + " " + " ".join(items)))


# ---------------------------------------------------------------- кнопки «Берём / Не наше / Взял себе»

VOTE_LABELS = {"y": "👍 Берём", "n": "👎 Не наше"}


def vote_names(s, act):
    """Кто за этот вариант: нажавшие в группе и тот, кто решил в CRM."""
    names = list((s.get("votes") or {}).get(act) or [])
    if s.get("pick") == act:
        names.append((s.get("pick_by") or "решено") + " (CRM)")
    return names


def digest_keyboard(st, rows):
    """Кнопки под списком тендеров: на каждый номер своя пара. rows — [[номер, ключ записи], …]."""
    out = []
    for num, k in rows:
        s = st.get("comm_sent", {}).get(k)
        if not isinstance(s, dict):
            continue
        line = []
        for act in ("y", "n"):
            names = vote_names(s, act)
            line.append({"text": short(f"{num}. " + (VOTE_LABELS[act].split()[0] + " " + ", ".join(names) if names else VOTE_LABELS[act]), 40),
                         "callback_data": f"v:{act}:{cb_key(k)}"})
        out.append(line)
    return out


def redraw_votes(st, tg, k, rec, key, mid=None, chat=None):
    """Перерисовать кнопки: под карточкой или под списком, где стоит этот тендер."""
    msgs = (st.get("digest") or {}).get("msgs") or {}
    hits = [m for m, rows in msgs.items() if any(x[1] == k for x in rows)] if key[:1] == "c" else []
    for m in hits:
        tg.call("editMessageReplyMarkup", {"chat_id": chat or tg.chat, "message_id": int(m),
                                           "reply_markup": {"inline_keyboard": digest_keyboard(st, msgs[m])}})
    mid = mid or rec.get("mid") or 0
    if mid > 0 and str(mid) not in hits:
        url = rec.get("url") or (PLAN_URL if key.startswith("p") else TENDER_URL).format(rec.get("tid"))
        tg.call("editMessageReplyMarkup", {"chat_id": chat or tg.chat, "message_id": mid,
                                           "reply_markup": {"inline_keyboard": vote_keyboard(rec, url, key)}})


def vote_keyboard(s, url, key):
    """Кнопки под тендером. s — запись из памяти (голоса), key — t/p + 16 символов id."""
    v = s.get("votes") or {}
    row = []
    for act in ("y", "n"):
        names = vote_names(s, act)
        label = VOTE_LABELS[act] + (": " + ", ".join(names) if names else "")
        row.append({"text": short(label, 40), "callback_data": f"v:{act}:{key}"})
    open_text = {"p": "Открыть план", "c": "Открыть на площадке"}.get(key[:1], "Открыть в Prozorro")
    return [[{"text": open_text, "url": url}], row]


def find_by_key(st, key, mid=None):
    """Запись по ключу кнопки. Новые кнопки: c~<хэш> — точное совпадение.
    Старые (c + 16 символов) — по префиксу; среди совпавших берём ту, чьё сообщение нажали."""
    kind, pref = key[:1], key[1:]
    store = {"p": st.get("plans_sent", {}), "c": st.get("comm_sent", {})}.get(kind, st.get("sent", {}))
    if pref.startswith("~"):
        for k, rec in store.items():
            if cb_key(k) == key:
                return k, rec
        return None, None
    hits = [(k, rec) for k, rec in store.items() if k.startswith(pref)]
    if mid is not None:
        for k, rec in hits:
            if rec.get("mid") == mid:
                return k, rec
    return hits[0] if hits else (None, None)


def handle_vote(st, tg, cq):
    data = cq.get("data") or ""
    user = cq.get("from") or {}
    name = short(" ".join(filter(None, [user.get("first_name"), user.get("last_name")])) or user.get("username") or "?", 20)
    uid = str(user.get("id") or name)
    msg = cq.get("message") or {}
    parts = data.split(":")
    if len(parts) != 3 or parts[0] != "v":
        return
    act, key = parts[1], parts[2]
    k, rec = find_by_key(st, key, msg.get("message_id"))
    if not rec:
        tg.call("answerCallbackQuery", {"callback_query_id": cq["id"], "text": "Этот тендер бот уже не помнит"}, quiet=True)
        return
    v = rec.setdefault("votes", {})
    note = ""
    if act in ("y", "n"):
        # голос привязан к id пользователя (два «Ивана» больше не мешают друг другу); имена — только для кнопок
        who = v.setdefault("u", {})
        prev = who.get(uid)
        if prev:
            pact, pname = prev
            if pname in v.get(pact, []):
                v[pact].remove(pname)
        else:  # голоса до 12.2026 записаны только именем: «ничьё» имя считаем голосом этого человека
            def unclaimed(a):
                return v.get(a, []).count(name) > sum(1 for x in who.values() if x == [a, name])
            pact = next((a for a in ("y", "n") if unclaimed(a)), None)
            if pact:
                v[pact].remove(name)
        if pact == act:
            who.pop(uid, None)
            note = "Отметка снята"
        else:
            v.setdefault(act, []).append(name)
            who[uid] = [act, name]
            note = "Отмечено: " + VOTE_LABELS[act]
    else:
        note = "Эта кнопка больше не используется"
    redraw_votes(st, tg, k, rec, key, msg.get("message_id"), (msg.get("chat") or {}).get("id"))
    tg.call("answerCallbackQuery", {"callback_query_id": cq["id"], "text": note}, quiet=True)


def award_summary(t):
    awards = [a for a in t.get("awards") or [] if a.get("status") == "active"]
    if not awards:
        return None
    parts = []
    for a in awards[:3]:
        sup = (a.get("suppliers") or [{}])[0]
        v = a.get("value") or {}
        parts.append(f"{esc(short(sup.get('name') or (sup.get('identifier') or {}).get('legalName'), 120))} — {fmt_money(v.get('amount'), v.get('currency') or 'UAH')}")
    bids = [b for b in t.get("bids") or [] if b.get("status") in ("active", "unsuccessful", None)]
    return parts, len(bids)


# ---------------------------------------------------------------- CRM

CRM_URL = "https://solaris-crm.pages.dev/api/sync"


def crm_id(pref, k):
    """id как уже записано в CRM: 16 символов ключа, у Zakupivli.Pro — полный (начала совпадают)."""
    return pref + re.sub(r"[^\w.-]", "_", k[:70] if k.startswith("zk") else k[:16])


def crm_pull(st, tg):
    """Решения «Берём» и «Не наше», принятые в CRM: кнопки в группе и короткое сообщение, кто что решил."""
    key = os.environ.get("CRM_SYNC_KEY", "").strip()
    if not key or not tg.token or not tg.chat:
        return 0
    picks = http_json(CRM_URL, data={"ops": [], "picks": True}, headers={"Authorization": "Bearer " + key})
    try:
        st["crm_rate"] = float(str(picks.get("rate") or "").replace(" ", "").replace(",", "."))
    except ValueError:
        pass
    picks = picks.get("picks") or []
    ids = {crm_id(p, k): (p, k, r) for p, part in (("t", "sent"), ("c", "comm_sent"))
           for k, r in st.get(part, {}).items() if isinstance(r, dict) and r.get("title")}
    new = []
    for x in picks:
        p, k, r = ids.get(x.get("id")) or (None, None, None)
        if not r or not x.get("at") or x["at"] <= (r.get("pick_at") or 0):
            continue
        was, now_ = r.get("pick") or "", x.get("pick") if x.get("pick") in ("y", "n") else ""
        r["pick_at"], r["pick_by"] = x["at"], short(str(x.get("by") or ""), 20)
        had = was or (r.get("votes") or {}).get("y") or (r.get("votes") or {}).get("n")
        if now_:
            r["pick"] = now_
        else:  # «Снять решение» в CRM стирает и отметки из группы, как и на экране CRM
            r.pop("pick", None)
            r.pop("votes", None)
        redraw_votes(st, tg, k, r, cb_key(k) if p == "c" else "t" + k[:16])
        # госзакупки в группу не присылаются: о них пишем, только если их берут
        if (now_ != was if now_ else had) and (r.get("mid") or r.get("digest") or now_ == "y"):
            new.append((k, r, now_))
    if not new:
        return 0
    text = "\n\n".join(f"{ {'y': '👍', 'n': '👎'}.get(v, '↩️') } <b>{esc(r['pick_by'] or 'В CRM')}</b>: "
                       f"{ {'y': 'берём', 'n': 'не наше'}.get(v, 'решение снято') }\n"
                       f"<a href=\"{esc_attr(r.get('url') or TENDER_URL.format(r.get('tid')))}\">{esc(short(to_ru(r['title']), 150))}</a>" for _, r, v in new[:15])
    msgs = (st.get("digest") or {}).get("msgs") or {}
    k, r, _ = new[0]
    reply = (r.get("mid") or next((int(m) for m, rows in msgs.items() if any(x[1] == k for x in rows)), None)) if len(new) == 1 else None
    tg.send(text + (f"\n\nИ ещё {len(new) - 15}" if len(new) > 15 else ""), reply_to=reply)
    log("Решения из CRM:", len(new))
    return len(new)


def crm_docs(st):
    """Тендеры из памяти бота в том виде, в каком их хранит CRM: {id: данные}. Решения из CRM (pick, dealId) бот не трогает."""
    out = {}
    for pref, store in (("t", st.get("sent", {})), ("c", st.get("comm_sent", {}))):
        for k, r in store.items():
            if not isinstance(r, dict) or not r.get("title"):
                continue
            d = {f: r[f] for f in ("tid", "title", "cat", "end", "uah", "at", "final", "digest", "award",
                                  "kind", "est", "est_lo", "est_hi", "est_by", "vol", "place", "place_kind", "places", "company") if r.get(f) is not None}
            d["home"] = bool(r.get("home"))
            if r.get("info"):  # CRM дописывает поля поверх старых: пустое значение стирает прежний адрес и объём
                for f in ("place", "place_kind", "vol"):
                    d.setdefault(f, "")
                d.setdefault("places", [])
            d["src"] = r.get("src") or "prozorro"
            d["url"] = r.get("url") or (TENDER_URL.format(r.get("tid")) if pref == "t" else "")
            if r.get("place_manual"):
                d["place"], d["place_kind"] = short(str(r["place_manual"]), 200), "object"
            v = r.get("votes") or {}
            if v:
                d["votes"] = {a: list(v.get(a) or []) for a in ("y", "n")}
            out[crm_id(pref, k)] = d
    return out


def crm_sync(st, limit=150):
    """Отправляет в CRM только новое и изменившееся. Нет секрета CRM_SYNC_KEY — ничего не делает."""
    key = os.environ.get("CRM_SYNC_KEY", "").strip()
    if not key:
        return 0
    seen, todo, docs = st.setdefault("crm", {}), [], crm_docs(st)
    for i, d in docs.items():
        h = hashlib.sha1(json.dumps(d, sort_keys=True, ensure_ascii=False).encode()).hexdigest()[:12]
        if seen.get(i) != h:
            todo.append((i, d, h))
    for n in range(0, min(len(todo), limit), 30):  # у Cloudflare не больше 50 обращений к базе за один запрос
        part = todo[n:n + 30]
        r = http_json(CRM_URL, data={"ops": [{"col": "tenders", "id": i, "data": d, "merge": True} for i, d, _ in part]},
                      headers={"Authorization": "Bearer " + key})
        if not r.get("ok"):
            raise RuntimeError("CRM: " + str(r)[:200])
        seen.update({i: h for i, _, h in part})
    for i in [x for x in seen if x not in docs]:
        del seen[i]
    if todo:
        log(f"CRM: отправлено {min(len(todo), limit)} из {len(todo)}")
    return min(len(todo), limit)


# ---------------- что показать в CRM: вид работ, примерная стоимость, адрес

INFO_V = 4  # поднять, если поменялся расчёт: бот пересчитает открытые тендеры
SUPPLY_WORDS = re.compile(r"постач|поставк|закупівл|закупк|придбан|procure|supply|purchase", re.I)
_OBL = r"[А-ЯІЇЄҐ][а-яіїєґ'’ʼ-]+(?:ськ|цьк|зьк)(?:а|ої|ій|у|их)"
TITLE_REGION = re.compile(rf"\b(?:м|с|смт)\.\s?[А-ЯІЇЄҐ][\w'’ʼ-]+(?:\s[А-ЯІЇЄҐ][\w'’ʼ-]+)?|(?:{_OBL}(?:\s*,\s*|\s+(?:та|і|й)\s+))*{_OBL}\s+(?:обл\.|област\w*)")


def title_regions(title):
    """Город и области из названия: «в м. Харків та в Дніпропетровській області» → «м. Харків, Дніпропетровська обл.»"""
    out = []
    for m in TITLE_REGION.finditer(title or ""):
        x = m.group(0)
        for o in (re.findall(_OBL, x) if re.search(r"обл", x) else []):
            o = re.sub(r"(ськ|цьк|зьк)(?:а|ої|ій|у|их)$", r"\1а", o) + " обл."
            if o not in out:
                out.append(o)
        if not re.search(r"обл", x) and x not in out:
            out.append(x)
    return ", ".join(out)


MONTAGE_STRONG = re.compile(r"монтажн\w*|з монтаж|та монтаж|пусконалагодж|під ключ|будівельн\w*[^.\n]{0,40}робіт|turnkey|installation (?:works|services)", re.I)
FOR_INSTALL = re.compile(r"((?:обладнанн|матеріал|комплект|конструкц|кріпленн)\w*[^.;]{0,80}?)\bдля\s+(?:монтаж|встановлен|будівництв)\w*", re.I)


def crm_kind(t, cfg):
    """install / both / supply / services / unclear. both — поставка вместе с монтажом."""
    # «обладнання та матеріали для монтажу СЕС» — это поставка: монтаж тут назначение, а не работа
    x = dict(t, title=FOR_INSTALL.sub(r"\1", t.get("title") or ""))
    head = x["title"] + " " + re.sub(r"<[^>]+>", " ", str(t.get("description") or ""))
    k = "unclear" if t.get("_unclear") else work_kind(x, cfg)
    supply = bool(SUPPLY_WORDS.search(head))
    if k in ("supply", "unclear") and MONTAGE_STRONG.search(FOR_INSTALL.sub(r"\1", " ".join(b for _, b in t.get("_texts") or []))):
        return "both"
    if k == "install":
        return "both" if supply else k
    if k == "unclear" and (supply or re.search(r"обладнанн|комплект|equipment|\bunits?\b|модул|панелей|інвертори|акумулятори", head, re.I)):
        return "supply"
    return k


# несколько объектов или лотов: адрес и объём из текста — только часть закупки
MULTI = re.compile(r"\b(?:установ(?:ах|и)?|закладів|закладах|об['’ʼ]?єкт(?:ів|ах)|institutions|facilities)\b|\blots?\s*\d+\s*[-–]\s*\d|лот\s*№?\s*\d.*лот\s*№?\s*\d", re.I | re.S)


def clean_place(p):
    """Убирает мусор вокруг адреса: «робіт /Address: …», «(Коригування)»."""
    p = re.sub(r"^.*\b(?:address|адреса?)\s*:\s*", "", p or "", flags=re.I | re.S)
    p = re.sub(r"\s*\((?:коригування|корегування)\)", "", p, flags=re.I)
    p = p.strip(" ,;/»\"")
    return p + "." if re.search(r"\sобл$", p) else p


def crm_place(t, cfg):
    p, k = _crm_place(t, cfg)
    p = clean_place(p)
    if not p:
        return None, None
    title = t.get("title") or ""
    street = _ADDR_STREET.search(title)
    if k == "object" and street and not _ADDR_STREET.search(p) and re.match(r"(?:м|с|смт)\.", p):
        p = street.group(0).strip() + ", " + p
    if k == "buyer" and not re.search(r"[а-яіїєґ]", p, re.I) and not re.search(r"ukrain|oblast|kyiv", p, re.I):
        return None, None  # заграничный офис заказчика — не место работ
    if k == "object" and MULTI.search(title) and re.search(r"\d", p):
        p += " и другие объекты"
    return short(p, 200), k


def _crm_place(t, cfg):
    """(адрес, "object" — место монтажа или доставки / "buyer" — только адрес заказчика)."""
    try:
        p = locate_object(t, cfg)[0]
    except Exception as e:
        log("CRM, адрес:", type(e).__name__, e)
        p = None
    title = t.get("title") or ""
    if not p:
        p = find_place([("название", title)])[0]
    if p:
        return short(p, 200), "object"
    for i in t.get("items") or []:
        a = i.get("deliveryAddress") or {}
        p = short_address(", ".join(str(a[k]) for k in ("streetAddress", "locality", "region") if a.get(k)))
        if p:
            return short(p, 200), "object"
    street = _ADDR_STREET.search(title)
    p = ", ".join(x for x in (street and street.group(0).strip(), title_regions(title)) if x)
    if p:
        return short(p, 200), "object"
    p = short_address(region_label(t))
    return (short(p, 200), "buyer") if p and p.lower() not in ("одес", "україна") else (None, None)


def similar_uah(st, cat):
    """(низ, середина, верх) сумм госзакупок той же категории из памяти бота; None — мало данных."""
    v = sorted(r["uah"] for r in st.get("sent", {}).values()
               if isinstance(r, dict) and (cat is None or r.get("cat") == cat) and (r.get("uah") or 0) >= 100000)
    if len(v) < 8 and cat is not None:
        return similar_uah(st, None)
    return (v[len(v) // 4], v[len(v) // 2], v[len(v) * 3 // 4]) if len(v) >= 8 else None


def round_uah(x):
    return int(round(x, -4 if x >= 1e6 else -3))


def crm_info(st, cfg, rec, t):
    """Дописывает в запись тендера поля для карточки CRM. Сумма есть всегда: бюджет, расчёт бота или разброс по похожим."""
    for k in ("uah", "est", "est_lo", "est_hi", "est_by", "vol", "place", "place_kind", "places"):
        rec.pop(k, None)
    rec["kind"] = crm_kind(t, cfg)
    p, pk = crm_place(t, cfg)
    if p:
        rec["place"], rec["place_kind"] = p, pk
    if t.get("_places"):
        rec["places"] = t["_places"]
    who = (t.get("procuringEntity") or {}).get("name")
    if who and not rec.get("company"):
        rec["company"] = short(who, 150)
    amount, cur, _ = tender_value(t)
    uah = to_uah(amount, cur) if amount else None
    if uah:
        rec["uah"] = round(uah, 2)
    usd, total = RATES.get("USD") or 42, None
    try:
        v = work_volume(t, cfg)
        # «2 лот» с названием всего тендера — не позиция: без мощности или модели прайс подставит случайный товар
        exact = any(re.search(r"\d\s*(?:к?вт|k?w|а\s*[·*]?\s*год|ah)\b|\b(?:SUN|SE|BOS)-", str(n), re.I) for n, _ in t.get("_positions") or [])
        known = v["kw"] or v["kwh"] or v["pan_kw"] or (v["pan_n"] or 0) >= 5
        rec["vol"] = ", ".join(x for x in (f"{v['kw']:g} кВт" if v["kw"] else "", f"АКБ {v['kwh']:g} кВт·ч" if v["kwh"] else "",
                                           f"панели {v['pan_n']} шт" if (v["pan_n"] or 0) >= 5 and not v["pan_est"] else "") if x) or None
        if rec["kind"] == "supply":
            c = supply_calc(t, cfg)
            if c and c.get("min_sell") and (known or exact):
                total = c["min_sell"]
        if not total:
            e = estimate(t, cfg)
            if e and (known or exact):  # поставка без монтажа: оборудование + доставка и маржа
                total = e["eq"] * 1.12 if rec["kind"] == "supply" else e["total"]
    except Exception:
        log("CRM, оценка:", traceback.format_exc()[-400:])
    if total:
        rec["est"], rec["est_by"] = round_uah(total * usd), "part" if MULTI.search(t.get("title") or "") else "calc"
    elif not uah:
        sim = similar_uah(st, rec.get("cat"))
        if sim:
            rec["est_lo"], rec["est"], rec["est_hi"], rec["est_by"] = *map(round_uah, sim), "similar"
    rec["info"] = INFO_V


def crm_refetch(key, rec):
    """Заново открывает тендер на площадке, чтобы собрать поля для CRM. Где нельзя — считаем по названию."""
    if key.startswith("zk"):
        d = zakupivli_parse_detail(http(rec["url"], headers={"Accept": "text/html"}, timeout=40).decode("utf-8", "replace"))
        m = re.search(r"Очікувана вартість:?\s*([\d\s\xa0]+(?:[.,]\d+)?)\s*(?:грн|₴|UAH)", d.get("text") or "")
        return zk_tender({"title": rec.get("title") or "", "company": rec.get("company") or "", "amount": _num(m.group(1)) if m else None}, d, None)
    if key.startswith("et"):
        d = etender_get(key[2:])
        return et_tender({"title": d.get("title") or rec.get("title"), "organizationFullName": d.get("bidOrganizerTitle"),
                          "publicBudget": d.get("lotBudget") or None, "publicBudgetCurrencyCode": d.get("lotBudgetCurrencyCode")}, d)
    desc = ""
    if key.startswith("un") and rec.get("url"):
        page = http(rec["url"], headers={"Accept": "text/html"}, timeout=60).decode("utf-8", "replace")
        i = page.find("Introduction")
        desc = re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", page[i:i + 40000]))).strip() if i >= 0 else ""
    return {"title": rec.get("title") or "", "description": desc, "items": [], "procuringEntity": {}}


def crm_gov_places(st, cfg, limit=6):
    """Открытые тендеры Prozorro, что уже есть в CRM: место поставки или работ из карточки и документов."""
    if not os.environ.get("CRM_SYNC_KEY", "").strip():
        return 0
    now, done = datetime.now(timezone.utc), 0
    todo = [(k, r) for k, r in st.get("sent", {}).items() if isinstance(r, dict) and r.get("title") and r.get("info") != INFO_V
            and (parse_dt(r.get("end")) or now) > now and r.get("info_try", 0) < 3]
    for k, r in sorted(todo, key=lambda x: -(x[1].get("at") or 0))[:limit]:
        if out_of_time():
            break
        try:
            gov_place(r, fetch_tender(k), cfg)
        except Exception as e:
            r["info_try"] = r.get("info_try", 0) + 1
            log("CRM, место Prozorro:", r.get("tid"), type(e).__name__)
            continue
        log("CRM:", r.get("tid"), "|", r.get("place") or "адреса нет")
        done += 1
    return done


def gov_place(r, t, cfg):
    docs = [d for d in t.get("documents") or [] if d.get("url") and not str(d.get("title") or "").endswith(".p7s")]
    t["_docs"] = [d["url"] for d in sorted(docs, key=lambda d: doc_rank(d.get("title")))]
    got = []
    for i in t.get("items") or []:
        x = i.get("deliveryAddress") or {}
        p = short_address(", ".join(str(x[f]) for f in ("region", "locality", "streetAddress") if x.get(f)))
        if p and p not in got:
            got.append(p)
    best = max(got, key=place_score, default="")
    if place_score(best) < 3:
        p, src, _ = locate_object(t, cfg)
        if place_score(p) > place_score(best) and same_region(best, p):
            best = p
    for f in ("place", "place_kind", "places"):
        r.pop(f, None)
    if best:
        r["place"], r["place_kind"] = short(clean_place(best), 200), "object"
    many = got if len(got) > 1 else t.get("_places") or []
    if many:
        r["places"] = many[:40]
    r["kind"] = crm_kind(t, cfg)
    r["info"] = INFO_V


def crm_enrich(st, cfg, limit=12):
    """Открытые коммерческие тендеры без полей для CRM: по несколько за запуск, свежие первыми."""
    if not os.environ.get("CRM_SYNC_KEY", "").strip():
        return 0
    now, todo = datetime.now(timezone.utc), []
    for k, r in st.get("comm_sent", {}).items():
        if not isinstance(r, dict) or not r.get("title") or r.get("award") or r.get("info") == INFO_V:
            continue
        end = parse_dt(r["end"]) if r.get("end") else None
        if (end and end > now) or (not end and now_ts() - (r.get("at") or 0) < 45 * 86400):
            todo.append((k, r))
    todo.sort(key=lambda x: -(x[1].get("at") or 0))
    done = 0
    for k, r in todo[:limit]:
        if out_of_time():
            break
        try:
            t = crm_refetch(k, r)
        except Exception as e:
            r["info_try"] = r.get("info_try", 0) + 1
            log("CRM, данные тендера:", r.get("tid"), type(e).__name__, "попытка", r["info_try"])
            if r["info_try"] < 3:
                continue
            t = {"title": r.get("title") or "", "items": [], "procuringEntity": {}}
        r.pop("info_try", None)
        crm_info(st, cfg, r, t)
        log("CRM:", r.get("tid"), r["kind"], "|", r.get("place") or "адреса нет", "|", r.get("uah") or r.get("est") or "суммы нет", r.get("est_by") or "")
        done += 1
        checkpoint(st)
    return done


# ---------------------------------------------------------------- Prozorro

def feed_scan(st, cfg, deadline):
    """Читает ленту изменений Prozorro и складывает интересные id в очередь."""
    pz = st.setdefault("prozorro", {})
    queue = st.setdefault("queue", {})
    checked = st.setdefault("checked", {})
    sent = st.setdefault("sent", {})
    if not pz.get("offset"):
        pz["offset"] = str(int(now_ts() - cfg["backfill_days"] * 86400))
        pz["backfill"] = True
        log("Первый запуск: читаю ленту за", cfg["backfill_days"], "дней")
    skip = set(cfg["skip_method_types"])
    pages = added = 0
    while now_ts() < deadline:
        q = urllib.parse.urlencode({"offset": pz["offset"], "limit": 1000,
                                    "opt_fields": "status,procurementMethodType,procuringEntity"})
        data = http_json(f"{API}/tenders?{q}", timeout=60)
        items = data.get("data") or []
        pages += 1
        for it in items:
            tid = it["id"]
            if tid in sent:
                queue[tid] = {"k": "upd", "dm": it.get("dateModified")}
                continue
            reg = (((it.get("procuringEntity") or {}).get("address") or {}).get("region") or "").lower()
            home = any(w in reg for w in cfg["home_region_words"])
            late = cfg.get("_silent") and home and it.get("status") in AWARD_STATUSES
            if (it.get("status") not in ACTIVE_STATUSES and not late) or it.get("procurementMethodType") in skip:
                continue
            if tid[:16] in checked:
                continue
            if tid not in queue:
                added += 1
            queue[tid] = {"k": "new", "h": 1 if home else 0}
        nxt = (data.get("next_page") or {}).get("offset")
        if nxt:
            pz["offset"] = str(nxt)
        if len(items) < 1000:
            pz["backfill"] = False
            pz["caught_up_at"] = now_ts()
            break
    pz["last_feed_ok"] = now_ts()
    log(f"Лента: страниц {pages}, в очередь добавлено {added}, в очереди {len(queue)}")


def fetch_tender(tid):
    return http_json(f"{API}/tenders/{tid}", timeout=40)["data"]


def process_queue(st, cfg, tg, deadline):
    queue = st.setdefault("queue", {})
    checked = st.setdefault("checked", {})
    sent = st.setdefault("sent", {})
    stats = st.setdefault("stats", {})
    today = int(now_ts() // 86400)
    # сначала обновления по отправленным, потом Одесса, потом остальное
    order = sorted(queue.items(), key=lambda kv: (0 if kv[1]["k"] == "upd" else 1, -kv[1].get("h", 0)))
    ids = [k for k, _ in order]
    done = matched = errors = 0
    batch = 64
    with ThreadPoolExecutor(max_workers=12) as ex:
        for i in range(0, len(ids), batch):
            if now_ts() > deadline:
                break
            chunk = ids[i:i + batch]
            futs = {ex.submit(fetch_tender, tid): tid for tid in chunk}
            for f in as_completed(futs):
                tid = futs[f]
                kind = queue.get(tid, {}).get("k")
                try:
                    t = f.result()
                except urllib.error.HTTPError as e:
                    if e.code in (404, 410):
                        queue.pop(tid, None)
                        checked[tid[:16]] = today
                    else:
                        errors += 1
                    continue
                except Exception:
                    errors += 1
                    continue
                try:
                    if kind == "upd":
                        handle_update(st, cfg, tg, t)
                    else:
                        ok, reasons, home, uah, why = match_tender(t, cfg)
                        checked[tid[:16]] = today
                        if ok and tid not in sent and cfg.get("_silent"):
                            if home:
                                sent[tid] = {"tid": t.get("tenderID"), "title": short(t.get("title"), 120),
                                             "cat": tender_category(t, cfg)[0], "exp": uah,
                                             "end": (t.get("tenderPeriod") or {}).get("endDate"),
                                             "st": t.get("status"), "at": now_ts(), "mid": None, "home": home,
                                             "uah": uah, "src": "prozorro", "silent": True}
                                handle_update(st, cfg, tg, t)
                                matched += 1
                        elif ok and tid not in sent:
                            end = parse_dt((t.get("tenderPeriod") or {}).get("endDate"))
                            if end and end < datetime.now(timezone.utc):
                                pass  # срок уже прошёл (бывает при первом запуске)
                            else:
                                text, btn = tender_message(t, reasons, home, uah, cfg)
                                mid = tg.send(text, btn)
                                if mid is None and not tg.dry:
                                    # Telegram не принял сообщение даже после повторов — пробуем в следующий запуск
                                    checked.pop(tid[:16], None)
                                    errors += 1
                                    continue
                                sent[tid] = {"tid": t.get("tenderID"), "title": short(t.get("title"), 120),
                                             "cat": tender_category(t, cfg)[0], "exp": uah,
                                             "end": (t.get("tenderPeriod") or {}).get("endDate"),
                                             "st": t.get("status"), "at": now_ts(), "mid": mid, "home": home,
                                             "uah": uah, "src": "prozorro"}
                                matched += 1
                                stats[str(today)] = stats.get(str(today), 0) + 1
                except Exception:
                    log("Ошибка разбора", tid, traceback.format_exc())
                    alert_once(st, tg, "parse:" + tid[:8], f"🐞 Ошибка при разборе тендера {esc(tid)}:\n<code>{esc(traceback.format_exc()[-800:])}</code>", 24)
                queue.pop(tid, None)
                done += 1
    log(f"Очередь: обработано {done}, найдено {matched}, ошибок {errors}, осталось {len(queue)}")
    if errors > 50:
        alert_once(st, tg, "fetch-errors", f"⚠️ Prozorro: {errors} тендеров не загрузились за запуск. Повторю в следующий раз.", 6)
    return matched


def handle_update(st, cfg, tg, t):
    """Изменения по тендеру, который уже присылали: отмена, перенос срока, итоги."""
    tid = t["id"]
    s = st["sent"].get(tid)
    if not s:
        return
    if cfg.get("only_home") and not s.get("home"):
        return
    status = t.get("status")
    mid = s.get("mid")
    title = esc(s.get("title"))
    btn = [[{"text": "Открыть в Prozorro", "url": TENDER_URL.format(t.get("tenderID"))}]]
    if cfg.get("_silent"):
        class _Mute:
            dry = True
            def send(self, *a, **k):
                return None
        tg = _Mute()
    new_end = (t.get("tenderPeriod") or {}).get("endDate")
    if new_end and s.get("end") and new_end != s["end"] and status in ACTIVE_STATUSES:
        a, b = parse_dt(s["end"]), parse_dt(new_end)
        if a and b and abs((b - a).total_seconds()) > 600:
            tg.send(f"🗓 <b>Срок изменён</b>: {title}\nБыло до {fmt_dt(a)}, теперь до <b>{fmt_dt(b)}</b>{days_left(b)}", btn, reply_to=mid)
            s["reminded"] = False
    s["end"] = new_end or s.get("end")
    if status != s.get("st"):
        if status in ("cancelled", "unsuccessful"):
            s["closed_at"] = now_ts()
        if status == "cancelled":
            tg.send(f"❌ <b>Тендер отменён</b>: {title}", btn, reply_to=mid)
        elif status == "unsuccessful":
            tg.send(f"⚪ <b>Тендер не состоялся</b>: {title}", btn, reply_to=mid)
        s["st"] = status
    if not s.get("award_sent"):
        res = award_summary(t)
        if res:
            parts, nbids = res
            lines = [f"🏆 <b>Итоги</b>: {title}"]
            lines += [f"Победитель: {p}" for p in parts]
            if nbids:
                lines.append(f"Участников: {nbids}")
            amount, cur, _ = tender_value(t)
            if amount:
                lines.append(f"Ожидаемая стоимость была: {fmt_money(amount, cur)}")
            tg.send("\n".join(lines), btn, reply_to=mid)
            s["award_sent"] = True
            aw = [a for a in t.get("awards") or [] if a.get("status") == "active"][0]
            sup = (aw.get("suppliers") or [{}])[0]
            s["award"] = {"name": short(sup.get("name") or (sup.get("identifier") or {}).get("legalName"), 80),
                          "amount": to_uah((aw.get("value") or {}).get("amount"), (aw.get("value") or {}).get("currency")),
                          "exp": to_uah(amount, cur), "bids": nbids, "at": now_ts()}
    if status in FINAL_STATUSES:
        s["final"] = True


def reminders(st, cfg, tg):
    days = cfg.get("reminder_days_before") or 0
    if not days:
        return
    now = datetime.now(timezone.utc)
    hour = datetime.now(KYIV).hour
    if not (8 <= hour < 21):
        return
    for tid, s in st.get("sent", {}).items():
        if cfg.get("only_home") and not s.get("home"):
            continue
        if s.get("silent") or not s.get("mid"):
            continue  # в группу не присылался — и напоминать не о чем
        if s.get("reminded") or s.get("final") or s.get("st") not in ACTIVE_STATUSES:
            continue
        end = parse_dt(s.get("end"))
        if not end:
            continue
        left = (end - now).total_seconds()
        if 0 < left <= days * 86400:
            url = TENDER_URL.format(s.get("tid")) if s.get("src") == "prozorro" else s.get("url")
            btn = [[{"text": "Открыть", "url": url}]] if url else None
            tg.send(f"⏰ <b>Скоро конец приёма</b>: {esc(s.get('title'))}\nПредложения до <b>{fmt_dt(end)}</b>{days_left(end)}", btn, reply_to=s.get("mid"))
            s["reminded"] = True


def prune(st):
    today = int(now_ts() // 86400)
    st["checked"] = {k: d for k, d in st.get("checked", {}).items() if today - d <= CHECKED_KEEP_DAYS}
    cut = now_ts() - SENT_KEEP_DAYS * 86400
    st["sent"] = {k: v for k, v in st.get("sent", {}).items() if v.get("at", 0) > cut}
    st["stats"] = {k: v for k, v in st.get("stats", {}).items() if today - int(k) <= 60}
    st["comm_sent"] = {k: v for k, v in st.get("comm_sent", {}).items() if v.get("at", 0) > now_ts() - 120 * 86400}
    st["pchecked"] = {k: d for k, d in st.get("pchecked", {}).items() if today - d <= 120}
    st["plans_sent"] = {k: v for k, v in st.get("plans_sent", {}).items() if v.get("at", 0) > now_ts() - 365 * 86400}
    if len(st.get("pqueue", {})) > 60000:
        st["pqueue"] = dict(list(st["pqueue"].items())[-60000:])
    # обновления по старым отправленным, если очередь раздулась
    q = st.get("queue", {})
    if len(q) > 60000:
        log("Очередь слишком большая, обрезаю старое")
        st["queue"] = dict(list(q.items())[-60000:])


# ---------------------------------------------------------------- планы закупок

def plans_feed_scan(st, cfg, deadline):
    """Лента изменений планов: в очередь — запланированные (scheduled) планы заказчиков Одесской области."""
    pc = cfg.get("plans") or {}
    pl = st.setdefault("plans", {})
    q = st.setdefault("pqueue", {})
    checked = st.setdefault("pchecked", {})
    if not pl.get("offset"):
        pl["offset"] = str(int(now_ts() - pc.get("backfill_days", 14) * 86400))
        log("Планы: первый запуск, читаю ленту за", pc.get("backfill_days", 14), "дней")
    pages = added = 0
    while now_ts() < deadline:
        qs = urllib.parse.urlencode({"offset": pl["offset"], "limit": 1000, "opt_fields": "status,procuringEntity"})
        data = http_json(f"{API}/plans?{qs}", timeout=60)
        items = data.get("data") or []
        pages += 1
        for it in items:
            if it.get("status") != "scheduled" or it["id"][:16] in checked:
                continue
            reg = (((it.get("procuringEntity") or {}).get("address") or {}).get("region") or "").lower()
            if reg and not any(w in reg for w in cfg["home_region_words"]):
                continue  # без региона у заказчика — проверим по покупателю (buyers) после загрузки
            if it["id"] not in q:
                added += 1
            q[it["id"]] = 1
        nxt = (data.get("next_page") or {}).get("offset")
        if nxt:
            pl["offset"] = str(nxt)
        if len(items) < 1000:
            pl["caught_up_at"] = now_ts()
            break
    log(f"Планы: страниц {pages}, в очередь {added}, в очереди {len(q)}")


def plan_as_tender(p):
    pe = p.get("procuringEntity") or ((p.get("buyers") or [{}])[0])
    if not (pe.get("address") or {}).get("region") and p.get("buyers"):
        pe = dict(pe, address=(p["buyers"][0].get("address") or {}))
    b = p.get("budget") or {}
    items = p.get("items") or []
    if not items and p.get("classification"):
        items = [{"description": b.get("description"), "classification": p["classification"]}]
    return {"id": p.get("id"), "title": b.get("description") or (p.get("classification") or {}).get("description"),
            "procurementMethodType": (p.get("tender") or {}).get("procurementMethodType"),
            "value": {"amount": b.get("amount"), "currency": b.get("currency") or "UAH"},
            "procuringEntity": pe, "items": items}


def plan_lead_ok(p, cfg):
    """Есть ли время до объявления тендера: плановый старт в следующем месяце и позже или через N дней."""
    start = parse_dt(((p.get("tender") or {}).get("tenderPeriod") or {}).get("startDate"))
    if not start:
        return True, None
    now = datetime.now(KYIV)
    st_k = start.astimezone(KYIV)
    later_month = (st_k.year, st_k.month) > (now.year, now.month)
    far = (start - datetime.now(timezone.utc)).total_seconds() >= (cfg.get("plans") or {}).get("min_lead_days", 10) * 86400
    return (later_month or far), st_k


def plan_message(p, t, reasons, start, cfg):
    cat, main = tender_category(t, cfg)
    pe = t.get("procuringEntity") or {}
    b = p.get("budget") or {}
    when = f"{MONTHS[start.month - 1]} {start.year}" if start else "не указано"
    lines = [f"📅 <b>План закупки</b> · {esc(cat)} · Одесская область"]
    if is_deye(t, cfg):
        lines.append("🟢 Deye — наше оборудование")
    lines += ["", f"<b>{esc(short(t.get('title'), 300))}</b>", "",
              f"🏛 Заказчик: {esc(short(pe.get('name'), 150))}"]
    reg = region_label(t)
    if reg:
        lines.append(f"📍 {esc(reg)}")
    lines.append(f"💰 Плановая сумма: {fmt_money(b.get('amount'), b.get('currency') or 'UAH')}")
    lines.append(f"🗓 Планируют объявить тендер: <b>{when}</b>")
    if PROC_CATEGORY.get(proc_category(t)):
        lines.append(PROC_CATEGORY[proc_category(t)])
    m = (p.get("tender") or {}).get("procurementMethodType")
    if m:
        lines.append(f"📋 {METHOD_NAMES.get(m, m)}")
    lines += ["", "💡 Тендера ещё нет: есть время прийти к заказчику, сделать расчёт и предложить решение.",
              "", "🔎 Почему попал: " + esc("; ".join(reasons[:4])), f"🆔 {esc(p.get('planID'))}"]
    return "\n".join(lines), vote_keyboard({}, PLAN_URL.format(p.get("planID")), "p" + p["id"][:16])


def process_plans(st, cfg, tg, deadline):
    q = st.setdefault("pqueue", {})
    checked = st.setdefault("pchecked", {})
    psent = st.setdefault("plans_sent", {})
    today = int(now_ts() // 86400)
    ids = list(q)
    done = found = 0
    with ThreadPoolExecutor(max_workers=12) as ex:
        for i in range(0, len(ids), 48):
            if now_ts() > deadline:
                break
            chunk = ids[i:i + 48]
            futs = {ex.submit(http_json, f"{API}/plans/{pid}", timeout=40): pid for pid in chunk}
            for f in as_completed(futs):
                pid = futs[f]
                try:
                    p = f.result()["data"]
                except urllib.error.HTTPError as e:
                    if e.code in (404, 410):
                        q.pop(pid, None)
                    continue
                except Exception:
                    continue
                q.pop(pid, None)
                done += 1
                checked[pid[:16]] = today
                if p.get("status") != "scheduled" or p.get("tender_id") or pid in psent:
                    continue
                t = plan_as_tender(p)
                ok, reasons, home, uah, why = match_tender(t, cfg)
                if not ok or not home:
                    continue
                lead, start = plan_lead_ok(p, cfg)
                if not lead:
                    continue
                text, btn = plan_message(p, t, reasons, start, cfg)
                mid = tg.send(text, btn)
                if mid is None and not tg.dry:
                    checked.pop(pid[:16], None)
                    q[pid] = 1
                    continue
                psent[pid] = {"tid": p.get("planID"), "title": short(t.get("title"), 120), "at": now_ts(),
                              "mid": mid, "cat": tender_category(t, cfg)[0], "uah": uah,
                              "start": start.isoformat() if start else None}
                found += 1
    log(f"Планы: обработано {done}, найдено {found}, осталось {len(q)}")


# ---------------------------------------------------------------- коммерческие тендеры (SmartTender, Zakupivli.Pro)

UA_MONTHS = {"січ": 1, "лют": 2, "бер": 3, "квіт": 4, "трав": 5, "черв": 6, "лип": 7, "серп": 8,
             "вер": 9, "жовт": 10, "лист": 11, "груд": 12}


def parse_ua_date(s):
    """«8 груд. 11:00» → datetime (Киев). Год — ближайший, чтобы дата не была в далёком прошлом."""
    m = re.search(r"(\d{1,2})\s+([а-яіїє]+)\.?\s+(\d{1,2}):(\d{2})", s or "", re.I)
    if not m:
        return None
    mon = next((v for k, v in UA_MONTHS.items() if m.group(2).lower().startswith(k)), None)
    if not mon:
        return None
    now = datetime.now(KYIV)
    best = None
    for year in (now.year - 1, now.year, now.year + 1):  # год, при котором дата ближе всего к сегодня
        try:
            dt = datetime(year, mon, int(m.group(1)), int(m.group(3)), int(m.group(4)), tzinfo=KYIV)
        except ValueError:
            continue
        if best is None or abs(dt - now) < abs(best - now):
            best = dt
    return best


def match_commercial(t, cfg):
    """Как match_tender, но правило по региону своё: Одесская область — всё подходящее,
    другие области — только главные категории (СЭС, гибридные станции, АКБ)."""
    supply_ok = (cfg.get("commercial") or {}).get("supply", True)
    c2 = dict(cfg, only_home=False, outside_min_uah=0, skip_method_types=[],
              skip_goods=False if supply_ok else cfg.get("skip_goods"))
    ok, reasons, home, uah, why = match_tender(t, c2)
    if not ok and why == "чистая поставка товара без монтажа" and (cfg.get("commercial") or {}).get("check_unclear", True):
        # «Б»: станция/комплект СЭС в Одесской области, монтаж не упомянут — присылаем с пометкой «проверить»
        home = is_home(t, cfg)
        cat, main = tender_category(t, cfg)
        title = t.get("title") or ""
        system = re.search(r"станці|\bсес\b|сонячн\w*\s+систем|комплект|систем\w*\s+(резервн|автономн|накопич|безперебійн)", title, re.I)
        supply = re.match(r"\s*(поставка|постачання)\b", title, re.I)
        if home and main and system and not supply and not t.get("_pieces"):
            t["_unclear"] = True
            return True, reasons, home, uah, ""
    if not ok:
        return False, reasons, home, uah, why
    if home:
        return True, reasons, home, uah, ""
    cat, main = tender_category(t, cfg)
    cc = cfg.get("commercial") or {}
    if cc.get("main_anywhere") and main:
        return True, reasons, home, uah, ""
    # портативные/резервные зарядные станции — из любой области (кроме зарядок для электромобилей)
    title = t.get("title") or ""
    if cc.get("anywhere_rx") and re.search(cc["anywhere_rx"], title, re.I) and \
            not (cc.get("anywhere_not_rx") and re.search(cc["anywhere_not_rx"], title, re.I)):
        return True, reasons, home, uah, ""
    return False, reasons, home, uah, "коммерческий, не Одесская область и не главная категория"


# ---------------------------------------------------------------- расчёт прибыли по прайсу Viber (поставка)

PRICES = {"rows": None, "date": "", "err": ""}


def _num(s):
    s = re.sub(r"[^\d.,]", "", str(s or "")).replace(",", ".")
    try:
        return float(s) if s else None
    except ValueError:
        return None


def load_prices(cfg):
    """Лист «Цены Вайбера» из Google-таблицы (CSV по ссылке из секрета PRICE_SHEET_URL).
    Строки: товар, характеристики, группа, последняя цена $, наличие."""
    if PRICES["rows"] is not None or PRICES["err"]:
        return PRICES["rows"]
    url = os.environ.get("PRICE_SHEET_URL", "").strip()
    if not url:
        PRICES["err"] = "нет PRICE_SHEET_URL"
        return None
    m = re.search(r"/d/([\w-]+)", url)
    gid = (re.search(r"gid=(\d+)", url) or [None, (cfg.get("pricing") or {}).get("sheet_gid", "0")])[1]
    if m and "export" not in url:
        url = f"https://docs.google.com/spreadsheets/d/{m.group(1)}/export?format=csv&gid={gid}"
    try:
        import csv, io
        text = http(url, headers={"Accept": "text/csv"}, timeout=40).decode("utf-8", "replace")
        rows = list(csv.reader(io.StringIO(text)))
    except Exception as e:
        PRICES["err"] = f"таблица цен не загрузилась: {e}"
        log(PRICES["err"])
        return None
    head = next((i for i, r in enumerate(rows) if r and r[0].strip() == "Товар"), None)
    if head is None:
        PRICES["err"] = "в таблице цен нет строки «Товар»"
        return None
    h = [c.strip() for c in rows[head]]
    ip = next((i for i, c in enumerate(h) if c.startswith("Последняя цена")), None)
    ist = next((i for i, c in enumerate(h) if c.startswith("Наличие")), None)
    dates = [c for c in h[2:ip or len(h)] if re.match(r"\d{2}\.\d{2}", c)]
    PRICES["date"] = dates[-1] if dates else ""
    out, group = [], ""
    for r in rows[head + 1:]:
        r = r + [""] * (len(h) - len(r))
        name = r[0].strip()
        if not name:
            continue
        price = _num(r[ip]) if ip is not None else None
        if not price and not any(x.strip() for x in r[1:]):
            group = name
            continue
        if not price:
            continue
        out.append({"name": name, "spec": r[1].strip(), "group": group, "price": price,
                    "stock": (r[ist].strip() if ist is not None else "")})
    PRICES["rows"] = out
    log(f"Прайс Viber: {len(out)} позиций, цены на {PRICES['date']}")
    return out


def _flat(s):
    return re.sub(r"[^A-Z0-9]", "", (s or "").upper().replace("К", "K").replace("С", "C").replace("Е", "E").replace("Р", "P"))


def _kw(text):
    m = re.search(r"(\d+(?:[.,]\d+)?)\s*(?:кВт|kw|квт)(?!\s*[·*.]?\s*(?:ч|год|h))", text, re.I)
    if m:
        return float(m.group(1).replace(",", "."))
    m = re.search(r"\bSUN-?(\d+(?:\.\d+)?)K", text, re.I)
    return float(m.group(1)) if m else None


_KWH = r"(\d+(?:[.,]\d+)?)\s*(?:кВт\s*[·*.]?\s*(?:год|ч)|kwh|квтч|квт\*?год)"


def _kwh(text):
    """Ёмкость АКБ: «загальна ємність 15,36 кВт·год», «3 модулі по 5,12 кВт·год», иначе наибольшее значение
    (выработка «за рік / на добу» не считается)."""
    text = text or ""
    num = lambda x: float(x.replace(",", "."))
    m = re.search(r"(?i)(?:загальн\w*|сумарн\w*|повн\w*)\s+(?:номінальн\w*\s+|корисн\w*\s+)?(?:ємн\w*|ёмк\w*)[^.\n|]{0,40}?" + _KWH, text)
    if m:
        return num(m.group(1))
    m = re.search(r"(?i)\b(\d{1,3})\s*(?:шт\.?\s*)?(?:модул\w*|батаре\w*|акумулятор\w*|АКБ)[^.\n|;]{0,60}?\bпо\s+" + _KWH, text)
    if m:
        return round(int(m.group(1)) * num(m.group(2)), 2)
    vals = [num(x.group(1)) for x in re.finditer(_KWH, text, re.I)
            if not re.match(r"(?i)\s*(?:/|на|за|в)\s*(?:рік|год\b|добу|міс|день|year|day)", text[x.end():x.end() + 12])]
    if vals:
        return max(vals)
    v = re.search(r"(\d+(?:[.,]\d+)?)\s*[VВ]\b", text)
    a = re.search(r"(\d+)\s*(?:Ah|А\s*·?\s*г|Ач|А·ч|AH)", text, re.I)
    if v and a:
        return round(float(v.group(1).replace(",", ".")) * float(a.group(1)) / 1000, 2)
    return None


def price_match(name, rows):
    """Строка прайса для позиции тендера: сначала точная модель, потом подбор по мощности/ёмкости."""
    fl = _flat(name)
    best = None
    for r in rows:
        for tok in re.findall(r"[A-Za-z][\w.]*-[\w.\-/]+|[A-Z]{2,}\d{3,}[\w-]*", r["name"]):
            core = _flat("-".join(tok.split("/")[0].split("-")[:3]))
            if len(core) >= 6 and core in fl and (best is None or len(core) > best[0]):
                best = (len(core), r)
    if best:
        return best[1], "модель"
    low = no_gen_inverter(name.lower())
    cands = []
    if re.search(r"інвертор|инвертор|inverter", low):
        kw = _kw(name)
        three = bool(re.search(r"3\s*-?\s*ф|трифаз|трёхфаз|three", low))
        off = bool(re.search(r"автоном|off-?grid", low))
        for r in rows:
            g = r["group"].lower()
            if "инвертор" not in g or (off != ("off-grid" in g or "автоном" in g)):
                continue
            if not off and three != ("3 фаз" in g):
                continue
            if kw and _kw(r["spec"] + " " + r["name"]) == kw:
                if "deye" in low and "deye" not in (g + r["name"].lower()) and not r["name"].startswith("SUN"):
                    continue
                cands.append(r)
    elif re.search(r"акумулятор|аккумулятор|батаре|акб|battery|lifepo", low):
        need = _kwh(name)
        for r in rows:
            if "аккумулятор" not in r["group"].lower():
                continue
            have = _kwh(r["spec"])
            if need and have and abs(have - need) / need <= 0.1:
                cands.append(r)
    elif re.search(r"панел|модул|panel|module", low):
        w = re.search(r"(\d{3})\s*(?:Вт|W)\b", name)
        for r in rows:
            if "панел" not in r["group"].lower():
                continue
            rw = re.search(r"(\d{3})\s*Вт", r["spec"])
            if w and rw and int(rw.group(1)) >= int(w.group(1)):
                cands.append(r)
    if cands:
        return min(cands, key=lambda r: r["price"]), "аналог"
    return None, ""


def _positions(t):
    pos = t.get("_positions")
    if pos:
        return pos
    title = t.get("title") or ""
    m = re.search(r"(\d+)\s*(?:шт|штук|од\.)", title)
    return [(title, int(m.group(1)) if m else 1)]


def _inv_kw(text):
    """Мощность инвертора/станции: «10 кВт», «SUN-10K», «6000 Вт» рядом со словом инвертор."""
    text = text or ""
    # сначала мощность рядом со словом «інвертор» или модель SUN-8K: в ТЗ первым часто стоит кВт панелей
    m = re.search(r"(?i)(?:інвертор|инвертор|inverter)[^.\n|]{0,150}?(\d+(?:[.,]\d+)?)\s*(?:кВт|kw|квт)(?!\s*[·*.]?\s*(?:ч|год|h))", text)
    if m:
        return float(m.group(1).replace(",", "."))
    m = re.search(r"\bSUN-?(\d+(?:\.\d+)?)K", text, re.I)
    if m:
        return float(m.group(1))
    k = _kw(text)
    if k:
        return k
    m = re.search(r"(?i)(?:інвертор|инвертор|потужн)[^.\n]{0,80}?\b(\d{4,5})\s*(?:Вт|W)\b", text)
    return int(m.group(1)) / 1000 if m else None


def _cheapest_combo(rows, need, size_of, max_n=20):
    """Самый дешёвый набор одинаковых позиций, покрывающий need (кВт или кВт·ч)."""
    best = None
    for r in rows:
        sz = size_of(r)
        if not sz:
            continue
        n = max(1, -(-need // sz))
        if n > max_n:
            continue
        cost = n * r["price"]
        if best is None or cost < best[0]:
            best = (cost, int(n), r)
    return best


def _panels(text):
    """Панели из текста: (кол-во шт, мощность одной Вт, всего кВт) — что найдётся."""
    low = text or ""
    n = None
    battery = re.compile(r"(?i)кВт\s*[·*.]?\s*год|kwh|LiFePO|акумулят|батаре|АКБ|SE-G|BMS")
    # число — количество, только если за ним не единица измерения («650 Вт Сонячна панель» — это мощность, не 650 штук)
    for m in re.finditer(r"(?i)(?<![\w.,-])(\d{1,4})(?!\s*(?:к?Вт|kWp?|Wp?|В|V|А|A|Ah|А·?год|Аг|мм|см|кг|%)(?![а-яіїєґa-z]))\s*(?:шт\.?|штук|од\.)?\s*(?:[а-яіїєґ'’ʼ-]+\s+){0,3}?(?:фото)?(?:панел|модул)\w*", low):
        tail = re.split(r"[,;|\n]|\s\d+[.,]?\d*\s*(?:Вт|W)\b", low[m.end():m.end() + 40])[0]
        if not battery.search(m.group(0) + tail):
            n = int(m.group(1))
            break
    if n is None:
        m = re.search(r"(?i)(?:панел|фотомодул)\w*[^.\n]{0,80}?(\d{1,4})\s*(?:шт|штук|од\.)", low)
        n = int(m.group(1)) if m else None
    w = re.search(r"(?i)(?:панел|модул)\w*[^.\n]{0,80}?(\d{3})\s*(?:Вт|W|Wp)\b", low) or \
        re.search(r"(?i)(\d{3})\s*(?:Вт|W|Wp)\b[^.\n]{0,40}?(?:панел|модул)", low)
    w = int(w.group(1)) if w else None
    tot = re.search(r"(?i)(\d+(?:[.,]\d+)?)\s*(?:кВт|kWp|кВтп)\s*(?:сонячн\w+\s+|фотоелектричн\w+\s+)?(?:панел|модул|генерац)", low)
    tot = float(tot.group(1).replace(",", ".")) if tot else (round(n * w / 1000, 1) if n and w else None)
    return n, w, tot


def work_volume(t, cfg, text=None):
    """Объём работ: инвертор кВт, панели, АКБ кВт·ч — из названия, описания, позиций и файлов. Значения «≈» — расчётные."""
    txt = text if text is not None else " \n".join(
        [t.get("title") or "", re.sub(r"<[^>]+>", " ", str(t.get("description") or ""))]
        + [f"{n} {q} шт" for n, q in (t.get("_positions") or [])] + [x[1] for x in (t.get("_texts") or [])])
    kw, kwh, pans = _inv_kw(t.get("title") or "") or _inv_kw(txt), _kwh(txt), _panels(txt)
    if text is None and not (kw or kwh or pans[0] or pans[2]) and t.get("_docs"):
        cache = t.setdefault("_doc_cache", {})
        for url in t["_docs"][:8]:
            if url not in cache:
                try:
                    data, name = fetch_doc(url)
                    cache[url] = doc_text(data, name)
                except Exception:
                    cache[url] = ""
            d = cache[url]
            kw, kwh, p2 = kw or _inv_kw(d), kwh or _kwh(d), _panels(d)
            pans = tuple(a or b for a, b in zip(pans, p2))
            if kw or kwh or pans[0] or pans[2]:
                break
    low = no_gen_inverter(txt.lower())
    solar = bool(re.search(r"сес\b|сэс|сонячн|солнечн|фотоелектр|панел|pv\b|solar", low))
    n, w, ptot = pans
    est = False
    if solar and not ptot and not n and kw:
        ptot, est = round(kw * (cfg.get("estimate") or {}).get("dc_ac_ratio", 1.1), 1), True
        w = w or 590
        n = int(-(-ptot * 1000 // w))
    return {"kw": kw, "kwh": kwh, "pan_n": n, "pan_w": w, "pan_kw": ptot, "pan_est": est, "solar": solar}


def volume_line(v):
    parts = []
    parts.append(f"инвертор {v['kw']:g} кВт" if v["kw"] else "инвертор —")
    if v["solar"] or v["pan_n"] or v["pan_kw"]:
        if v["pan_kw"] or v["pan_n"]:
            p = (f"{'≈' if v['pan_est'] else ''}{v['pan_kw']:g} кВт" if v["pan_kw"] else "")
            if v["pan_n"]:
                p += (" " if p else "") + f"({'~' if v['pan_est'] else ''}{v['pan_n']} шт" + (f" по {v['pan_w']} Вт" if v["pan_w"] else "") + ")"
            parts.append("панели " + p)
        else:
            parts.append("панели —")
    parts.append(f"АКБ {v['kwh']:g} кВт·ч" if v["kwh"] else "АКБ —")
    if not (v["kw"] or v["kwh"] or v["pan_n"] or v["pan_kw"]):
        return "🔧 Объём: <b>не указан</b> в открытых данных — ответьте на карточку файлом документации"
    return "🔧 Объём: <b>" + esc(" · ".join(parts)) + "</b>"


def estimate(t, cfg, text=None):
    """Примерная стоимость: оборудование по прайсу Viber (позиции или подбор по кВт/кВт·ч) + материалы % + монтаж.
    None — посчитать не из чего. Это оценка для решения «браться или нет», не смета."""
    ec = cfg.get("estimate") or {}
    if not ec.get("enabled", True):
        return None
    rows = load_prices(cfg) or []
    txt = text if text is not None else " \n".join(
        [t.get("title") or "", re.sub(r"<[^>]+>", " ", str(t.get("description") or ""))] + [n for n, _ in (t.get("_positions") or [])]
        + [x[1] for x in (t.get("_texts") or [])])
    low = no_gen_inverter(txt.lower())
    items, eq = [], 0.0
    have = {"inv": 0.0, "bat": 0.0, "pan": 0.0}
    if text is None:  # позиции тендера — по прайсу, как для поставки
        for name, qty in t.get("_positions") or []:
            r, how = price_match(name, rows)
            if r:
                qty = qty or 1
                eq += r["price"] * qty
                items.append(f"{qty:g}×{r['name']}")
                g = r["group"].lower()
                kind = "inv" if "инвертор" in g else "bat" if "аккумулятор" in g else "pan" if "панел" in g else ""
                if kind:
                    have[kind] += qty
    kw = _inv_kw(t.get("title") or "") or _inv_kw(txt)
    kwh = _kwh(txt)
    if text is None and not (kw or kwh or eq) and t.get("_docs"):
        # мощности нет в описании — ищем в файлах документации (те же, что для адреса объекта)
        cache = t.setdefault("_doc_cache", {})
        for url in t["_docs"][:8]:
            if url not in cache:
                try:
                    data, name = fetch_doc(url)
                    cache[url] = doc_text(data, name)
                except Exception:
                    cache[url] = ""
            d = cache[url]
            kw, kwh = kw or _inv_kw(d), kwh or _kwh(d)
            if kw or kwh:
                txt += "\n" + d
                low = no_gen_inverter(txt.lower())
                break
    solar = bool(re.search(r"сес\b|сэс|сонячн|солнечн|фотоелектр|фотоэлектр|панел|pv\b|solar", low))
    pan_n = pan_w = None
    only_panels = False
    if not kw and solar:
        pan_n, pan_w, kw = _panels(txt)  # мощность станции по панелям («8 модулів по 615 Вт» → 4,9 кВт)
        # закупают только панели штуками (нет инвертора, станции, монтажа) — считаем только сами панели
        only_panels = bool(kw and pan_n and not re.search(
            r"інвертор|инвертор|станці|станци|сес\b|сэс|монтаж|встановл|установк|акумулят|аккумулят|акб", low))
    rough = []  # что посчитано по средним ценам (нет прайса или позиции в нём)
    three = bool(kw and kw > 12) or bool(re.search(r"3\s*-?\s*ф|трифаз|трёхфаз|three.phase", low))
    if kw and not have["inv"] and not only_panels:
        inv = [r for r in rows if "инвертор" in r["group"].lower() and ("3 фаз" in r["group"].lower()) == three
               and "off-grid" not in r["group"].lower()]
        b = _cheapest_combo(inv, kw, lambda r: _kw(r["spec"] + " " + r["name"]))
        if b:
            eq += b[0]
            items.append(f"{b[1]}×{b[2]['name']}")
        else:
            eq += kw * ec.get("rough_inverter_usd_per_kw", 150)
            rough.append(f"инвертор {kw:g} кВт")
    if kwh and not have["bat"]:
        bat = [r for r in rows if "аккумулятор" in r["group"].lower()]
        b = _cheapest_combo(bat, kwh, lambda r: _kwh(r["spec"]))
        if b:
            eq += b[0]
            items.append(f"{b[1]}×{b[2]['name']}")
        else:
            eq += kwh * ec.get("rough_battery_usd_per_kwh", 250)
            rough.append(f"АКБ {kwh:g} кВт·ч")
    if solar and kw and not have["pan"]:
        pans = []
        for r in rows:
            w = re.search(r"(\d{3})\s*Вт", r["spec"])
            if "панел" in r["group"].lower() and w:
                pans.append((r["price"] / int(w.group(1)), int(w.group(1)), r))
        ratio = 1 if only_panels else ec.get("dc_ac_ratio", 1.1)
        if pans:
            per_w, w, r = min(pans, key=lambda x: x[0])
            if only_panels and pan_w:
                # заданы штуки и мощность — столько же панелей той же мощности по самой дешёвой цене за Вт
                n = int(pan_n)
                eq += n * pan_w * per_w
                items.append(f"{n}×панель {pan_w} Вт (по цене {r['name']})")
            else:
                n = int(-(-kw * 1000 * ratio // w))
                eq += n * r["price"]
                items.append(f"{n}×{r['name']}")
        else:
            eq += kw * ratio * ec.get("rough_panels_usd_per_kw", 140)
            rough.append(f"панели ≈{kw * ratio:.1f} кВт")
    if not eq:
        return None
    if only_panels:  # поставка панелей: без материалов и монтажа
        bos = install = 0
        return {"total": eq, "eq": eq, "bos": bos, "install": install, "items": items, "kw": kw, "kwh": kwh, "rough": rough}
    bos = eq * ec.get("bos_pct", 15) / 100
    work_kw = kw or 0
    install = max(ec.get("install_min_usd", 400), work_kw * ec.get("install_usd_per_kw", 100))
    total = eq + bos + install
    return {"total": total, "eq": eq, "bos": bos, "install": install, "items": items, "kw": kw, "kwh": kwh, "rough": rough}


def estimate_why(t):
    """Почему оценки нет — коротко, для карточки и сводки."""
    n = len(t.get("_doc_cache") or {})
    return "мощность и ёмкость не указаны в описании" + (f" и {n} док." if n else "") + " — смотрите ТЗ"


def estimate_lines(e, t=None, cfg=None):
    usd = RATES.get("USD") or 42
    line = f"💵 Оценка: <b>≈ {e['total']:,.0f} $</b> (≈ {e['total'] * usd:,.0f} грн)".replace(",", " ")
    src = ("по средним ценам (в прайсе Viber не нашлось)" if e.get("rough") and not e.get("items")
           else "по прайсу Viber и средним ценам" if e.get("rough") else "по прайсу Viber")
    sub = (f"<i>оборудование {e['eq']:,.0f} $ {src} + материалы {e['bos']:,.0f} $ + монтаж {e['install']:,.0f} $"
           if e["install"] or e["bos"] else f"<i>только панели {e['eq']:,.0f} $ {src}, без монтажа").replace(",", " ")
    parts = list(e.get("items") or [])[:4] + [x + " (средняя цена)" for x in e.get("rough") or []]
    if parts:
        sub += ": " + esc(", ".join(parts))
    sub += "</i>"
    out = [line, sub]
    if t is not None:
        net = budget_net_uah(t)
        if net:
            b = net / usd
            pct = b / e["total"] * 100 if e["total"] else 0
            out.append(f"{'✅' if pct >= 100 else '⚠️'} Бюджет без НДС ≈ {b:,.0f} $ — {pct:.0f}% от оценки".replace(",", " "))
    return out


def supply_calc(t, cfg):
    """Закупка по прайсу + доставка %, минимальная цена для маржи и прибыли. None — посчитать нельзя."""
    pc = cfg.get("pricing") or {}
    rows = load_prices(cfg)
    if not rows:
        return None
    lines, missing, cost = [], [], 0.0
    for name, qty in _positions(t):
        qty = qty or 1
        r, how = price_match(name, rows)
        if not r:
            missing.append(name)
            continue
        cost += r["price"] * qty
        lines.append(f"{qty:g} × {r['name']} — {r['price']:,.0f} $" + (" (аналог)" if how == "аналог" else "")
                     + ("" if not r["stock"] or r["stock"].startswith(("Есть", "В прайсе", "Цена есть")) else f", {r['stock'].lower()}"))
    if not cost:
        return {"ok": False, "missing": missing, "why": "позиций нет в прайсе"}
    deliv = cost * pc.get("delivery_pct", 2) / 100
    base = cost + deliv
    profit_need = max(base * pc.get("margin_pct", 10) / 100, pc.get("min_profit_usd", 800))
    min_sell = base + profit_need
    net = budget_net_uah(t)
    budget = net / RATES["USD"] if net else None  # без НДС, как и прайс
    if budget:
        ok = budget >= min_sell
        why = "" if ok else f"бюджет {budget:.0f} $ меньше нужных {min_sell:.0f} $"
    else:
        ok = base * pc.get("margin_pct", 10) / 100 >= pc.get("min_profit_usd", 800)
        why = "" if ok else f"заказ по прайсу {base:.0f} $ — при марже {pc.get('margin_pct', 10)}% прибыль меньше {pc.get('min_profit_usd', 800)} $"
    return {"ok": ok, "why": why, "cost": cost, "deliv": deliv, "base": base, "min_sell": min_sell,
            "budget": budget, "lines": lines, "missing": missing}


def calc_lines(c, cfg):
    pc = cfg.get("pricing") or {}
    usd = RATES["USD"]
    out = [f"💵 <b>Расчёт по прайсу Viber</b> ({esc(PRICES['date'])}):"]
    out += [f"• {esc(short(l, 110))}" for l in c["lines"][:6]]
    if len(c["lines"]) > 6:
        out.append(f"• … и ещё {len(c['lines']) - 6}")
    out.append(f"Закупка {c['cost']:,.0f} $ + доставка {pc.get('delivery_pct', 2):g}% {c['deliv']:,.0f} $ = {c['base']:,.0f} $")
    out.append(f"➡️ Ставить не ниже <b>{c['min_sell']:,.0f} $ ≈ {c['min_sell'] * usd:,.0f} грн</b> "
               f"(маржа ≥{pc.get('margin_pct', 10):g}%, прибыль ≥{pc.get('min_profit_usd', 800):g} $)")
    if c["budget"]:
        pr = c["budget"] - c["base"]
        out.append(f"📈 Бюджет заказчика без НДС {c['budget']:,.0f} $ → прибыль до {pr:,.0f} $ ({pr / c['base'] * 100:.0f}%)")
    if c["missing"]:
        out.append("⚠️ Нет в прайсе, посчитать отдельно: " + esc(short("; ".join(c["missing"]), 200)))
    out.append(f"ℹ️ Курс НБУ {usd:.2f}; из бюджета вычтен НДС 20% (если в тендере не указано, что он без НДС) — прайс сравнивается без НДС")
    return [re.sub(r"(\d),(?=\d{3}\b)", r"\1 ", l) for l in out]



# ---------------------------------------------------------------- где объект (по описанию и документации)

_ABBR = r"(?:м|с|смт|сел|обл|р-н|р|вул|буд|бул|просп|пров|пл|кв|оф|корп|б|т|ім|св|ст|н\.п|прим|д)"
PLACE_KEY = re.compile(
    r"(?:(?:міст[оа]|пункт|населений\s+пункт)\s+(?:поставки|доставки|призначення|монтажу|встановлення)|місц[еяі]\s+(?:поставки(?:\s+товар\w*)?|доставки|виконання(?:\s+(?:робіт|послуг))?|надання\s+послуг|встановлення|монтажу|розташування(?:\s+об['’ʼ]?єкт\w*)?)"
    r"|адрес[аиіу]\s+(?:об['’ʼ]?єкт\w*|поставки|доставки|виконання\w*|місця\s+\w+)"
    r"|(?:об['’ʼ]?єкт\w*|обладнання|товар\w*)\s+(?:за\s+адресою|розташован\w*\s+(?:за\s+адресою|у|в))"
    r"|за\s+адресою"
    r"|place\s+of\s+(?:delivery|performance|installation)|delivery\s+(?:address|location|place)|site\s+(?:location|address)|project\s+location)"
    r"\s*[:\-–—]?\s*", re.I)
PLACE_GEO = re.compile(r"(?:\b(?:м|с|смт|сел)\.\s?|\b(?:місто|село|селище|смт)\s+)[А-ЯІЇЄҐ][\w'’ʼ-]+"
                       r"|[А-ЯІЇЄҐ]\w+(?:ська|цька|зька)\s+(?:обл\.?|область|громад\w*)"
                       r"|\b(?:Kyiv|Odesa|Odessa|Kharkiv|Mykolaiv|Kherson|Dnipro|Lviv|Zaporizhzhia|Chernihiv|Sumy|Poltava)\b", re.I)


def _sentence_end(text, start=0):
    """Индекс конца предложения от start: «;», перевод строки, или точка/!/? перед пробелом и заглавной буквой,
    если точка не после сокращения (м., с., обл., вул.) — 30.12 и «м. Київ» предложение не обрывают."""
    for m in re.finditer(r"[.;!?\n]", text[start:]):
        i = start + m.start()
        ch = text[i]
        if ch in ";\n":
            return i
        nxt = text[i + 1:i + 3]
        if nxt and not re.match(r"\s+[А-ЯІЇЄҐA-Z«\"(]|\s*$", nxt + " " if len(nxt) < 2 else nxt):
            continue
        before = re.search(r"([\w'-]+)$", text[max(start, i - 25):i])
        if ch == "." and before and re.fullmatch(_ABBR, before.group(1), re.I):
            continue
        return i
    return len(text)


def _place_cut(text):
    frag = re.sub(r"\s+", " ", text[:_sentence_end(text)])
    frag = re.split(r"\s+[-–—|]\s+(?:R-?)?UA-\d{4}-\d\d-\d\d-|\s+[-–—|]\s+Zakupivli|\s+[-–—|]\s+E-?Tender", frag, flags=re.I)[0]
    frag = re.split(r"\s+(?:шляхом|з метою|у зв['’ʼ]язку з)\s", frag)[0]
    return re.sub(r"[«»\"“”„]", "", frag).strip(" .;:,–-")


def _sentences(text):
    i = 0
    while i < len(text):
        j = _sentence_end(text, i)
        yield text[i:j]
        i = j + 1


def find_place(texts):
    """texts: [(откуда, текст)]. Возвращает (фрагмент, откуда) или (None, None).
    Сначала явные «місце поставки / за адресою / адреса об'єкта», потом предложение с населённым пунктом и областью."""
    for src, txt in texts:
        txt = re.sub(r"[ \t\xa0]+", " ", txt or "")
        for m in PLACE_KEY.finditer(txt):
            frag = _place_cut(txt[m.end():m.end() + 260])
            if len(frag) >= 4 and (PLACE_GEO.search(frag) or re.search(r"\b(?:вул|просп|пров)\.|\bвулиц", frag, re.I)):
                parts = [x.strip() for x in re.split(r"\s+/\s+", frag)]
                ua = [x for x in parts if re.search(r"[а-яіїєґ]", x, re.I)]
                if len(parts) > 1 and ua:
                    frag = ua[0]  # «Odesa Oblast, … / Одеська обл., …» — берём украинскую часть
                return short(frag, 160), src
    for src, txt in texts:
        txt = re.sub(r"[ \t\xa0]+", " ", txt or "")
        for sent in _sentences(txt):
            if re.search(r"[А-ЯІЇЄҐ]\w+(?:ська|цька|зька)\s+(?:обл\.?|область)", sent) and \
                    re.search(r"\b(?:м|с|смт)\.\s?[А-ЯІЇЄҐ]|\b(?:місто|село|селище)\s+[А-ЯІЇЄҐ]", sent) and \
                    re.search(r"(?i)об['’ʼ]?єкт|для\b|встановлен|монтаж|поставк|доставк|забезпеч|розташ|громад", sent):
                return short(_addr_span(sent), 160), src
    return None, None


_ADDR_START = re.compile(r"[А-ЯІЇЄҐ][\w'’ʼ-]+(?:ська|цька|зька)\s+(?:обл\.?|область)"
                         r"|\b(?:м|с|смт)\.\s?[А-ЯІЇЄҐ]|\b(?:місто|село|селище)\s+[А-ЯІЇЄҐ]")
_ADDR_STREET = re.compile(r"(?i)\b(?:вул\.?|вулиц[яі]|просп\.?|проспект|пров\.?|провулок|бульв?\.?|бульвар|пл\.|площа|шосе)"
                          r"\s*[^,;/]{2,40}?,?\s*(?:буд(?:инок|\.)?\s*)?\d+[\w/-]*")


def _addr_span(sent):
    """Из длинного предложения («Закупівля - … Херсонська область, м. Херсон, вул. Українська, 81 / English…»)
    берёт только адрес: от области или населённого пункта до номера дома."""
    sent = re.split(r"\s+/\s+", sent)[0]
    m = _ADDR_START.search(sent)
    if not m:
        return sent.strip()
    rest = sent[m.start():]
    st = _ADDR_STREET.search(rest)
    if st and st.start() < 120:
        return rest[:st.end()].strip(" ,.;:-–—«»\"")
    rest = re.split(r"\s+[-–—]\s+|[«»\"]|\s+(?:для|шляхом|з метою)\s", rest)[0]
    return short(rest.strip(" ,.;:-–—"), 120)


_SETTLE = re.compile(r"\b(?:м|с|смт|сел)\.\s?[А-ЯІЇЄҐ]|\b(?:місто|село|селище|смт)\s+[А-ЯІЇЄҐ]|\b(?:city|village|town|settlement)\b", re.I)
_STREET_EN = re.compile(r"\b(?:street|str\.|avenue|ave\.)", re.I)
_REG_STEM = re.compile(r"([А-ЯІЇЄҐ][а-яіїєґ'’ʼ-]{3,})(?:ськ|цьк|зьк)(?:а|ої|ій|у)\s+(?:обл|область|області)")


def place_score(p):
    """Точность адреса: 3 — улица и дом, 2 — населённый пункт, 1 — только область или общие слова, 0 — пусто."""
    if not p:
        return 0
    if _ADDR_STREET.search(p) or (_STREET_EN.search(p) and re.search(r"\d", p)):
        return 3
    return 2 if _SETTLE.search(p) else 1


def same_region(a, b):
    """Не спорят ли адреса: если область названа в обоих, она должна совпасть."""
    x, y = ({m.group(1)[:5].lower() for m in _REG_STEM.finditer(s or "")} for s in (a, b))
    return not x or not y or bool(x & y)


_NOT_SITE = re.compile(r"(?i)юридичн|поштов|р/р|рахун|банк|єдрпоу|іпн|e-?mail|тел\.|телефон|замовник\w*\s*:|учасник|подач\w* пропозиц|registered|legal address|headquarter|головн\w* офіс")
_ADDR_PRE = re.compile(r"(?:(?:[А-ЯІЇЄҐ][\w'’ʼ-]{2,30}(?:ська|цька|зька)\s(?:обл\.?|область)|[А-ЯІЇЄҐ][\w'’ʼ-]{2,30}(?:ський|цький|зький)\s(?:р-н|район)|[А-ЯІЇЄҐ][\w'’ʼ-]{2,30}\s(?:ОТГ|ТГ|громада))\s?,\s?){1,3}$")
_ADDR_FULL = re.compile(
    r"(?:\b(?:м|с|смт|сел)\.\s?|\b(?:місто|село|селище|смт)\s+)[А-ЯІЇЄҐ][\w'’ʼ-]+(?:\s[А-ЯІЇЄҐ][\w'’ʼ-]+)?\s*,?\s*"
    r"(?:вул\.?|вулиц[яі]|просп\.?|проспект|пров\.?|провулок|бульв?\.?|бульвар|пл\.|площа|шосе)\s*[^,;/\n]{2,40}?,?\s*(?:№\s*)?(?:буд(?:инок|\.)?\s*)?\d{1,4}(?!\d)(?:[ ]?[-/]?[ ]?[А-ЯІЇЄҐа-яіїєґ](?![\w'’ʼ.]))?(?:/\d{1,4}(?!\d))?")


def _addr_key(p):
    """Одинаковые адреса, записанные по-разному, — один ключ: слова улицы и номер дома."""
    m = _ADDR_STREET.search(p) or re.search(r".*", p)
    w = re.sub(r"(?i)\b(?:вул|вулиц[яі]|просп|проспект|пров|провулок|бульв?|бульвар|пл|площа|шосе|буд|будинок)\b\.?", " ", m.group(0))
    return re.sub(r"[^\w/]+", "", w.lower())


def all_places(texts, buyer=""):
    """Все полные адреса объектов (город + улица + дом) из текстов и документов, без адреса заказчика и реквизитов."""
    out, skip = {}, {_addr_key(buyer)} if place_score(buyer) == 3 else set()
    for _, txt in texts:
        txt = re.sub(r"[ \t\xa0]+", " ", txt or "")
        for m in _ADDR_FULL.finditer(txt):
            back = txt[max(0, m.start() - 130):m.start()].rsplit("\n", 1)[-1]
            pre = _ADDR_PRE.search(back)
            before = back[:pre.start()] if pre else back
            if _NOT_SITE.search(before):
                continue
            p = clean_place(re.sub(r"\s+", " ", (pre.group(0) if pre else "") + m.group(0)))
            k = _addr_key(p)
            p = re.sub(r"\s+,", ",", re.sub(r"\b(м|с|смт)\.(?=[А-ЯІЇЄҐ])", r"\1. ", p))
            if not k or k in skip:
                continue
            town = re.search(r"(?:\b(?:м|с|смт|сел)\.\s?|\b(?:місто|село|селище)\s+)([А-ЯІЇЄҐ][\w'’ʼ-]+)", p)
            k = (town.group(1)[:5].lower() if town else "") + "|" + k
            same = next((q for q in out if _same_addr(q, k)), None)  # тот же дом с опечаткой в улице
            if same is None:
                out[k] = short(p, 160)
            elif len(p) > len(out[same]):
                out[same] = short(p, 160)
    return list(out.values())


def _same_addr(a, b):
    import difflib
    (ta, a), (tb, b) = a.split("|", 1), b.split("|", 1)
    ra, rb = (re.match(r"(\D*?)(\d.*)$", x) for x in (a, b))
    if not ra or not rb or ta != tb:
        return a == b and ta == tb
    return (ra.group(2).startswith(rb.group(2)) or rb.group(2).startswith(ra.group(2))) and re.match(r"\d+", ra.group(2)).group(0) == re.match(r"\d+", rb.group(2)).group(0) \
        and max(difflib.SequenceMatcher(None, x, y).ratio() for x, y in ((ra.group(1), rb.group(1)), (ra.group(1)[-9:], rb.group(1)[-9:]))) >= 0.75


_INST = re.compile(r"(?i)лікарн|амбулатор|диспансер|поліклінік|ліце[йю]|гімназ|школа|дитяч\w* сад|центр первинної|медичн\w* центр|заклад з надання|пологов|насосн\w* станц|hospital|clinic|school|lyceum")


def all_institutions(texts):
    """Названия учреждений из списка объектов, когда адресов нет: по ним место находится на карте."""
    out = []
    for _, txt in texts:
        for l in (txt or "").split("\n"):
            l = re.sub(r"\s+", " ", l).strip(" ,;.•-–—\t0123456789").replace('"', "")
            ua = [x for x in l.split(" / ") if re.search(r"[а-яіїєґ]", x)]
            l = ua[0].strip() if ua else l
            if 12 <= len(l) <= 130 and re.match(r"[А-ЯІЇЄҐA-Z«\"]", l) and _INST.search(l) and not re.search(r"(?i)[:?]|постач|закуп|тендер|учасник|підтвердж|procure|supplier|shall|must|повин", l) and l not in out:
                out.append(l)
    # «Обласна клінічна лікарня» рядом с «Херсонська обласна клінічна лікарня» — одно и то же
    return [x for x in out if not any(x is not y and x.lower() in y.lower() for y in out)][:30]


_ADDR_EN = re.compile(r"[A-Z][\w'’-]+(?:\s[A-Z][\w'’-]+)?\s(?:settlement|village|city|town)\b[^\n;]{0,120}?(?:\d+[A-Za-z]?\s[A-Z]?[\w'’ -]{0,40}?(?:street|str\.?|avenue)|(?:street|str\.?|avenue)[ ,]*\d+[A-Za-z]?|\d+\s(?:street|str\.?))", re.I)


def english_places(texts):
    out = {}
    for _, txt in texts:
        for m in _ADDR_EN.finditer(re.sub(r"[ \t\xa0]+", " ", txt or "")):
            p = m.group(0).strip(" ,.")
            out.setdefault(re.sub(r"\W+", "", p.lower()), short(p, 160))
    return list(out.values())[:40]


def _xml_text(z, names):
    out = []
    for n in names:
        try:
            x = z.read(n).decode("utf-8", "replace")
        except KeyError:
            continue
        x = re.sub(r"</w:p>|</a:p>|<w:br/>|</row>|</si>", "\n", x)
        out.append(html.unescape(re.sub(r"<[^>]+>", " ", x)))
    return "\n".join(out)


def ole_text(data, low=""):
    """Текст из старых .doc / .xls."""
    if not low.endswith(".doc"):
        try:
            import xlrd
            b = xlrd.open_workbook(file_contents=data, logfile=open(os.devnull, "w"))
            return "\n".join(str(c.value) for s in b.sheets()[:5] for row in s.get_rows() for c in row if str(c.value).strip())
        except Exception:
            pass
    # в .doc текст лежит кусками UTF-16 или cp1251 — берём связные отрезки
    ok = r"[А-Яа-яІіЇїЄєҐґЁёA-Za-z0-9 \t\r\n.,;:!?()«»\"'’ʼ№/%+*=–—-]{12,}"
    parts = [m.group(0) for off in (0, 1) for m in re.finditer(ok, data[off:].decode("utf-16-le", "ignore"))]
    parts += [m.group(0) for m in re.finditer(ok, data.decode("cp1251", "ignore"))]
    return "\n".join(p.replace("\r", "\n") for p in parts if len(re.findall(r"[а-яіїєґ]", p)) > len(p) * 0.4)


def _run(cmd, timeout):
    import subprocess
    return subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=timeout).returncode == 0


def archive_text(data, limit=10):
    """RAR и 7z: распаковываем программой 7z, если она есть на сервере."""
    import shutil, tempfile
    exe = shutil.which("7z") or shutil.which("7zz")
    if not exe:
        return ""
    with tempfile.TemporaryDirectory() as d:
        src, dst = os.path.join(d, "a.bin"), os.path.join(d, "out")
        with open(src, "wb") as f:
            f.write(data)
        _run([exe, "x", "-y", "-o" + dst, src], 60)
        out, size = [], 0
        for root, _, fs in os.walk(dst):
            for n in sorted(fs, key=doc_rank):
                p = os.path.join(root, n)
                if len(out) >= limit or os.path.islink(p) or not re.search(r"(?i)\.(pdf|docx?|xlsx?|txt)$", n):
                    continue
                size += os.path.getsize(p)
                if size > 60e6:
                    return "\n".join(out)
                with open(p, "rb") as f:
                    out.append(doc_text(f.read(), n))
        return "\n".join(out)


OCR = {"ready": None, "left": 12}  # страниц за один запуск, чтобы проверка не затягивалась


def ocr(data, kind):
    """Распознаёт скан. Программы ставятся на сервере GitHub один раз за запуск и только когда попался скан."""
    import shutil, tempfile, glob
    if OCR["left"] <= 0:
        return ""
    if OCR["ready"] is None:
        have = lambda: bool(shutil.which("tesseract") and shutil.which("pdftoppm"))
        if not have() and os.environ.get("GITHUB_ACTIONS") == "true":
            try:
                _run(["sudo", "apt-get", "update", "-qq"], 90)
                _run(["sudo", "apt-get", "install", "-y", "-qq", "tesseract-ocr", "tesseract-ocr-ukr", "tesseract-ocr-eng", "poppler-utils"], 150)
            except Exception as e:
                log("распознавание не установилось:", type(e).__name__)
        OCR["ready"] = have()
    if not OCR["ready"]:
        return ""
    with tempfile.TemporaryDirectory() as d:
        src = os.path.join(d, "in")
        with open(src, "wb") as f:
            f.write(data)
        n = min(6, OCR["left"])
        imgs = [src]
        if kind == "pdf":
            _run(["pdftoppm", "-r", "200", "-gray", "-l", str(n), "-png", src, os.path.join(d, "p")], 90)
            imgs = sorted(glob.glob(os.path.join(d, "p*.png")))
        out = []
        for i, im in enumerate(imgs[:n]):
            OCR["left"] -= 1
            _run(["tesseract", im, os.path.join(d, f"t{i}"), "-l", "ukr+eng"], 60)
            try:
                with open(os.path.join(d, f"t{i}.txt"), encoding="utf-8", errors="replace") as f:
                    out.append(f.read())
            except OSError:
                pass
        log("скан распознан, страниц:", len(out))
        return "\n".join(out)


def doc_text(data, name=""):
    """Текст из PDF / DOCX / XLSX (без лишних зависимостей; для PDF — pypdf, если установлен)."""
    import io, zipfile
    low = (name or "").lower()
    try:
        if data[:4] == b"PK\x03\x04":
            z = zipfile.ZipFile(io.BytesIO(data))
            names = z.namelist()
            if "word/document.xml" in names:
                return _xml_text(z, ["word/document.xml"] + [n for n in names if re.match(r"word/(header|footer)\d*\.xml", n)])
            if "xl/sharedStrings.xml" in names or any(n.startswith("xl/worksheets/") for n in names):
                return _xml_text(z, ["xl/sharedStrings.xml"] + [n for n in names if n.startswith("xl/worksheets/sheet")][:5])
            # обычный архив с документацией: читаем файлы внутри
            out = []
            for n in [n for n in names if re.search(r"(?i)\.(pdf|docx?|xlsx?|txt|zip|rar|7z)$", n)][:12]:
                try:
                    out.append(doc_text(z.read(n), n))
                except Exception:
                    pass
            return "\n".join(out)
        if data[:5] == b"%PDF-" or low.endswith(".pdf"):
            try:
                from pypdf import PdfReader
            except ImportError:
                return ""
            r = PdfReader(io.BytesIO(data))
            txt = "\n".join((pg.extract_text() or "") for pg in r.pages[:40])
            return txt if len(re.sub(r"\s", "", txt)) > 40 * min(len(r.pages), 5) else (ocr(data, "pdf") or txt)  # скан без текста — распознаём
        if data[:8] == b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1":  # старые .doc и .xls
            return ole_text(data, low)
        if data[:6] == b"7z\xbc\xaf\x27\x1c" or data[:4] == b"Rar!":
            return archive_text(data)
        if data[:3] == b"\xff\xd8\xff" or data[:4] == b"\x89PNG":
            return ocr(data, "img")
        if low.endswith((".txt", ".csv", ".html", ".htm")):
            return re.sub(r"<[^>]+>", " ", data.decode("utf-8", "replace"))
    except Exception as e:
        log("документ не прочитался:", short(name, 60), type(e).__name__)
    return ""


def fetch_doc(url, max_mb=15):
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=60) as r:
        cd = r.headers.get("Content-Disposition") or ""
        data = r.read(max_mb * 1024 * 1024 + 1)
    if len(data) > max_mb * 1024 * 1024:
        return b"", ""
    m = re.search(r"filename\*?=(?:UTF-8'')?\"?([^\";]+)", cd)
    name = urllib.parse.unquote(m.group(1)) if m else url.rsplit("/", 1)[-1]
    return data, name


def locate_object(t, cfg, max_docs=12):
    """Ищет место объекта: описание и поля поставки, потом файлы документации. Запоминает в t["_place"].
    Нашлась только область или город — читает документы дальше: вдруг там улица и дом. Все адреса объектов — в t["_places"]."""
    if "_place" in t:
        return t["_place"]
    texts = list(t.get("_texts") or [])
    if t.get("description"):
        texts.insert(0, ("описание", re.sub(r"<[^>]+>", " ", html.unescape(str(t["description"])))))
    buyer = str(((t.get("procuringEntity") or {}).get("address") or {}).get("region") or "")
    place, src = find_place(texts)
    if t.get("title") and place_score(place) < 3:
        p2, s2 = find_place([("название", t["title"])])
        if place_score(p2) > place_score(place) and same_region(place, p2):
            place, src = p2, s2
    many = bool(MULTI.search(t.get("title") or ""))
    checked, read = 0, []
    if place_score(place) < 3 or many:
        for url in (t.get("_docs") or [])[:max_docs]:
            if checked and out_of_time():
                break
            try:
                data, name = fetch_doc(url)
            except Exception as e:
                log("документ не скачался:", short(url, 80), type(e).__name__)
                continue
            txt = doc_text(data, name)
            t.setdefault("_doc_cache", {})[url] = txt
            checked += 1
            if not txt:
                continue
            label = "документ «" + short(name, 60) + "»"
            read.append((label, txt))
            p2, s2 = find_place([(label, txt)])
            if place_score(p2) > place_score(place) and same_region(place, p2) and _addr_key(p2) != _addr_key(buyer):
                place, src = p2, s2
            if place_score(place) == 3 and not many:
                break
    found = [p for p in all_places(texts[:1] + [x for x in texts[1:] if x[0] != "страница тендера"] + read, buyer) if same_region(place, p)]
    if place_score(place) < 3 and len(found) == 1:
        place, src = found[0], (read[-1][0] if read else src)
    elif place_score(place) < 3 and len(found) > 1 and len(found) <= 40:
        place, src = place or found[0], src or (read[-1][0] if read else "")
    # чужие адреса из типовых документов не показываем: список — только когда объектов в закупке несколько
    t["_places"] = found[:40] if len(found) > 1 and (many or place_score(place) < 3) else []
    if many and not found:
        en = english_places(texts + read)
        t["_places"] = en if len(en) > 1 else all_institutions(read)
    t["_place"] = (place, src, checked)
    return t["_place"]


def commercial_message(t, src, url, reasons, home, deadline, extra, cfg):
    cat, main = tender_category(t, cfg)
    where = "Одесская область" if home else "другая область"
    lines = [f"💼 <b>{'Донорский' if 'донор' in src else 'Коммерческий'} тендер</b> · {src}", f"{'🔥 ' if main and home else ''}<b>{esc(cat)}</b> · {where}"]
    if deadline and (deadline - datetime.now(timezone.utc)).total_seconds() < cfg.get("urgent_days", 3) * 86400:
        lines.append("⚡ Срочно: мало времени на подготовку")
    if is_deye(t, cfg):
        lines.append("🟢 Deye — наше оборудование")
    if t.get("_unclear"):
        lines.append("⚠️ Монтаж не указан — проверьте документацию: возможно, только поставка")
    else:
        lines.append(WORK_KIND[work_kind(t, cfg)])
    pe = t.get("procuringEntity") or {}
    amount, cur, _ = tender_value(t)
    lines += ["", f"<b>{esc(to_ru(t.get('title'), 300))}</b>", "",
              ] + ([f"🏢 Заказчик: {esc(to_ru(pe.get('name'), 150))}"] if pe.get("name") else [])
    place, psrc, checked = t.get("_place") or (None, None, 0)
    if place:
        lines.append(f"🎯 Объект: <b>{esc(to_ru(place))}</b>"
                     + (f" <i>(из файла {esc(psrc.split('«', 1)[-1].rstrip('»'))})</i>" if (psrc or "").startswith("документ") else ""))
    elif "_place" in t:
        lines.append("🎯 Объект: <b>не указан</b> — в описании" + (f" и документах ({checked})" if checked else "")
                     + " адреса нет; ответьте на карточку файлом документации или уточните у заказчика")
    elif not home:
        lines.append("ℹ️ Это адрес компании; где объект — смотрите в документации")
    if amount:
        lines.append(f"💰 Ожидаемая стоимость: {fmt_money(amount, cur)}")
    elif t.get("_est"):
        usd = RATES.get("USD") or 42
        lines.append(f"💰 Ожидаемая стоимость: не указана · <b>оценка бота ≈ {t['_est']:,.0f} $</b> (≈ {t['_est'] * usd:,.0f} грн)"
                     .replace(",", " "))
    else:
        lines.append("💰 Ожидаемая стоимость: не указана · оценить не удалось: " + esc(t.get("_est_why") or estimate_why(t)))
    lines.append(f"⏳ Предложения до: <b>{fmt_dt(deadline)}</b>{days_left(deadline)}")
    lines += extra
    return "\n".join(lines)


def commercial_card(st, cfg, tg, t, src, url, deadline, extra, ident):
    """Проверка фильтра, поиск места объекта, расчёт по прайсу и текст карточки.
    Возвращает (текст или None, home)."""
    ok, reasons, home, uah, why = match_commercial(t, cfg)
    if (ok or why == "коммерческий, не Одесская область и не главная категория") and (cfg.get("commercial") or {}).get("locate", True):
        # где объект: по описанию и документации; объект в Одесской области — тендер считается одесским
        try:
            place = locate_object(t, cfg)[0]
        except Exception as e:
            log("поиск места объекта:", type(e).__name__, e)
            place = None
        if place and not home and is_home(t, cfg):
            ok, reasons, home, uah, why = match_commercial(t, cfg)
    if ok and (cfg.get("pricing") or {}).get("enabled") and work_kind(t, cfg) == "supply":
        c = supply_calc(t, cfg)
        if c is None and PRICES["err"] and "PRICE_SHEET_URL" not in PRICES["err"]:
            alert_once(st, tg, "price_sheet", "⚠️ Таблица цен «Цены Вайбера» не открылась ("
                       + esc(PRICES["err"]) + "). Тендеры на поставку приходят без расчёта прибыли. "
                       "Проверьте секрет PRICE_SHEET_URL и доступ к таблице по ссылке.", every_hours=24)
        if c is not None:
            if not c["ok"]:
                log("Поставка не проходит по прибыли:", short(t.get("title"), 80), "—", c["why"])
                return None, home
            extra = list(extra) + [""] + calc_lines(c, cfg)
            t["_est"] = c["min_sell"]
    if not ok:
        return None, home
    try:
        extra = [volume_line(work_volume(t, cfg))] + list(extra)
    except Exception:
        log("Объём:", traceback.format_exc())
    if work_kind(t, cfg) != "supply" and (cfg.get("pricing") or {}).get("enabled"):
        try:
            e = estimate(t, cfg)
        except Exception:
            log("Оценка:", traceback.format_exc())
            e = None
        if e:
            t["_est"] = e["total"]
            extra = list(extra) + estimate_lines(e, t, cfg)
            log(f"Оценка: {short(t.get('title'), 60)} → ≈{e['total']:.0f} $ (обор. {e['eq']:.0f}, кВт {e['kw']}, кВт·ч {e['kwh']})")
        else:
            t["_est_why"] = estimate_why(t)
            log(f"Оценка: {short(t.get('title'), 60)} → нет данных (мощность не указана)")
    return commercial_message(t, src, url, reasons, home, deadline, extra, cfg), home


def queue_digest(st, cfg, t, src, url, deadline, key=None):
    place = (t.get("_place") or (None,))[0]
    where = place or short_address(region_label(t), brief=True) or "область не указана"
    amount, cur, _ = tender_value(t)
    st.setdefault("digest", {}).setdefault("queue", []).append({
        "cat": tender_category(t, cfg)[0], "title": to_ru(t.get("title"), 250), "url": url, "src": src,
        "where": to_ru(where, 140), "end": deadline.isoformat() if deadline else None,
        "who": to_ru((t.get("procuringEntity") or {}).get("name"), 120) or None,
        "budget": fmt_money(amount, cur) if amount else None,
        "est": round(t["_est"]) if t.get("_est") else None,
        "est_why": None if t.get("_est") else (t.get("_est_why") or estimate_why(t)),
        "kind": "unclear" if t.get("_unclear") else work_kind(t, cfg), "key": key})


# ---------------- список в группе — те же слова, суммы и порядок, что в разделе «Тендеры» в CRM (app.js: tOwn, TK, tCat, tAddr, tCost, tLeft)

CRM_KIND = {"install": "Монтаж", "both": "Поставка и монтаж", "supply": "Поставка", "services": "Услуги", "unclear": "Поставка или монтаж, не указано"}
CRM_GROUPS = ("Горит: 2 дня и меньше", "На этой неделе", "Есть время", "Срок не указан")


def crm_rec(st, x):
    """Запись тендера, которую показывает CRM. Нет ключа или данных ещё нет — строка будет по-старому."""
    r = st.get("comm_sent", {}).get(x.get("key") or "")
    return r if isinstance(r, dict) and r.get("info") else None


def days_to(end):
    e = parse_dt(end) if isinstance(end, str) else end
    return (e.astimezone(KYIV).date() - datetime.now(KYIV).date()).days if e else None


def crm_group(end):
    n = days_to(end)
    return 3 if n is None else 0 if n <= 2 else 1 if n <= 7 else 2


def crm_usd(n, rate):
    x = n / rate
    k = 1000 if x >= 1e5 else 100 if x >= 1e4 else 50
    return f"{(int(x / k + .5) * k) or round(x):,} $".replace(",", " ")


def crm_mln(n):
    return (f"{n / 1e6:.1f}".rstrip("0").rstrip(".").replace(".", ",") + " млн") if n >= 1e6 else f"{int(n / 1e3 + .5)} тыс"


def crm_cost(r, rate):
    vol = ": " + r["vol"] if r.get("vol") else ""
    if r.get("uah"):
        return "≈ " + crm_usd(r["uah"], rate), "бюджет заказчика " + fmt_money(r["uah"], "UAH") + (f", оценка бота ≈ {crm_usd(r['est'], rate)}" if r.get("est") else "")
    if not r.get("est"):
        return "бот считает", "появится после проверки"
    m, g = crm_usd(r["est"], rate), f", {crm_mln(r['est'])} грн"
    if r.get("est_by") == "similar":
        return "≈ " + m, f"грубо{g}, похожие стоят {crm_usd(r['est_lo'], rate)} – {crm_usd(r['est_hi'], rate)}"
    if r.get("est_by") == "part":
        return "от ≈ " + m, "несколько объектов, посчитана часть" + g + vol
    return "≈ " + m, "оценка бота" + g + vol


def crm_addr(r):
    pls = [p for p in r.get("places") or [] if p]
    if not r.get("place"):
        return "Адрес не указан, смотрите документы"
    if r.get("place_kind") == "buyer":
        return f"Объект не указан. Заказчик: <b>{esc(r['place'])}</b>"
    what = {"supply": "Куда везти", "unclear": "Где объект"}.get(r.get("kind"), "Где монтаж")
    p = re.sub(r" и другие объекты$", "", r["place"]) if pls else r["place"]
    obj = f"{len(pls)} {plural(len(pls), 'объект', 'объекта', 'объектов')}"
    only_region = "обл" in r["place"] and not re.search(r"\d", r["place"])
    return f"{what}: <b>{esc(p)}</b>" + ("" if not pls else f" · {obj}" if only_region else f" · всего {obj}")


def crm_line(i, r, x, rate):
    src, url, cat = str(r.get("src") or ""), str(r.get("url") or ""), str(r.get("cat") or "")
    own = ("Государственный" if src == "prozorro" or re.search(r"prozorro\.gov|publichni-zak", url, re.I)
           else "Донорский" if re.search(r"undp|contracts ?finder|донор", src, re.I) else "Частный")
    cat = "Резерв, АКБ" if cat.startswith("🔋") else "Солнечная станция" if cat.startswith("☀") else re.sub(r"^\W+", "", cat)
    end, n = x.get("end") or r.get("end"), days_to(x.get("end") or r.get("end"))
    left = ("срок не указан" if n is None else "последний день" if n <= 0 else "остался 1 день" if n == 1 else f"ещё {n} {plural(n, 'день', 'дня', 'дней')}")
    cost, how = crm_cost(r, rate)
    src = "SmartTender" if "smarttender" in src.lower() else re.sub(r"^mail:", "", src)
    return (f"\n{i}. <a href=\"{esc_attr(url)}\"><b>{esc(to_ru(r.get('title')))}</b></a>\n"
            f"    {own} · {CRM_KIND.get(r.get('kind'), CRM_KIND['unclear'])}" + (" · Одесская обл." if r.get("home") else "") + (f" · {esc(cat)}" if cat else "") + "\n"
            f"    📍 {crm_addr(r)}\n"
            f"    💰 <b>{cost}</b> {esc(how)}\n"
            f"    ⏳ " + (f"до {parse_dt(end).astimezone(KYIV):%d.%m}, " if n is not None else "") + f"{left} · {esc(src)}\n")


DIGEST_KEEP_DAYS = 7  # тендеры из рассылок без срока держим в сводке не дольше недели


def _digest_alive(x, now):
    if x.get("end"):
        end = parse_dt(x["end"])
        return end is None or end > now
    x.setdefault("at", now_ts())  # записи до 12.2026 без отметки времени — отсчёт с сегодняшнего дня
    return now_ts() - x["at"] < DIGEST_KEEP_DAYS * 86400


ET_END_KEYS = ("tenderEndDate", "tenderPeriodEnd", "tenderPeriodEndDate", "endDate")


def _digest_still_open(x, now):
    """Перепроверка строки сводки перед отправкой. False — приём на площадке уже закрыт или закупка отменена.
    Ошибка сети — True: лучше прислать, чем молча потерять тендер."""
    url = x.get("url") or ""
    try:
        if "e-tender.ua" in url:
            tid = (urllib.parse.parse_qs(urllib.parse.urlparse(url).query).get("id") or [""])[0]
            if not tid:
                return True
            d = etender_get(tid)
            if not d:
                return True
            if d.get("isClosed") or d.get("isCanceled") or d.get("isCancelled"):
                log("Сводка: закрыт на E-Tender, не шлём", tid)
                return False
            for k in ET_END_KEYS:
                end = parse_dt(d.get(k)) if d.get(k) else None
                if end:
                    if end < now:
                        log("Сводка: срок на E-Tender прошёл, не шлём", tid)
                        return False
                    x["end"] = end.isoformat()  # срок мог сдвинуться — в сводке покажем актуальный
                    break
        elif "zakupivli.pro" in url:
            page = http(url, headers={"Accept": "text/html"}, timeout=40).decode("utf-8", "replace")
            txt = re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ",
                         re.sub(r"<(script|style)[^>]*>.*?</\1>", " ", page, flags=re.S))))
            if re.search(r"Очікувана вартість.{0,80}?(Відмінена|Скасована|Не відбулася|Неуспішна|Завершена)", txt):
                log("Сводка: закупка на Zakupivli.Pro уже не принимает предложения, не шлём", url)
                return False
    except Exception:
        log("Сводка: не удалось перепроверить", url, traceback.format_exc()[-200:])
    return True


def _digest_line(i, x):
    end = parse_dt(x["end"]) if x.get("end") else None
    kind = re.sub(r"</?b>", "", WORK_KIND.get(x.get("kind") or "", "")).split(",")[0]
    return (f"\n{i}. {(x.get('cat') or '📄').split()[0]} <a href=\"{esc_attr(x.get('url'))}\">{esc(to_ru(x.get('title')))}</a>\n"
            + (f"    {kind}\n" if kind else "")
            + (f"    🏢 {esc(to_ru(x['who']))}\n" if x.get("who") else "")
            + f"    📍 {esc(to_ru(x.get('where') or 'область не указана'))}\n"
            + f"    💰 Бюджет: {esc(x.get('budget') or 'не указан')}"
            + (f" · оценка бота ≈{x['est']:,} $".replace(",", " ") if x.get("est")
               else f" · оценить не удалось: {esc(x['est_why'])}" if not x.get("budget") and x.get("est_why")
               else " · оценки нет: мало данных" if not x.get("budget") else "")
            + (f"\n    ⏳ до {end.astimezone(KYIV):%d.%m}" if end else "\n    ⏳ срок не указан") + f" · {esc(x.get('src'))}\n")


def requeue_open(st):
    """Режим open: ещё раз прислать список открытых тендеров других областей, с кнопками и данными из CRM."""
    q, now = st.setdefault("digest", {}).setdefault("queue", []), datetime.now(timezone.utc)
    have = {x.get("key") for x in q}
    for k, r in st.get("comm_sent", {}).items():
        if not isinstance(r, dict) or not r.get("digest") or k in have or r.get("award") or not r.get("title"):
            continue
        end = parse_dt(r.get("end"))
        if end > now if end else now_ts() - (r.get("at") or 0) < 21 * 86400:  # как tOpen в CRM
            q.append({"cat": r.get("cat"), "title": r["title"], "url": r.get("url"), "src": r.get("src"), "where": None,
                      "end": r.get("end"), "est": None, "who": r.get("company"), "key": k,
                      "budget": fmt_money(r["uah"], "UAH") if r.get("uah") else None,
                      "kind": {"both": "install"}.get(r.get("kind"), r.get("kind") or "")})


def send_digest(st, cfg, tg, force=False):
    """Раз в день (digest.hour по Киеву) — одно сообщение со списком тендеров других областей."""
    dg = st.setdefault("digest", {})
    nowu = datetime.now(timezone.utc)
    q = [x for x in dg.get("queue", []) if _digest_alive(x, nowu)]
    dg["queue"] = q
    now = datetime.now(KYIV)
    today = now.strftime("%Y-%m-%d")
    if not q:
        return
    if not force and (dg.get("last") == today or now.hour < (cfg.get("digest") or {}).get("hour", 9)):
        return
    # перед отправкой — свежий статус на площадке: заказчик мог закрыть приём досрочно или отменить закупку
    q = [x for x in q if _digest_still_open(x, nowu)]
    dg["queue"] = q
    if not q:
        log("Сводка других областей: все тендеры уже закрыты на площадках")
        return
    q.sort(key=lambda x: (crm_group(x.get("end")), x.get("end") or "9", (x.get("cat") or "")[:2] not in ("☀️", "🔋")))
    rate = st.get("crm_rate") or RATES.get("USD") or 42
    total = len(q)
    head = f"🗂 <b>Тендеры других областей</b> · {total}\n<i>Одесская область приходит сразу отдельными карточками</i>\n"
    chunks, cur, items, grp = [], head, [], None
    sizes = [crm_group(x.get("end")) for x in q]
    for i, x in enumerate(q, 1):
        rec, g = crm_rec(st, x), sizes[i - 1]
        line = crm_line(i, rec, x, rate) if rec else _digest_line(i, x)
        if g != grp:
            line, grp = f"\n<b>{CRM_GROUPS[g]}</b> · {sizes.count(g)}\n" + line.lstrip("\n"), g
        if items and len(cur) + len(line) > TG_LIMIT:
            chunks.append((cur, items))
            cur, items = "", []
        cur += line
        items.append(x)
    chunks.append((cur, items))
    for text, part in chunks:
        rows = [[n, x["key"]] for n, x in enumerate(q, 1) if x.get("key") in st.get("comm_sent", {}) and any(x is y for y in part)]
        mid = tg.send(text, digest_keyboard(st, rows) or None)
        if mid is None and not tg.dry:
            # уже отправленные части из очереди убраны — при повторе они не придут второй раз
            log(f"Сводка других областей: отправлено {total - len(dg['queue'])} из {total}, остальное позже")
            return
        if mid and rows:
            dg.setdefault("msgs", {})[str(mid)] = rows
            for m in sorted(dg["msgs"], key=int)[:-60]:
                del dg["msgs"][m]
        dg["queue"] = [x for x in dg["queue"] if not any(x is y for y in part)]
        checkpoint(st, every=0)
    dg["queue"], dg["last"] = [], today
    log(f"Сводка других областей: {total}")


def item_failed(st, key):
    """Ошибка на одном тендере площадки. True — 3 раза подряд: пропускаем его, чтобы не застрять навсегда."""
    f = st.setdefault("comm_fail", {})
    f[key] = f.get(key, 0) + 1
    log("Тендер", key, "ошибка", f[key], traceback.format_exc()[-600:])
    if f[key] >= 3:
        f.pop(key, None)
        log("Тендер", key, "пропущен после 3 ошибок")
        return True
    return False


def send_commercial(st, cfg, tg, key, t, src, url, deadline, extra, ident):
    """True — отправлено/в сводку, False — не подходит или уже было, None — повторить в следующий раз."""
    if key in st.get("comm_sent", {}):
        return False  # уже присылали
    if deadline and deadline < datetime.now(timezone.utc):
        return False
    if out_of_time():
        return None  # время запуска вышло — продолжим в следующую проверку
    try:
        r = _send_commercial(st, cfg, tg, key, t, src, url, deadline, extra, ident)
    except Exception:
        # один «битый» тендер не должен ломать всю площадку: 3 попытки, потом пропускаем
        return False if item_failed(st, key) else None
    st.get("comm_fail", {}).pop(key, None)
    if r:
        checkpoint(st)
    return r


def _send_commercial(st, cfg, tg, key, t, src, url, deadline, extra, ident):
    text, home = commercial_card(st, cfg, tg, t, src, url, deadline, extra, ident)
    if text is None:
        return False
    if not home and (cfg.get("digest") or {}).get("enabled", True):
        # другие области — не карточкой, а в ежедневную сводку
        queue_digest(st, cfg, t, src, url, deadline, key)
        st.setdefault("comm_sent", {})[key] = {"tid": ident, "title": short(t.get("title"), 300), "at": now_ts(),
                                              "mid": None, "digest": True, "final": True, "cat": tender_category(t, cfg)[0],
                                              "home": False, "url": url, "src": src,
                                              "end": deadline.isoformat() if deadline else None}
        crm_info_safe(st, cfg, key, t)
        return True
    mid = tg.send(text, vote_keyboard({}, url, cb_key(key)))
    if mid is None and not tg.dry:
        return None  # повторим в следующий раз
    st.setdefault("comm_sent", {})[key] = {"tid": ident, "title": short(t.get("title"), 300), "at": now_ts(),
                                          "company": short(((t.get("procuringEntity") or {}).get("name")), 150),
                                          "mid": mid, "cat": tender_category(t, cfg)[0], "home": home,
                                          "url": url, "src": src, "end": deadline.isoformat() if deadline else None}
    crm_info_safe(st, cfg, key, t)
    return True


def crm_info_safe(st, cfg, key, t):
    """Поля для CRM не должны мешать отправке: при ошибке их соберёт crm_enrich."""
    try:
        crm_info(st, cfg, st["comm_sent"][key], t)
    except Exception:
        log("CRM, поля:", traceback.format_exc()[-400:])


def smarttender_scan(st, cfg, tg):
    cc = st.setdefault("smarttender", {})
    seen = cc.setdefault("seen", {})
    today = int(now_ts() // 86400)
    found = pages = 0
    for page in range(1, 60):
        if out_of_time():
            break
        body = {"searchParam": {"Page": page, "TradeSegment": 1, "TenderMode": 1, "ParticipationStatus": 1,
                                "AddressSearchTypes": [1]}}
        data = json.loads(http("https://smarttender.biz/CommercialTrades/GetTenders/", data=body,
                               headers={"Content-Type": "application/json"}, timeout=40).decode("utf-8"))
        items = data.get("Tenders") or []
        pages += 1
        for x in items:
            key = "st" + str(x.get("Id"))
            if key in seen:
                continue
            if x.get("Number") and "st" + str(x.get("Number")) in st.get("comm_sent", {}):
                seen[key] = today  # уже пришёл из письма SmartTender (там ключ по номеру торгов)
                continue
            org = x.get("Organizer") or {}
            cls = x.get("Classification") or {}
            amount = ((x.get("InitialRate") or {}).get("Amount")) or None
            t = {"title": x.get("Subject"), "procurementMethodType": "commercial",
                 "value": {"amount": amount, "currency": "UAH"},
                 "procuringEntity": {"name": org.get("Title"), "address": {"region": (org.get("Address") or {}).get("RegionTitle")}},
                 "items": [{"description": x.get("Subject"), "classification": {"id": cls.get("Code") or ""}}]}
            end = None
            try:
                end = with_kyiv(datetime.fromisoformat((x.get("TenderingPeriod") or {}).get("DateEnd")))
            except Exception:
                pass
            url = f"https://smarttender.biz/komertsiyni-torgy/{x.get('Id')}/"
            extra = [f"📋 {esc((x.get('BiddingTypeInfo') or {}).get('Title') or '')}", "🆓 Участие бесплатное"]
            r = send_commercial(st, cfg, tg, key, t, "SmartTender", url, end, extra, f"SmartTender №{x.get('Number')}")
            if r is None:
                continue
            seen[key] = today
            found += bool(r)
        if len(items) < 20:
            break
        time.sleep(0.5)
    cc["seen"] = {k: d for k, d in seen.items() if today - d <= 90}
    log(f"SmartTender: страниц {pages}, найдено {found}")


def zakupivli_parse_list(html_text):
    out = []
    for chunk in html_text.split('<li class="zkb-list__row')[1:]:
        m_id = re.search(r"ID:\s*<span[^>]*>\s*(R-UA-[\w-]+)", chunk)
        m_t = re.search(r'class="zkb-list__heading[^"]*"\s+href="([^"]+)"[^>]*>(.*?)</a>', chunk, re.S)
        if not (m_id and m_t):
            continue
        m_c = re.search(r'zkb-company-bubble[^>]*aria-label="([^"]*)"', chunk)
        m_p = re.search(r"Прийом пропозицій</span>\s*<div>\s*(.*?)\s*</div>", chunk, re.S)
        m_v = re.search(r'zkb-list__price-value">\s*([^<]*?)\s*</p>', chunk)
        amount = None
        if m_v and re.search(r"\d", m_v.group(1)):
            try:
                amount = float(re.sub(r"[^\d,]", "", m_v.group(1)).replace(",", "."))
            except ValueError:
                pass
        end = None
        if m_p and "–" in m_p.group(1):
            end = parse_ua_date(m_p.group(1).split("–")[-1])
        out.append({"id": m_id.group(1).strip(), "url": html.unescape(m_t.group(1)),
                    "title": html.unescape(re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", m_t.group(2)))).strip(),
                    "company": html.unescape(m_c.group(1)) if m_c else "", "amount": amount, "end": end})
    return out


def doc_rank(name):
    """Порядок чтения документации: сначала ТЗ и спецификации (там мощность и адрес), служебные бумаги — в конце."""
    n = (name or "").lower()
    if re.search(r"\bтз\b|технічн|техзавдан|технич|специфікац|спецификац|опис\w* предмет|кошторис|смет|відомість обсяг|обсяг\w* робіт", n):
        return 0
    if re.search(r"конкурсн|тендерн\w* документац|оголошенн|запрошенн|проєкт|проект|рп\b|\bpd\b", n):
        return 1
    if re.search(r"кодекс|заява|гарантійн|кваліфікац|договір|договор|довіреніст|анкета|лист\b|форма цінов|згода|антикоруп|санкц", n):
        return 3
    return 2


def zakupivli_parse_detail(html_text):
    txt = re.sub(r"<[^>]+>", "\n", html_text)
    txt = html.unescape(re.sub(r"[ \t]+", " ", txt))
    lines = [l.strip() for l in txt.split("\n") if l.strip()]
    addr, cpvs, places, positions = "", [], [], []
    for i, l in enumerate(lines):
        nxt = lines[i + 1] if i + 1 < len(lines) else ""
        if l == "Код CPV:" and i >= 1:
            name = lines[i - 1]
            q = None
            for j in range(i + 1, min(i + 8, len(lines))):
                if lines[j] == "Кількість:" and j + 1 < len(lines):
                    q = _num(re.match(r"[\d\s.,]+", lines[j + 1]).group(0)) if re.match(r"[\d\s.,]+", lines[j + 1]) else None
                    break
            if not re.match(r"^(Назва|№|Кількість)", name):
                positions.append((name, q or 1))
        if l == "Адреса:" and not addr:
            addr = nxt
        elif l == "Код CPV:":
            m = re.match(r"(\d{8}-\d)", nxt)
            if m:
                cpvs.append(m.group(1))
        elif l == "Місце доставки:":
            places.append(nxt)
    names = {}
    for u, n in re.findall(r'href="(https://my\.zakupivli\.pro/api/files/[^"]+)"[^>]*>(.*?)</a>', html_text, re.S):
        n = html.unescape(re.sub(r"<[^>]+>", "", n)).strip()
        if n and n not in ("Перегляд", "Завантажити"):
            names.setdefault(u, n)
    docs = sorted(set(re.findall(r'href="(https://my\.zakupivli\.pro/api/files/[^"]+)"', html_text)),
                  key=lambda u: (doc_rank(names.get(u, "")), names.get(u, ""), u))
    return {"address": addr, "cpvs": cpvs, "places": places, "positions": positions,
            "text": "\n".join(lines), "docs": docs}


def zk_tender(r, d, cfg):
    """Тендер Zakupivli.Pro из строки списка r и страницы d. cfg=None — без проверки Одесской области."""
    region = " ".join([d["address"]] + d["places"])
    t = {"title": r["title"], "procurementMethodType": "commercial",
         "value": {"amount": r["amount"], "currency": "UAH"},
         "procuringEntity": {"name": r["company"], "address": {"region": short(d["address"], 120)}},
         "items": [{"description": r["title"], "classification": {"id": c},
                    "deliveryAddress": {"region": p}} for c, p in
                   zip(d["cpvs"] or [""], (d["places"] or [""]) * max(1, len(d["cpvs"])))],
         "_positions": d.get("positions") or [],
         "_texts": [("страница тендера", d.get("text") or "")], "_docs": d.get("docs") or []}
    if cfg and any(w in region.lower() for w in cfg["home_region_words"]):
        t["procuringEntity"]["address"]["region"] = short(region, 150)
    return t


def zakupivli_scan(st, cfg, tg):
    cc = st.setdefault("zakupivli", {})
    seen = cc.setdefault("seen", {})
    today = int(now_ts() // 86400)
    maxp = (cfg.get("commercial") or {}).get("zakupivli_max_pages", 12)
    found = pages = 0
    for page in range(1, maxp + 1):
        if out_of_time():
            break
        raw = http(f"https://zakupivli.pro/commercial/tenders?p={page}", headers={"Accept": "text/html"}, timeout=40).decode("utf-8", "replace")
        rows = zakupivli_parse_list(raw)
        pages += 1
        if not rows:
            if page == 1:
                raise RuntimeError("Zakupivli.Pro: список пуст — возможно, поменялась разметка сайта")
            break
        new = [r for r in rows if r["id"] not in seen]
        for r in new:
            pre = {"title": r["title"], "items": [], "procuringEntity": {}}
            if not text_hits(pre, cfg):
                seen[r["id"]] = today  # по названию не наше — детали не грузим
                continue
            if out_of_time():
                break
            try:
                d = zakupivli_parse_detail(http(r["url"], headers={"Accept": "text/html"}, timeout=40).decode("utf-8", "replace"))
                t = zk_tender(r, d, cfg)
            except Exception:
                if item_failed(st, "zk" + r["id"]):
                    seen[r["id"]] = today
                continue
            res = send_commercial(st, cfg, tg, "zk" + r["id"], t, "Zakupivli.Pro", r["url"], r["end"],
                                  ["🆓 Участие бесплатное"], r["id"])
            if res is None:
                continue
            seen[r["id"]] = today
            found += bool(res)
            time.sleep(0.5)
        if not new:
            break  # дошли до уже просмотренных
        time.sleep(0.5)
    cc["seen"] = {k: d for k, d in seen.items() if today - d <= 90}
    log(f"Zakupivli.Pro: страниц {pages}, найдено {found}")


def _walk_cpvs(obj, out):
    if isinstance(obj, dict):
        cpv = obj.get("cpv")
        if isinstance(cpv, dict) and cpv.get("code"):
            out.append((cpv["code"], cpv.get("description") or ""))
        for v in obj.values():
            _walk_cpvs(v, out)
    elif isinstance(obj, list):
        for v in obj:
            _walk_cpvs(v, out)
    return out


ETENDER_API = "https://biz-api.e-tender.ua/api/services/app/tender/"
ETENDER_AUTH = {"token": None, "err": ""}
CFG_LOGIN = {"on": False}  # из config.json: commercial.etender_login


def etender_login():
    """Вход учёткой Solaris на E-Tender (секреты ETENDER_LOGIN / ETENDER_PASSWORD) — только чтобы читать документы.
    Возвращает заголовок Authorization или {}. Пароль и токен в журнал не пишутся."""
    if ETENDER_AUTH["token"]:
        return {"Authorization": "Bearer " + ETENDER_AUTH["token"]}
    if ETENDER_AUTH["err"]:
        return {}
    if not CFG_LOGIN["on"]:
        ETENDER_AUTH["err"] = "вход выключен (commercial.etender_login: false)"
        return {}
    login, pw = os.environ.get("ETENDER_LOGIN", "").strip(), os.environ.get("ETENDER_PASSWORD", "")
    if not (login and pw):
        ETENDER_AUTH["err"] = "нет секретов ETENDER_LOGIN / ETENDER_PASSWORD"
        return {}
    try:
        body = {"userNameOrEmailAddress": login, "password": pw, "rememberClient": False}
        try:
            raw = http("https://biz-api.e-tender.ua/api/TokenAuth/Authenticate", data=body,
                       headers={"Abp.TenantId": os.environ.get("ETENDER_TENANT", "5")}, timeout=40, retries=1)
        except urllib.error.HTTPError as e:
            if e.code != 500:
                raise
            log("E-Tender: вход с арендатором — HTTP 500, пробую без него")
            raw = http("https://biz-api.e-tender.ua/api/TokenAuth/Authenticate", data=body, timeout=40, retries=1)
        r = json.loads(raw.decode("utf-8"))
        tok = ((r.get("result") or {}).get("accessToken")) or ""
        if not tok:
            raise RuntimeError(((r.get("error") or {}).get("message")) or "нет accessToken")
        ETENDER_AUTH["token"] = tok
        return {"Authorization": "Bearer " + tok}
    except urllib.error.HTTPError as e:
        try:
            msg = (json.loads(e.read().decode("utf-8", "replace")).get("error") or {}).get("message") or ""
        except Exception:
            msg = ""
        ETENDER_AUTH["err"] = f"HTTP {e.code} {msg}".strip()
    except Exception as e:
        ETENDER_AUTH["err"] = f"{type(e).__name__}: {str(e)[:120]}"
    log("E-Tender: вход не удался —", ETENDER_AUTH["err"])
    return {}


def etender_get(tid):
    """Карточка тендера E-Tender; с учёткой Solaris, если она есть (тогда видны документы для участников)."""
    hdr = etender_login()
    try:
        return (json.loads(http(ETENDER_API + "GetTender", data={"id": tid}, headers=hdr, timeout=40).decode("utf-8")).get("result")) or {}
    except urllib.error.HTTPError as e:
        if hdr and e.code in (401, 403):
            ETENDER_AUTH["token"], ETENDER_AUTH["err"] = None, f"токен не принят ({e.code})"
            return (json.loads(http(ETENDER_API + "GetTender", data={"id": tid}, timeout=40).decode("utf-8")).get("result")) or {}
        raise


def _walk_doc_urls(obj, out):
    """Ссылки на файлы в документах E-Tender (если площадка их открыла)."""
    if isinstance(obj, dict):
        for k, v in obj.items():
            if isinstance(v, str) and v.startswith("http") and re.search(r"(?i)url|link|path|file", k):
                out.append(v)
            else:
                _walk_doc_urls(v, out)
    elif isinstance(obj, list):
        for v in obj:
            _walk_doc_urls(v, out)
    return out


def et_street(a):
    """«ВУЛИЦЯ МЕЖИГІРСЬКА, будинок 87 Б» → «вул. Межигірська, 87 Б»."""
    a = re.sub(r"\s+", " ", str(a or "")).strip()
    if not a:
        return ""
    if a.isupper() or re.search(r"[А-ЯІЇЄҐ]{4,}", a):
        a = " ".join(w.capitalize() if re.search(r"[А-ЯІЇЄҐ]{2,}", w) else w for w in a.split(" "))
    for k, v in (("вулиця", "вул."), ("проспект", "просп."), ("провулок", "пров."), ("бульвар", "бульв."),
                 ("площа", "пл."), ("будинок", ""), ("буд.", ""), ("офіс", "оф."), ("квартира", "кв.")):
        a = re.sub(r"(?i)\b" + re.escape(k) + r"(?=\s|$)", v, a)
    return re.sub(r"\s+,", ",", re.sub(r"\s{2,}", " ", a)).strip(" ,")


def et_tender(x, d):
    """Тендер E-Tender из строки списка x и карточки d (GetTender)."""
    cpvs = _walk_cpvs(d.get("lots") or [], [])
    region = ", ".join(filter(None, [et_street(d.get("addressStr")), d.get("cityTitle"), d.get("regionTitle")]))
    amount = x.get("publicBudget") or None
    t = {"title": x.get("title"), "description": d.get("description"), "procurementMethodType": "commercial",
         "value": {"amount": amount, "currency": x.get("publicBudgetCurrencyCode") or "UAH"},
         "procuringEntity": {"name": x.get("organizationFullName"), "address": {"region": region}},
         "items": [{"description": x.get("title"), "classification": {"id": c}} for c, _ in (cpvs or [("", "")])],
         "_positions": [((i.get("description") or i.get("title") or "").strip(), _num(i.get("quantity")) or 1)
                        for lot in d.get("lots") or [] for i in lot.get("items") or []
                        if (i.get("description") or i.get("title"))]}
    t["_texts"] = [("условия поставки", " ".join(filter(None, [str(lot.get("incotermsDescription") or "")
                                                               for lot in d.get("lots") or []])))]
    t["_docs"] = _walk_doc_urls([d.get("documents"), [lot.get("documents") for lot in d.get("lots") or []]], [])
    return t


def etender_scan(st, cfg, tg):
    cc = st.setdefault("etender", {})
    seen = cc.setdefault("seen", {})
    today = int(now_ts() // 86400)
    maxp = (cfg.get("commercial") or {}).get("etender_max_pages", 6)
    found = pages = 0
    for page in range(1, maxp + 1):
        if out_of_time():
            break
        body = {"page": page, "pageSize": 50, "orderColumn": "", "orderDirection": "desc", "tenderGroup": 0,
                "searchFilter": {"searchIdentifier": None, "statuses": [], "procType": [0, 1, 2, 4, 7],
                                 "isConditionalAgreement": False, "searchFilterCpvs": None, "edrpouOfCustomers": [],
                                 "publishDateTimeFrom": None, "publishDateTimeTo": None, "tenderPeriodEndFrom": None,
                                 "tenderPeriodEndTo": None, "tenderAuctionPeriodFrom": None, "tenderAuctionPeriodTo": None}}
        data = json.loads(http(ETENDER_API + "GetTenders", data=body, timeout=40).decode("utf-8"))
        items = ((data.get("result") or {}).get("tender")) or []
        pages += 1
        if not items:
            if page == 1:
                raise RuntimeError("E-Tender: пустой список — возможно, поменялся формат")
            break
        new = [x for x in items if x.get("id") not in seen]
        for x in new:
            tid = x["id"]
            end = parse_dt(x.get("tenderEndDate"))
            if x.get("isClosed") or (end and end < datetime.now(timezone.utc)):
                seen[tid] = today
                continue
            if not text_hits({"title": x.get("title"), "items": [], "procuringEntity": {}}, cfg):
                seen[tid] = today
                continue
            if out_of_time():
                break
            try:
                d = etender_get(tid)
                t = et_tender(x, d)
            except Exception:
                if item_failed(st, "et" + tid):
                    seen[tid] = today
                continue
            url = f"https://biz.e-tender.ua/v2/tender-details/info?id={tid}"
            res = send_commercial(st, cfg, tg, "et" + tid, t, "E-Tender", url, end,
                                  ["🆓 Участие бесплатное" if not x.get("isPaidParticipation") else "💳 Участие платное"],
                                  x.get("number") or tid)
            if res is None:
                continue
            seen[tid] = today
            found += bool(res)
            time.sleep(0.5)
        if not new:
            break
        time.sleep(0.5)
    cc["seen"] = {k: d for k, d in seen.items() if today - d <= 90}
    log(f"E-Tender: страниц {pages}, найдено {found}")


def contracts_finder_scan(st, cfg, tg):
    """Contracts Finder (официальный реестр Великобритании): закупки донорских программ для Украины
    (например, PFRU2 через Chemonics). Открытый OCDS API."""
    cc = st.setdefault("contracts_finder", {})
    seen = cc.setdefault("seen", {})
    today = int(now_ts() // 86400)
    since = cc.get("since") or (datetime.now(timezone.utc) - timedelta(days=30)).strftime("%Y-%m-%dT%H:%M:%S")
    url = ("https://www.contractsfinder.service.gov.uk/Published/Notices/OCDS/Search?"
           + urllib.parse.urlencode({"publishedFrom": since, "stages": "tender", "limit": 100, "keyword": "Ukraine"}))
    started = datetime.now(timezone.utc) - timedelta(hours=2)
    found = pages = 0
    complete = True  # «since» двигаем, только если все страницы разобраны и ничего не отложено
    while url:
        if pages >= 10 or out_of_time():
            complete = False
            break
        data = http_json(url, timeout=60)
        pages += 1
        for rel in data.get("releases") or []:
            ocid = rel.get("ocid") or rel.get("id")
            if not ocid or ocid in seen:
                continue
            try:
                res = _cf_release(st, cfg, tg, rel, ocid)
            except Exception:
                res = False if item_failed(st, "cf" + ocid) else None
            if res is None:
                complete = False
                continue
            seen[ocid] = today
            found += bool(res)
        url = ((data.get("links") or {}).get("next"))
        time.sleep(1)
    if complete:
        cc["since"] = started.strftime("%Y-%m-%dT%H:%M:%S")
    cc["seen"] = {k: d for k, d in seen.items() if today - d <= 120}
    log(f"Contracts Finder: страниц {pages}, найдено {found}" + ("" if complete else " (продолжим в следующий раз)"))


def _cf_release(st, cfg, tg, rel, ocid):
    """Одна закупка Contracts Finder: True/False как у send_commercial, None — повторить."""
    tdr = rel.get("tender") or {}
    blob = json.dumps(tdr, ensure_ascii=False)
    if not re.search(r"ukrain|україн", blob, re.I):
        return False
    end = parse_dt((tdr.get("tenderPeriod") or {}).get("endDate"))
    amount = (tdr.get("value") or {}).get("amount")
    cur = (tdr.get("value") or {}).get("currency") or "GBP"
    items = [{"description": i.get("description") or tdr.get("title"),
              "classification": {"id": ((i.get("classification") or {}).get("id") or "")
                                 if re.match(r"\d{8}", str((i.get("classification") or {}).get("id") or "")) else ""}}
             for i in (tdr.get("items") or [])] or [{"description": tdr.get("title"), "classification": {"id": ""}}]
    region = "Україна"
    m = re.search(r"(Odesa|Odessa|Одес\w*)[^\"]{0,40}", blob, re.I)
    if m:
        region = "Одеська область (" + m.group(0)[:40] + ")"
    t = {"title": tdr.get("title"), "description": short(tdr.get("description"), 1500), "procurementMethodType": "commercial",
         "value": {"amount": amount if (amount or 0) > 1 else None, "currency": cur},
         "procuringEntity": {"name": (rel.get("buyer") or {}).get("name"), "address": {"region": region}},
         "items": items}
    nid = ocid.split("-", 2)[-1] if ocid.startswith("ocds-") else ocid
    link = f"https://www.contractsfinder.service.gov.uk/Notice/{nid}"
    return send_commercial(st, cfg, tg, "cf" + nid.replace("-", ""), t, "Contracts Finder (донорская программа)", link, end,
                           ["🌍 Закупка донорской программы для Украины; документация обычно на английском"], ocid)


UNDP_HINT = re.compile(r"solar|photovolt|\bpv\b|inverter|batter|energy|power|electric|generat|\bups\b|storage|"
                       r"сонячн|енерг|живлен|акумулятор|інвертор", re.I)


def _undp_cells(block):
    cells = {}
    for m in re.finditer(r'vacanciesTable__cell__label">\s*(.*?)\s*</div>\s*<span>(.*?)</span>', block, re.S):
        val = re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", m.group(2)))).strip()
        cells[m.group(1).strip().lower()] = val
    return cells


def _undp_deadline(s):
    """'15-Dec-26 10:00 AM (New York time)' -> UTC (летом в Нью-Йорке UTC-4, зимой UTC-5)."""
    m = re.match(r"(\d{1,2}-[A-Za-z]{3}-\d{2})\s+(\d{1,2}:\d{2}\s*[AP]M)", s or "")
    if not m:
        return None
    try:
        dt = datetime.strptime(m.group(1) + " " + m.group(2).replace(" ", ""), "%d-%b-%y %I:%M%p")
    except ValueError:
        return None
    return dt.replace(tzinfo=NEW_YORK).astimezone(timezone.utc)


def undp_scan(st, cfg, tg):
    """UNDP Україна: публичная страница всех объявлений ПРООН (procurement-notices.undp.org).
    В списке — только название; для похожих на энергетику берём описание со страницы тендера."""
    cc = st.setdefault("undp", {})
    seen = cc.setdefault("seen", {})
    today = int(now_ts() // 86400)
    base = "https://procurement-notices.undp.org/"
    page = http(base + "search.cfm", headers={"Accept": "text/html"}, timeout=90).decode("utf-8", "replace")
    found = total = 0
    for m in re.finditer(r'<a href="view_negotiation\.cfm\?nego_id=(\d+)"[^>]*vacanciesTableLink[^>]*>(.*?)</a>', page, re.S):
        nid, block = m.group(1), m.group(2)
        if nid in seen:
            continue
        if out_of_time():
            break
        try:
            res = _undp_item(st, cfg, tg, base, nid, block)
        except Exception:
            res = False if item_failed(st, "un" + nid) else None
        if res == "other":
            continue  # не Украина
        total += 1
        if res is None:
            continue
        seen[nid] = today
        found += bool(res)
        if res:
            time.sleep(1)
    cc["seen"] = {k: v for k, v in seen.items() if today - v <= 120}
    log(f"UNDP: новых по Украине {total}, найдено {found}")


def _undp_item(st, cfg, tg, base, nid, block):
    """Одно объявление UNDP: "other" — не Украина, иначе как send_commercial."""
    c = _undp_cells(block)
    if "UKR" not in (c.get("undp office/country") or "").upper():
        return "other"
    title = c.get("title") or ""
    if not UNDP_HINT.search(title):
        return False
    end = _undp_deadline(c.get("deadline"))
    if end and end < datetime.now(timezone.utc):
        return False
    url = base + "view_negotiation.cfm?nego_id=" + nid
    desc = ""
    try:
        d = http(url, headers={"Accept": "text/html"}, timeout=60).decode("utf-8", "replace")
        i = d.find("Introduction")
        if i >= 0:
            desc = re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", d[i:i + 6000]))).strip()
    except Exception:
        pass
    region = "Україна"
    mo = re.search(r"Odesa|Odessa|Одес\w*", title + " " + desc, re.I)
    if mo:
        region = "Одеська область"
    t = {"title": title, "description": short(desc, 1500), "procurementMethodType": "commercial",
         "value": {"amount": None, "currency": "USD"},
         "procuringEntity": {"name": "ПРООН (UNDP) в Україні", "address": {"region": region}},
         "items": [{"description": title, "classification": {"id": ""}}]}
    return send_commercial(st, cfg, tg, "un" + nid, t, "UNDP Україна (донорская программа)", url, end,
                           ["🌍 Тендер ПРООН; подача через портал UNDP Quantum (регистрация бесплатная), документация на английском",
                            f"📋 {esc(c.get('process') or '')}"], c.get("ref no") or nid)


# ---------------------------------------------------------------- итоги коммерческих и донорских тендеров

def _award_reply(st, tg, v, lines):
    """Ответ на карточку тендера и пометка, что итог отправлен."""
    btn = [[{"text": "Открыть на площадке", "url": v["url"]}]] if v.get("url") else None
    tg.send("\n".join(lines), btn, reply_to=v.get("mid"))
    v["final"] = True


def _etender_result(st, cfg, tg, key, v):
    tid = key[2:]
    d = etender_get(tid)
    title = esc(v.get("title"))
    wins = []
    for lot in d.get("lots") or []:
        for a in lot.get("awards") or []:
            if a.get("status") == 7 and a.get("orgName"):
                cur = (((a.get("value") or {}).get("currency")) or {}).get("code") or "UAH"
                wins.append((a["orgName"], a.get("amount"), cur))
    nbids = len([b for b in d.get("bids") or [] if not b.get("isDeleted")])
    if wins:
        lines = [f"🏆 <b>Итоги</b>: {title}"]
        lines += [f"Победитель: {esc(short(n, 120))} — {fmt_money(a, c) if a else 'цена не указана'}" for n, a, c in wins[:3]]
        if nbids:
            lines.append(f"Участников: {nbids}")
        _award_reply(st, tg, v, lines)
        n, a, c = wins[0]
        v["award"] = {"name": short(n, 80), "amount": to_uah(sum(x[1] or 0 for x in wins) or None, c), "exp": None,
                      "bids": nbids, "at": now_ts()}
        return
    days = (datetime.now(timezone.utc) - parse_dt(v["end"])).days
    if d.get("isClosed") and days > 3 and not nbids:
        v["final"] = True  # итоги закрыты — смотреть нечего
    elif days > 30:
        _award_reply(st, tg, v, [f"ℹ️ {title}: победитель на E-Tender так и не опубликован (заказчик мог скрыть итоги)."])


ZK_STATUS = {"Відмінена": "❌ <b>Закупка отменена</b>", "Скасована": "❌ <b>Закупка отменена</b>",
             "Не відбулася": "⚪ <b>Закупка не состоялась</b>", "Неуспішна": "⚪ <b>Закупка не состоялась</b>",
             "Завершена": "✅ <b>Закупка завершена</b>"}


def _zakupivli_result(st, cfg, tg, key, v):
    page = http(v["url"], headers={"Accept": "text/html"}, timeout=40).decode("utf-8", "replace")
    txt = html.unescape(re.sub(r"<[^>]+>", " ", re.sub(r"<(script|style)[^>]*>.*?</\1>", " ", page, flags=re.S)))
    m = re.search(r"Очікувана вартість.{0,80}?(Відмінена|Скасована|Не відбулася|Неуспішна|Завершена)", re.sub(r"\s+", " ", txt))
    if not m:
        if (datetime.now(timezone.utc) - parse_dt(v["end"])).days > 30:
            v["final"] = True
        return
    lines = [f"{ZK_STATUS[m.group(1)]}: {esc(v.get('title'))}"]
    if m.group(1) == "Завершена":
        lines.append("Победителя и цену Zakupivli.Pro публично не показывает — узнать можно только у заказчика.")
    v["result"] = m.group(1)
    _award_reply(st, tg, v, lines)


def comm_results(st, cfg, tg):
    """Раз в час: итоги по присланным коммерческим тендерам, у которых прошёл срок подачи."""
    now = datetime.now(timezone.utc)
    done = 0
    for key, v in list(st.get("comm_sent", {}).items()):
        if v.get("final") or not v.get("end") or not key.startswith(("et", "zk")):
            continue
        end = parse_dt(v["end"])
        if not end or end > now:
            continue
        if (now - end).days > 45:
            v["final"] = True
            continue
        try:
            (_etender_result if key.startswith("et") else _zakupivli_result)(st, cfg, tg, key, v)
        except Exception:
            log("Итоги", key, traceback.format_exc()[-300:])
        done += 1
        if done >= 30:
            break
        time.sleep(0.5)
    log(f"Итоги коммерческих: проверено {done}")


def _market_add(st, cfg, tg, key, src, title, desc, name, amount, cur, url, ref=""):
    """Итог донорского тендера в Украине по нашей теме — в копилку для сводки; если карточку присылали — ответом на неё."""
    ma = st.setdefault("market_awards", {})
    if key in ma:
        return False
    t = {"title": title, "description": desc, "items": [], "procuringEntity": {}}
    if not text_hits(t, cfg) or any(re.search(w, title or "", re.I) for w in cfg["exclude_words"]):
        return False
    home = bool(re.search(r"odes|одес", (title or "") + " " + (desc or ""), re.I))
    ma[key] = {"src": src, "title": short(title, 120), "name": short(name, 80), "amount": to_uah(amount, cur),
               "at": now_ts(), "url": url, "home": home}
    for k, v in st.get("comm_sent", {}).items():
        if not v.get("final") and ref and ref in (v.get("tid") or ""):
            _award_reply(st, tg, v, [f"🏆 <b>Итоги</b>: {esc(v.get('title'))}",
                                     f"Победитель: {esc(short(name, 120))} — {fmt_money(amount, cur) if amount else 'цена не указана'}"])
            v["award"] = {"name": short(name, 80), "amount": to_uah(amount, cur), "exp": None, "at": now_ts()}
            ma[key]["linked"] = True  # уже учтён в карточке, в сводке не дублируем
    return True


def undp_awards(st, cfg, tg):
    """Итоги тендеров ПРООН в Украине (страница Contract Awards)."""
    page = http("https://procurement-notices.undp.org/view_awards.cfm", headers={"Accept": "text/html"}, timeout=90).decode("utf-8", "replace")
    added = 0
    for block in page.split('<div class="contractsTable__row">')[1:]:
        block = block[:6000]
        if "UKRAINE" not in block.upper():
            continue
        def field(name):
            m = re.search(r'contractsTable__category__title">\s*' + name + r'[^<]*</span>(.*?)</div>', block, re.S | re.I)
            return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", m.group(1)))).strip() if m else ""
        m = re.search(r"<h3>(.*?)</h3>", block, re.S)
        title = re.sub(r"\s+", " ", html.unescape(m.group(1))).strip() if m else ""
        ref = field("Contract Reference Number")
        name = field("Name of Contractor")
        am = re.search(r"\$\s*([\d,]+(?:\.\d+)?)", field("Contract Amount"))
        amount = float(am.group(1).replace(",", "")) if am else None
        key = "undp:" + hashlib.md5((ref + title).encode()).hexdigest()[:12]
        uref = (re.search(r"UNDP-UKR-\d+", ref + " " + title) or [None])[0] or ""
        added += _market_add(st, cfg, tg, key, "UNDP", title, field("Description of Contract"), name, amount, "USD",
                             "https://procurement-notices.undp.org/view_awards.cfm", uref)
    log(f"UNDP итоги: новых по теме {added}")


def contracts_finder_awards(st, cfg, tg):
    """Итоги донорских закупок для Украины в Contracts Finder."""
    cc = st.setdefault("contracts_finder", {})
    since = cc.get("aw_since") or (datetime.now(timezone.utc) - timedelta(days=90)).strftime("%Y-%m-%dT%H:%M:%S")
    url = ("https://www.contractsfinder.service.gov.uk/Published/Notices/OCDS/Search?"
           + urllib.parse.urlencode({"publishedFrom": since, "stages": "award", "limit": 100, "keyword": "Ukraine"}))
    started = datetime.now(timezone.utc) - timedelta(hours=2)
    added = pages = 0
    while url and pages < 10:
        data = http_json(url, timeout=60)
        pages += 1
        for rel in data.get("releases") or []:
            tdr = rel.get("tender") or {}
            blob = json.dumps(rel, ensure_ascii=False)
            if not re.search(r"ukrain|україн", blob, re.I):
                continue
            for a in rel.get("awards") or []:
                sup = "; ".join(x.get("name") or "" for x in a.get("suppliers") or [])
                v = a.get("value") or {}
                added += _market_add(st, cfg, tg, "cf:" + (rel.get("ocid") or "") + ":" + str(a.get("id")), "Contracts Finder",
                                     tdr.get("title"), tdr.get("description"), sup, v.get("amount"), v.get("currency") or "GBP",
                                     "https://www.contractsfinder.service.gov.uk/Notice/" + (rel.get("ocid") or "").split("-", 2)[-1],
                                     rel.get("ocid") or "")
        url = (data.get("links") or {}).get("next")
        time.sleep(1)
    cc["aw_since"] = started.strftime("%Y-%m-%dT%H:%M:%S")
    log(f"Contracts Finder итоги: страниц {pages}, новых по теме {added}")


def commercial_scan(st, cfg, tg):
    cc = cfg.get("commercial") or {}
    com = st.setdefault("commercial", {})
    if now_ts() - com.get("last", 0) < cc.get("interval_min", 60) * 60:
        return
    com["last"] = now_ts()
    if (cfg.get("pricing") or {}).get("enabled") and os.environ.get("PRICE_SHEET_URL"):
        if load_prices(cfg) is None:
            alert_once(st, tg, "prices", f"⚠️ Прайс Viber не загрузился ({esc(PRICES['err'])}). "
                       "Поставка приходит без проверки прибыли — проверьте, открыта ли таблица по ссылке.", 24)
    names = {"smarttender": "SmartTender", "zakupivli": "Zakupivli.Pro", "etender": "E-Tender",
             "contracts_finder": "Contracts Finder", "undp": "UNDP Україна", "results": "Итоги тендеров",
             "undp_awards": "UNDP (итоги)", "cf_awards": "Contracts Finder (итоги)"}
    for name, fn in (("smarttender", smarttender_scan), ("zakupivli", zakupivli_scan), ("etender", etender_scan),
                     ("contracts_finder", contracts_finder_scan), ("undp", undp_scan), ("results", comm_results),
                     ("undp_awards", undp_awards), ("cf_awards", contracts_finder_awards)):
        if not cc.get(name):
            continue
        s = st.setdefault(name, {})
        quiet = name in ("results", "undp_awards", "cf_awards")  # итоги — второстепенно, в группу не пишем
        try:
            fn(st, cfg, tg)
            if s.get("fails", 0) >= 3 and not quiet:
                tg.send(f"✅ {names[name]} снова работает — тендеры загружаются.")
            s["fails"] = 0
        except Exception as e:
            s["fails"] = s.get("fails", 0) + 1
            log(name, traceback.format_exc())
            # Предупреждаем один раз за сбой (на 3-й неудаче подряд), без ежедневных повторов;
            # когда площадка заработает — одно сообщение «✅ снова работает».
            if s["fails"] == 3 and not quiet:
                code = re.search(r"HTTP Error (\d{3})", str(e))
                why = (f"сайт площадки не отвечает (ошибка {code.group(1)} на их стороне)" if code and code.group(1).startswith("5")
                       else esc(str(e)[:150]))
                alert_once(st, tg, name + "-down", f"⚠️ {names[name]}: тендеры не загружаются {s['fails']} {plural(s['fails'], 'раз', 'раза', 'раз')} подряд — {why}. "
                           "Остальные площадки работают; бот сам напишет, когда сайт заработает.", 0)


# ---------------------------------------------------------------- тендеры из почтовых рассылок (Gmail)

def _decode_header(v):
    out = []
    for part, enc in email.header.decode_header(v or ""):
        if isinstance(part, bytes):
            out.append(part.decode(enc or "utf-8", "replace"))
        else:
            out.append(part)
    return "".join(out)


def _mail_text(msg):
    """Текст письма: text/plain, иначе text/html без тегов. Плюс все ссылки из html."""
    plain, htmls = [], []
    for part in msg.walk():
        ctype = part.get_content_type()
        if part.get_content_maintype() == "multipart" or part.get("Content-Disposition", "").startswith("attachment"):
            continue
        try:
            payload = part.get_payload(decode=True) or b""
            text = payload.decode(part.get_content_charset() or "utf-8", "replace")
        except Exception:
            continue
        if ctype == "text/plain":
            plain.append(text)
        elif ctype == "text/html":
            htmls.append(text)
    links = []
    for h in htmls:
        for m in re.finditer(r'<a[^>]+href="(https?://[^"]+)"[^>]*>(.*?)</a>', h, re.S | re.I):
            label = re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", m.group(2)))).strip()
            links.append((html.unescape(m.group(1)), label))
    if plain:
        text = "\n".join(plain)
    else:
        text = "\n".join(re.sub(r"<[^>]+>", "\n", re.sub(r"(?is)<(script|style).*?</\1>", "", h)) for h in htmls)
        text = html.unescape(text)
    lines = [re.sub(r"[ \t ]+", " ", l).strip() for l in text.split("\n")]
    text = "\n".join(l for l in lines if l)
    if not links:
        links = [(u, "") for u in re.findall(r"https?://[^\s<>\")]+", text)]
    return text, links


def _st_real_url(u):
    """click.smarttender.biz/sl?u=<настоящий адрес> → настоящий адрес."""
    try:
        q = urllib.parse.parse_qs(urllib.parse.urlparse(u).query)
        if q.get("u"):
            return q["u"][0]
    except Exception:
        pass
    return u


def _st_dt(s):
    m = re.search(r"(\d{2})\.(\d{2})\.(\d{4})\s+(\d{1,2}):(\d{2})", s or "")
    if not m:
        return None
    d, mo, y, h, mi = map(int, m.groups())
    return datetime(y, mo, d, h, mi, tzinfo=KYIV).astimezone(timezone.utc)  # летом Киев UTC+3


def smarttender_mail(subject, text, links):
    """Письма SmartTender. Возвращает список тендеров
    [{"num", "gov", "t", "url", "end", "extra"}]; [] — служебное письмо (регистрация и т.п.)."""
    flat = re.sub(r"[*|]+", " ", text)
    flat = re.sub(r"<!\[endif\]", " ", flat)
    out = []
    # 1) ежедневная подборка: «Закупівля № 34101481 [ ссылка ] Замовник: … Предмет закупівлі: … Бюджет: …»
    blocks = re.split(r"(?=Закупівля\s*№\s*\d+)", flat)
    for b in blocks[1:]:
        num = re.match(r"Закупівля\s*№\s*(\d+)", b).group(1)
        m = re.search(r"\[\s*(https?://\S+)\s*\]", b)
        url = _st_real_url(m.group(1)) if m else ""
        org = re.search(r"Замовник:\s*(.+?)\s*\(", b, re.S)
        reg = re.search(r"Місто:.*?,\s*([^,()]*област[ьі]|м\.\s*Київ|Київ)\s*\)", b, re.S)
        subj = re.search(r"Предмет закупівлі:\s*(.+?)(?:\[|Тип закупівлі)", b, re.S)
        typ = re.search(r"Тип закупівлі:\s*([^\n]+)", b)
        bud = re.search(r"Бюджет:\s*([\d\s]+,\d{2})\s*грн", b)
        title = re.sub(r"\s+", " ", subj.group(1)).strip(" «»\"") if subj else ""
        amount = float(re.sub(r"\s", "", bud.group(1)).replace(",", ".")) if bud else None
        gov = "publichni-zakupivli" in url or "prozorro" in url or bool(re.search(r"публічн|prozorro", subject, re.I))
        t = {"title": title, "description": "", "procurementMethodType": "commercial",
             "value": {"amount": amount, "currency": "UAH"},
             "procuringEntity": {"name": re.sub(r"\s+", " ", org.group(1)).strip() if org else "",
                                 "address": {"region": reg.group(1).strip() if reg else ""}},
             "items": [{"description": title, "classification": {"id": ""}}]}
        out.append({"num": num, "gov": gov, "t": t, "url": url, "end": _st_dt((re.search(r"Закінчення прийому пропозицій:\s*([^\n]+)", b) or [""])[0]),
                    "extra": [f"📋 {esc(typ.group(1).strip())}"] if typ else []})
    if out:
        return out
    # 2) отдельное письмо о коммерческом тендере: «[ОРГАНИЗАТОР] Тендер №34101969 "Название" Запит на комерційну пропозицію»
    m = re.search(r"Тендер\s*№\s*(\d+)\s*\"(.+?)\"", subject)
    if not m:
        return []
    num, title = m.group(1), m.group(2)
    org = re.match(r"\[(.+?)\]", subject)
    addr = re.search(r"Адреса:\s*([^\n]+?)(?:\s+МФО|\n|$)", flat)
    # одна строка таблицы: «1 Название 24 штуки». Только в пределах строки, и «650 Вт» в конце названия — не количество
    lots = re.findall(r"^[ \t]*\d+[ \t]+(.+?)[ \t]+(\d+[ \t]*(?:штук\w*|шт\.?|компл\w*|послуг\w*|(?!Вт\b|W\b|В\b|V\b|кВт)\w+)?)[ \t]*$", flat, re.M)
    if not lots:
        # таблица лотов разбита по строкам («1» / «Название» / «24 штуки») — склеиваем часть после «К-сть»
        seg = re.search(r"К-?сть(.+?)(?:Подати комерційну|Перейти до тендеру|Організатор:|$)", flat, re.S)
        if seg:
            one = re.sub(r"\s+", " ", seg.group(1))
            lots = re.findall(r"(?:^|\s)\d{1,3}\s+(.+?)\s+(\d+(?:[.,]\d+)?\s*(?:штук\w*|шт\.?|компл\w*|послуг\w*|од\.?|пар\w*))(?=\s|$)", one)
    lots = [(a.strip(), b.strip()) for a, b in lots if len(a) > 5 and re.search(r"[A-Za-zА-Яа-яІіЇїЄє]{3}", a)][:10]
    positions = [(a, _num(re.match(r"\d+", q).group(0)) if re.match(r"\d+", q) else 1) for a, q in lots]
    # все позиции — оборудование «N штук» → это поставка (монтаж Solaris интересен, чистая поставка — нет)
    goods = bool(lots) and all(re.match(r"\d+\s*(штук|шт)", q) for _, q in lots)
    lots = [f"{a} — {q}" for a, q in lots]
    end = _st_dt((re.search(r"по\s+(\d{2}\.\d{2}\.\d{4}\s+\d{1,2}:\d{2})", flat) or [""])[0])
    url = next((_st_real_url(u) for u, l in links if "Перейти до тендеру" in (l or "")), "")
    region = ""
    if addr:
        a = addr.group(1)
        mm = re.search(r"([А-ЯІЇЄҐ][\w'’-]+ська область|Одес\w*|Київ)", a)
        region = mm.group(1) if mm else a
    t = {"title": title, "description": "\n".join(lots), "procurementMethodType": "commercial", "value": {},
         "mainProcurementCategory": "goods" if goods else None, "_pieces": goods, "_positions": positions,
         "procuringEntity": {"name": org.group(1) if org else "", "address": {"region": region}},
         "items": [{"description": l, "classification": {"id": ""}} for l in lots] or [{"description": title, "classification": {"id": ""}}]}
    extra = []
    if "безкоштовна" in flat:
        extra.append("🆓 Участие бесплатное")
    if lots:
        extra.append("📦 " + esc("; ".join(lots[:5])))
    return [{"num": num, "gov": False, "t": t, "url": url, "end": end, "extra": extra}]


def mail_items(subject, text, links, cfg):
    """Делит письмо-рассылку на тендеры. Если в письме есть ссылки с названиями — каждая такая
    ссылка считается тендером, а его описанием — строки до следующей ссылки. Иначе — по строкам
    со словами из фильтра. Возвращает [(заголовок, фрагмент, ссылка)]."""
    lines = text.split("\n")
    def is_hit(s):
        return bool(text_hits({"title": s, "items": [], "procuringEntity": {}}, cfg))
    labeled = [(u, l) for u, l in links if len(l) >= 12]
    items = []
    if labeled:
        pos = []
        for u, l in labeled:
            idx = next((i for i, line in enumerate(lines) if l[:40] in line), None)
            pos.append((idx, u, l))
        starts = sorted(p for p, _, _ in pos if p is not None)
        for idx, u, l in pos:
            if not is_hit(l):
                continue
            if idx is None:
                items.append((l, l, u))
                continue
            nxt = next((p for p in starts if p > idx), len(lines))
            items.append((l, "\n".join(lines[idx: min(nxt, idx + 5)]), u))
    else:
        hits = [i for i, line in enumerate(lines) if is_hit(line)]
        for n, i in enumerate(hits):
            end = min(hits[n + 1] if n + 1 < len(hits) else len(lines), i + 4)
            items.append((lines[i], "\n".join(lines[i:end]), ""))
    if not items and is_hit(subject):
        items.append((subject, "\n".join(lines[:6]), ""))
    return items


def _mail_one(st, cfg, tg, raw):
    """Одно письмо. "ok" — разобрано целиком, "retry" — повторить при следующей проверке."""
    sent = 0
    msg = email.message_from_bytes(raw)
    subject = _decode_header(msg.get("Subject"))
    sender = email.utils.parseaddr(msg.get("From") or "")[1]
    domain = sender.split("@")[-1].lower()
    text, links = _mail_text(msg)
    if "smarttender" in domain:
        retry = False
        for it in smarttender_mail(subject, text, links):
            key = "st" + it["num"]
            if it["gov"] or key in st.get("comm_sent", {}):
                continue  # госзакупки Prozorro не присылаем
            if any(r.get("tid") == f"SmartTender №{it['num']}" for r in st.get("comm_sent", {}).values()):
                continue  # уже пришёл с сайта SmartTender (там ключ по Id)
            url = it["url"] or "https://mail.google.com/mail/u/0/#search/" + urllib.parse.quote(f'subject:"{subject[:60]}"')
            res = send_commercial(st, cfg, tg, key, it["t"], "SmartTender", url, it["end"], it["extra"], "№" + it["num"])
            if res is None:
                retry = True
                break
            sent += bool(res)
        return ("retry" if retry else "ok"), sent
    for title, frag, link in mail_items(subject, text, links, cfg)[:8]:
        t = {"title": title, "description": frag, "procurementMethodType": "commercial", "value": {},
             "procuringEntity": {"name": "", "address": {"region": "одес" if re.search(r"одес|odes", frag, re.I) else ""}},
             "items": [{"description": title, "classification": {"id": ""}}]}
        key = "ml" + hashlib.sha1((title + domain).encode()).hexdigest()[:20]
        if key in st.get("comm_sent", {}):
            continue
        ok, reasons, home, uah, why = match_commercial(t, cfg)
        if not ok:
            continue
        cat, main = tender_category(t, cfg)
        place = find_place([("письмо", frag)])[0]
        if place and not home and any(w in place.lower() for w in cfg["home_region_words"]):
            home = True
        lines = [f"📧 <b>Тендер из рассылки</b> · {esc(domain)}",
                 f"{'🔥 ' if main and home else ''}<b>{esc(cat)}</b>" + (" · Одесская область" if home else ""),
                 WORK_KIND[work_kind(t, cfg)],
                 "", f"<b>{esc(short(title, 300))}</b>", "", esc(short(frag.replace(title, "", 1).strip(" \n.;,"), 700)), "",
                 (f"🎯 Объект: <b>{esc(place)}</b>" if place else
                  "🎯 Объект: <b>не указан</b> — ответьте на карточку файлом документации"),
                 f"✉️ Письмо: {esc(short(subject, 150))}"]
        url = link or "https://mail.google.com/mail/u/0/#search/" + urllib.parse.quote(f'subject:"{subject[:60]}"')
        if not home and (cfg.get("digest") or {}).get("enabled", True):
            st.setdefault("digest", {}).setdefault("queue", []).append({
                "cat": cat, "title": short(title, 140), "url": url, "src": "рассылка " + domain,
                "where": short(place or "область не указана", 90), "end": None, "est": None, "kind": "",
                "who": None, "budget": None, "at": now_ts(), "key": key})
            st.setdefault("comm_sent", {})[key] = {"tid": subject[:60], "title": short(title, 120), "at": now_ts(),
                                                  "mid": None, "digest": True, "final": True, "cat": cat,
                                                  "home": False, "url": url, "src": "mail:" + domain}
            continue
        mid = tg.send("\n".join(lines), vote_keyboard({}, url, cb_key(key)))
        if mid is None and not tg.dry:
            return "retry", sent  # повторим письмо в следующий раз
        st.setdefault("comm_sent", {})[key] = {"tid": subject[:60], "title": short(title, 120), "at": now_ts(), "mid": mid,
                                              "cat": cat, "home": home, "url": url, "src": "mail:" + domain}
        sent += 1
    return "ok", sent


def mail_scan(st, cfg, tg):
    mc = cfg.get("mail") or {}
    user = os.environ.get("MAIL_USER", "").strip()
    pwd = os.environ.get("MAIL_APP_PASSWORD", "").replace(" ", "").strip()
    if not (mc.get("enabled") and user and pwd):
        return
    ms = st.setdefault("mail", {})
    label = mc.get("label") or "Tenders"
    imap = imaplib.IMAP4_SSL("imap.gmail.com", 993, timeout=60)
    try:
        imap.login(user, pwd)
        typ, data = imap.select(f'"{label}"', readonly=True)  # только эта папка, только чтение
        if typ != "OK":
            alert_once(st, tg, "mail-label", f"⚠️ В Gmail нет ярлыка «{esc(label)}». Создайте его и фильтр, который кладёт туда письма площадок.", 24)
            return
        typ, uv = imap.response("UIDVALIDITY")
        uidvalidity = (uv[0] or b"").decode() if uv and uv[0] else ""
        if ms.get("uidvalidity") != uidvalidity:
            ms["uidvalidity"] = uidvalidity
            ms["last_uid"] = 0
            # первый запуск: берём письма только за последние 3 дня
            since = (datetime.now(timezone.utc) - timedelta(days=3)).strftime("%d-%b-%Y")
            typ, data = imap.uid("search", None, "SINCE", since)
        else:
            typ, data = imap.uid("search", None, f"UID {int(ms.get('last_uid', 0)) + 1}:*")
        uids = [int(u) for u in (data[0] or b"").split() if int(u) > int(ms.get("last_uid", 0))]
        sent = 0
        fails = ms.setdefault("fails_uid", {})
        for uid in sorted(uids)[: mc.get("max_per_run", 30)]:
            if out_of_time():
                break
            typ, msgdata = imap.uid("fetch", str(uid), "(BODY.PEEK[])")
            raw = next((p[1] for p in msgdata if isinstance(p, tuple)), None)
            if raw:
                try:
                    res, n = _mail_one(st, cfg, tg, raw)
                except Exception:
                    # письмо, на котором бот падает: 3 попытки, потом пропускаем, чтобы не застрять навсегда
                    fails[str(uid)] = fails.get(str(uid), 0) + 1
                    log("Почта: письмо", uid, "ошибка", fails[str(uid)], traceback.format_exc())
                    if fails[str(uid)] < 3:
                        break
                    res, n = "ok", 0
                sent += n
                if res == "retry":
                    break  # last_uid не двигаем — письмо перечитаем целиком (уже отправленное не повторится)
            fails.pop(str(uid), None)
            ms["last_uid"] = uid  # только после того, как письмо разобрано
            checkpoint(st)
        for k, v in st.get("comm_sent", {}).items():
            # карточки SmartTender, разобранные до 03.12.2026 старым способом (госзакупка и поставка без монтажа)
            if k.startswith("ml") and v.get("mid") and "smarttender" in (v.get("src") or ""):
                tg.call("deleteMessage", {"chat_id": tg.chat, "message_id": v["mid"]}, quiet=True)
                v["mid"] = None
                v["final"] = True
        ms["last_ok"] = now_ts()
        log(f"Почта: новых писем {len(uids)}, отправлено {sent}")
    finally:
        try:
            imap.logout()
        except Exception:
            pass


# ---------------------------------------------------------------- еженедельная сводка

def weekly_report(st, cfg, tg, force=False):
    now = datetime.now(KYIV)
    week = now.strftime("%G-W%V")
    if not force:
        if "weekly" not in st:
            st["weekly"] = week  # первая неделя — без сводки, данных ещё нет
            return
        if st["weekly"] == week or now.weekday() != 0 or now.hour < 9:
            return
    st["weekly"] = week
    t7 = now_ts() - 7 * 86400
    t90 = now_ts() - 90 * 86400
    sent = [v for v in st.get("sent", {}).values() if v.get("home")]
    plans = list(st.get("plans_sent", {}).values())
    new_t = [v for v in sent if v.get("at", 0) > t7]
    new_p = [v for v in plans if v.get("at", 0) > t7]
    lines = [f"📈 <b>Неделя по тендерам</b> ({(now - timedelta(days=7)).strftime('%d.%m')}–{now.strftime('%d.%m')})", ""]
    new_c = [v for v in st.get("comm_sent", {}).values() if v.get("at", 0) > t7]
    cats = {}
    if cfg.get("prozorro_enabled", True):
        lines.append(f"Найдено: тендеров Prozorro {len(new_t)}, коммерческих {len(new_c)}, планов закупок {len(new_p)}")
    else:
        lines.append(f"Найдено коммерческих и донорских тендеров: {len(new_c)}")
        for v in new_c:
            cats[v.get("cat") or "📦 Другое"] = cats.get(v.get("cat") or "📦 Другое", 0) + 1
    for v in new_t:
        cats[v.get("cat") or "📦 Другое"] = cats.get(v.get("cat") or "📦 Другое", 0) + 1
    for c, n in sorted(cats.items(), key=lambda x: -x[1]):
        lines.append(f"  {c}: {n}")
    # итоги: госзакупки Одесской области (Prozorro), коммерческие и донорские
    wins = []  # (источник, название, award, url)
    for v in sent:
        if v.get("award"):
            wins.append(("Prozorro", v.get("title"), v["award"], ""))
    for v in st.get("comm_sent", {}).values():
        if v.get("award"):
            wins.append((v.get("src") or "", v.get("title"), v["award"], v.get("url")))
    for v in st.get("market_awards", {}).values():
        if v.get("linked"):
            continue
        wins.append((v.get("src") or "", v.get("title"), {"name": v.get("name"), "amount": v.get("amount"), "at": v.get("at")}, v.get("url")))
    if not cfg.get("prozorro_enabled", True) and cfg.get("prozorro_market"):
        lines += ["", f"🏛 Госзакупки по теме в Одесской области за неделю: {len(new_t)} (в группу не присылаются, только для понимания рынка)"]
    res = [w for w in wins if w[2].get("at", 0) > t7]
    if res:
        lines += ["", "<b>🏆 Итоги за неделю</b>"]
        for src, title, a, url in sorted(res, key=lambda w: -(w[2].get("amount") or 0))[:15]:
            disc = ""
            if a.get("amount") and a.get("exp"):
                disc = f" ({(a['amount'] / a['exp'] - 1) * 100:+.0f}% к ожидаемой)"
            bids = f", участников {a['bids']}" if a.get("bids") else ""
            money = fmt_money(a.get("amount")) if a.get("amount") else "цена не указана"
            lines.append(f"• [{esc(src.split(' ')[0])}] {esc(short(title, 70))}\n  {esc(a.get('name'))} — {money}{disc}{bids}")
    comm_done = [v for v in st.get("comm_sent", {}).values() if v.get("result") and v.get("at", 0) > t90]
    closed = [v for v in sent if v.get("closed_at", 0) > t7]
    if closed:
        lines.append(f"\n❌ Госзакупок отменено или не состоялось: {len(closed)}")
    # рынок за 90 дней
    aw90 = [w[2] for w in wins if w[2].get("at", 0) > t90 and w[2].get("amount") and w[2].get("name")]
    if aw90:
        top = {}
        for a in aw90:
            x = top.setdefault(a.get("name") or "?", [0, 0.0])
            x[0] += 1
            x[1] += a["amount"]
        discs = [a["amount"] / a["exp"] - 1 for a in aw90 if a.get("exp")]
        lines += ["", f"<b>🥇 Кто выигрывает (90 дней, {len(aw90)} {plural(len(aw90), 'контракт', 'контракта', 'контрактов')})</b>"]
        for name, (n, total) in sorted(top.items(), key=lambda x: (-x[1][0], -x[1][1]))[:7]:
            lines.append(f"• {esc(name)} — {n} {plural(n, 'победа', 'победы', 'побед')}, {fmt_money(total)}")
        if discs:
            lines.append(f"Средняя цена победителя в госзакупках: {sum(discs) / len(discs) * 100:+.0f}% к ожидаемой стоимости")
    if comm_done:
        lines.append(f"Коммерческих закупок завершено без публикации победителя: {sum(1 for v in comm_done if v['result'] == 'Завершена')}")
    # работа команды
    allrec = sent + plans + list(st.get("comm_sent", {}).values())
    week = [v for v in allrec if v.get("at", 0) > t7]
    y = sum(1 for v in week if vote_names(v, "y"))
    n = sum(1 for v in week if vote_names(v, "n"))
    lines += ["", f"<b>👥 Команда</b>\n👍 Берём: {y}, 👎 Не наше: {n}"]
    utc = datetime.now(timezone.utc)
    taken = [v for v in allrec if vote_names(v, "y") and v.get("pick") != "n"
             and (not v.get("final") or v.get("digest") and (parse_dt(v.get("end")) or utc) >= utc and v.get("at", 0) > now_ts() - 45 * 86400)]
    for v in taken[:10]:
        lines.append(f"• {esc(', '.join(vote_names(v, 'y')))}: {esc(short(v['title'], 60))}")
    nocat = {}
    for v in allrec:
        if v.get("at", 0) > t7 and (v.get("votes") or {}).get("n") and not (v.get("votes") or {}).get("y"):
            nocat[v.get("cat") or "📦 Другое"] = nocat.get(v.get("cat") or "📦 Другое", 0) + 1
    if nocat:
        lines.append("Чаще всего «Не наше»: " + ", ".join(f"{c} ({k})" for c, k in sorted(nocat.items(), key=lambda x: -x[1])[:3])
                     + " — можно отключить эти типы в фильтре.")
    tg.send("\n".join(lines))


# ---------------------------------------------------------------- команды в группе

HELP = """<b>Бот тендеров Solaris</b>

Ищет коммерческие и донорские тендеры на СЭС, солнечные панели, инверторы, АКБ и резервное питание. Государственные тендеры Prozorro не присылает.

<b>Что присылает</b>
💼 Коммерческие тендеры частных компаний (Zakupivli.Pro, E-Tender)
🎯 <b>Одесская область</b> — сразу отдельной карточкой с кнопками. Другие области (только СЭС, гибридные станции, портативные станции) — одним списком 🗂 раз в день утром
💼 Донорские тендеры для Украины (Contracts Finder, ПРООН)
📧 Тендеры из рассылок площадок, на которые подписан Solaris (SmartTender, ЕБРР, Mercell…)
🔥 — СЭС и гибридные станции; ⚡ — меньше 3 дней на подготовку; 🟢 — оборудование Deye. Поставка без монтажа не присылается
🛠 Монтаж / 📦 Поставка / ❓ не указано — вторая строка карточки: что именно заказывают
🏆 Итоги — ответом на карточку тендера: победитель и цена (E-Tender, ПРООН, Contracts Finder); у Zakupivli.Pro — только «завершена / отменена», победителя площадка не показывает
📈 По понедельникам — сводка недели: что нашли, кто выиграл, кто чаще всего выигрывает за 90 дней. Туда же входят госзакупки СЭС в Одесской области (Prozorro) — только для понимания рынка, отдельными сообщениями они не приходят

<b>Кнопки под тендером</b>
👍 Берём — участвуем, на кнопке видно, кто нажал
👎 Не наше — не подходит; по этим отметкам видно, что убрать из фильтра
Нажатие ещё раз снимает отметку. Бот обрабатывает кнопки при следующей проверке — до 15 минут.

<b>Документация</b>
🎯 Объект — бот сам ищет адрес в описании и открытых файлах тендера.
📋 Скачали документацию на площадке? Ответьте файлом на карточку тендера (свайп). Бот впишет адрес объекта в карточку и ответит главным: НДС, оплата, сроки, гарантия, требования, что приложить, риски, оборудование. PDF, Word .docx, Excel .xlsx, архив .zip; до 15 минут.

Площадки проверяются раз в час.

<b>Команды</b>
/status — как работает бот, сколько найдено
/help — эта памятка

Фильтры — файл <code>config.json</code> в репозитории."""


DOCS = """📋 <b>Документы для подачи на тендеры (СЭС, резервное питание)</b>
Точный список всегда в документации тендера — сверяйте. Обычно просят:

<b>1. О компании</b>
• Выписка/витяг из ЄДР (свежая)
• Статут или опис документів, наказ/протокол о директоре, доверенность на подписанта
• Свидетельство платника ПДВ или выписка о системе налогообложения
• Справка или гарантийное письмо об отсутствии налогового долга
• Письмо: не под санкциями, нет коррупционных правонарушений, не в «чёрных» списках

<b>2. Опыт</b>
• Справка об аналогичных объектах (СЭС, гибридные станции) + 1–3 договора с актами КБ-2в/КБ-3 или актами выполненных работ
• Отзывы (референс-письма) заказчиков

<b>3. Люди и техника</b>
• Справка о работниках: инженер, монтажники-электрики
• Удостоверения по электробезопасности (группа допуска), работы на высоте
• Декларация соответствия МТБ требованиям охраны труда (роботи підвищеної небезпеки)
• Справка о технике и инструменте (собственные или аренда)

<b>4. Предложение</b>
• Коммерческое предложение по форме заказчика (цена с ПДВ/без, сроки, оплата)
• Кошторис / локальная смета (часто для работ)
• Технические характеристики оборудования: datasheet панелей, инвертора, АКБ
• Сертификаты/декларации соответствия на оборудование
• Авторизационный или гарантийный лист от производителя/дистрибьютора (Deye)
• Гарантия на работы и оборудование, график работ
• Подписанный проект договора или письмо-согласие с его условиями

<b>5. Деньги</b> (крупные тендеры)
• Баланс и отчёт о финансовых результатах за последний год
• Иногда — банковская гарантия тендерного предложения

<b>Донорские тендеры (ПРООН, ЕБРР, Червоний Хрест)</b>
• Регистрация на портале: UNDP Quantum, ECEPP
• Всё то же + формы на английском (Bid Form, декларации), часто финотчётность за 2–3 года и CV ключевых специалистов

<b>Подпись</b>
• КЕП директора (электронная подпись) — для SmartTender, Zakupivli.Pro, E-Tender

💡 Держите папку с актуальными копиями (выписка ЄДР, справки — не старше 30 дней), чтобы собирать пакет за день."""


def status_text(st):
    pz = st.get("prozorro", {})
    stats = st.get("stats", {})
    today = int(now_ts() // 86400)
    week = sum(v for k, v in stats.items() if today - int(k) < 7)
    lag = ""
    if pz.get("caught_up_at"):
        lag = f"\nЛента Prozorro прочитана до конца: {fmt_dt(datetime.fromtimestamp(pz['caught_up_at'], timezone.utc))}"
    if pz.get("backfill"):
        lag += "\n⏳ Идёт первичная загрузка за прошлые дни"
    nowu = datetime.now(timezone.utc)
    far = datetime.max.replace(tzinfo=timezone.utc)
    # присланные в группу: Prozorro (без «тихих» госзакупок, которые только читаются) + площадки и рассылки
    sent = [s for s in st.get("sent", {}).values() if not s.get("silent") and s.get("mid")]
    comm = [c for c in st.get("comm_sent", {}).values() if not c.get("silent")]
    active = (sum(1 for s in sent if not s.get("final") and s.get("st") in ACTIVE_STATUSES and (parse_dt(s.get("end")) or far) > nowu)
              + sum(1 for c in comm if c.get("mid") and not c.get("final") and (parse_dt(c.get("end")) or far) > nowu))
    t0 = datetime.now(KYIV).replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
    day = sum(1 for c in comm if c.get("at", 0) >= t0) + stats.get(str(today), 0)
    week = sum(1 for c in comm if now_ts() - c.get("at", 0) < 7 * 86400) + week
    digest = len((st.get("digest") or {}).get("queue") or [])
    queue = f"\nВ очереди на проверку Prozorro: {len(st.get('queue', {}))}" if st.get("queue") else ""
    return (f"📊 <b>Состояние</b>\n"
            f"Последняя проверка: {fmt_dt(datetime.fromtimestamp(st.get('last_run', now_ts()), timezone.utc))}"
            f"{lag}{queue}\n"
            f"Найдено сегодня: {day}, за 7 дней: {week} (карточки + сводка других областей)\n"
            f"Ждут ежедневной сводки: {digest}\n"
            f"Открытых тендеров из присланных карточками: {active}")


# ---------------------------------------------------------------- разбор документации, присланной в группу

DIGEST = [
    ("🧾 НДС", r"ПДВ|НДС", 2),
    ("💳 Оплата", r"оплат|післяплат|передоплат|аванс\b|авансов|розрахун", 2),
    ("📅 Сроки", r"(?:термін|строк)\w*\s+(?:поставк|виконан|дії|надан|монтаж)|протягом\s+\d+\s+(?:робоч\w+\s+|календарн\w+\s+)?дн|до\s+\d{1,2}\.\d{1,2}\.\d{4}", 3),
    ("🛡 Гарантия", r"гаранті", 2),
    ("👷 Требования к участнику", r"досвід|аналогічн\w*\s+(?:договор|монтаж|робіт|об.?єкт)|ліценз|(?<!дис)кваліфікац|кадров|працівник|персонал|допуск\w*\s+до\s+робіт|групою?\s+з\s+електробезпеки", 3),
    ("📑 Что приложить к предложению", r"(?:надати|додати|подати|надаються|додаються|завантажити)\b.{0,80}(?:документ|довідк|копі|лист|паспорт|специфікац|кошторис|договір|сертифікат)|кошторис|договірн\w+\s+цін", 3),
    ("⚠️ Риски", r"дискваліф|штраф|пен[яі]\b|неустойк|забезпечення\s+(?:тендерної\s+)?(?:пропозиції|виконання)|банківськ\w+\s+гаранті|відмін\w+\s+закупівл|переоголош|без\s+будь\s+яких\s+зобов", 3),
    ("⚙️ Оборудование", r"\b\d+(?:[.,]\d+)?\s*(?:кВт|kW|кВт·?год|kWh|А·?год|Ah|А/год|Вт/год)\b|\bdeye\b|luxpower|huawei|growatt|victron|felicity|або\s+аналог|еквівалент", 4),
    ("🔍 Осмотр объекта", r"огляд\w*\s+(?:об.?єкт|місц)|виїзд\w*\s+на\s+об|відвідуван\w+\s+об", 1),
    ("💰 Цена / бюджет", r"очікуван\w+\s+вартіст|граничн\w+\s+(?:ціна|вартість)|бюджет\w*\s*[:\-–]|загальн\w+\s+сум", 1),
]


def _unwrap(text):
    """Склеивает строки, порванные переносом (PDF): строка без точки в конце + следующая с маленькой буквы."""
    lines = [l.strip() for l in (text or "").split("\n")]
    out = []
    for l in lines:
        if out and out[-1] and l and not re.search(r"[.!?:;]$", out[-1]) and re.match(r"[a-zа-яіїєґ(%]", l):
            out[-1] += " " + l
        else:
            out.append(l)
    return "\n".join(out)


def doc_digest(text, name=""):
    """Главное из документации — без нейросети: предложения по ключевым словам, по разделам."""
    text = _unwrap(text)
    sents, seen = [], set()
    for line in re.split(r"\n+", text):
        for sent in _sentences(line):
            sent = re.sub(r"\s+", " ", sent).strip(" .;:–-")
            sent = re.sub(r"^(?:№\s*)?\d{1,2}\s+(?=[А-ЯІЇЄҐA-Z])", "", sent)  # номер пункта в начале
            key = sent.lower()[:120]
            if len(sent) < 12 or key in seen:
                continue
            seen.add(key)
            sents.append(sent)
    out, used = [], set()
    place, _ = find_place([("документ", text)])
    if place:
        if re.match(r"(?i)замовника|об.?єкта", place):
            place = "за адресою " + place
        out.append(f"🎯 <b>Объект:</b> {esc(place)}")
    for title, rx, n in DIGEST:
        cand = []
        for i, sent in enumerate(sents):
            if sent in used or not re.search(rx, sent, re.I):
                continue
            words = len(sent.split())
            if title in ("⚙️ Оборудование", "🛡 Гарантия", "🧾 НДС"):
                if words < 3:
                    continue
            elif words < 5:
                continue  # заголовок без сути («Умови оплати»)
            if title == "🧾 НДС" and not re.search(r"(?i)без\s+ПДВ|з\s+ПДВ|платник|звільнен|включ", sent):
                continue
            if re.search(r"(?i)назва товар|одиниц\w* вимір|№\s*назва|^№", sent):
                continue  # шапка таблицы
            score = (2 if re.search(r"\d", sent) else 0) + (1 if 8 <= words <= 45 else 0) \
                + (1 if re.search(r"(?i)договор|поставк|монтаж|виконан", sent) else 0)
            cand.append((-score, i, sent))
        found = [x[2] for x in sorted(cand)[:n]]
        found.sort(key=lambda x: sents.index(x))
        used.update(found)
        if found:
            out.append(f"\n<b>{title}</b>\n" + "\n".join("• " + esc(short(x, 200)) for x in found))
    return place, out


def tg_html(text, entities):
    """Текст сообщения Telegram + entities → HTML (жирный, курсив, ссылки, код). Смещения — в UTF-16."""
    if not text:
        return ""
    u = text.encode("utf-16-le")
    tags = {"bold": ("<b>", "</b>"), "italic": ("<i>", "</i>"), "underline": ("<u>", "</u>"),
            "strikethrough": ("<s>", "</s>"), "code": ("<code>", "</code>")}
    opens, closes = {}, {}
    for e in entities or []:
        a, b = e["offset"], e["offset"] + e["length"]
        if e["type"] == "text_link":
            o, c = f'<a href="{esc_attr(e.get("url", ""))}">', "</a>"
        elif e["type"] in tags:
            o, c = tags[e["type"]]
        else:
            continue
        opens.setdefault(a, []).append(o)
        closes.setdefault(b, []).insert(0, c)
    out, i, n = [], 0, len(u) // 2
    while i <= n:
        out += closes.get(i, []) + opens.get(i, [])
        if i < n:
            cu = int.from_bytes(u[2 * i:2 * i + 2], "little")
            step = 2 if 0xD800 <= cu < 0xDC00 else 1
            out.append(esc(u[2 * i:2 * (i + step)].decode("utf-16-le")))
            i += step
        else:
            i += 1
    return "".join(out)


def card_with_place(card_html, place, src):
    """Вставляет или заменяет строку «🎯 Объект» в готовой карточке, убирает «адрес компании», ставит отметку."""
    line = f"🎯 Объект: <b>{esc(place)}</b>" + (f" <i>(из файла {esc(src)})</i>" if src else "")
    lines = [l for l in card_html.split("\n") if not l.startswith(("ℹ️ Это адрес компании", "<i>🔄 обновлено", "📍 Адрес заказчика"))]
    for i, l in enumerate(lines):
        if l.startswith("🎯 Объект"):
            lines[i] = line
            break
    else:
        at = next((i + 1 for i, l in enumerate(lines) if l.startswith("🏢")), None)
        if at is None:  # нет строки заказчика — после названия (первая жирная строка после пустой)
            at = next((i + 1 for i, l in enumerate(lines) if i > 0 and not lines[i - 1].strip() and l.startswith("<b>")), len(lines))
        lines.insert(at, line)
    while lines and not lines[-1].strip():
        lines.pop()
    return "\n".join(lines) + f"\n\n<i>🔄 обновлено {datetime.now(KYIV):%d.%m %H:%M}</i>"


def tg_file(tg, file_id, max_mb=20):
    r = tg.call("getFile", {"file_id": file_id})
    path = ((r or {}).get("result") or {}).get("file_path")
    if not path:
        raise RuntimeError("Telegram не отдал файл (больше 20 МБ?)")
    req = urllib.request.Request(f"https://api.telegram.org/file/bot{tg.token}/{path}", headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=60) as resp:
        data = resp.read(max_mb * 1024 * 1024 + 1)
    if len(data) > max_mb * 1024 * 1024:
        raise RuntimeError(f"файл больше {max_mb} МБ — прочитать целиком не получится")
    return data


def handle_doc_reply(st, cfg, tg, msg):
    """Документ ответом на карточку тендера: место объекта в карточку + главное из документации ответом."""
    reply = msg.get("reply_to_message") or {}
    mid = reply.get("message_id")
    hit = next(((k, r) for k, r in list(st.get("comm_sent", {}).items()) + list(st.get("sent", {}).items())
                if r.get("mid") == mid), None)
    if not hit:
        return False
    key, rec = hit
    doc = msg.get("document") or {}
    name = doc.get("file_name") or "документ"
    try:
        data = tg_file(tg, doc["file_id"])
        text = doc_text(data, name)
    except Exception as e:
        tg.send(f"⚠️ Не смог скачать «{esc(name)}»: {esc(str(e)[:120])}", reply_to=msg.get("message_id"))
        return True
    if len(text.strip()) < 30:
        tg.send(f"⚠️ В «{esc(name)}» не нашёл текста. Читаю PDF (не скан), Word .docx, Excel .xlsx и архивы .zip с ними. "
                "Старые .doc/.xls пересохраните в новом формате.", reply_to=msg.get("message_id"))
        return True
    place, parts = doc_digest(text, name)
    try:
        parts.insert(1 if place else 0, volume_line(work_volume({"title": rec.get("title") or ""}, cfg,
                                                                   text=(rec.get("title") or "") + "\n" + text)))
    except Exception:
        pass
    try:
        e = estimate({"title": rec.get("title") or ""}, cfg, text=(rec.get("title") or "") + "\n" + text)
    except Exception:
        e = None
    if e:
        parts.append("\n<b>💵 Примерная стоимость</b>\n" + "\n".join(estimate_lines(e)))
    edited = False
    if place:
        rec["place_manual"], rec["place_src"] = place, f"документ «{short(name, 60)}»"
        # правим карточку на месте: Telegram прислал её текст вместе с ответом (любая площадка)
        card = tg_html(reply.get("text") or "", reply.get("entities"))
        if card:
            payload = {"chat_id": tg.chat, "message_id": mid, "text": fit_html(card_with_place(card, place, short(name, 60))),
                       "parse_mode": "HTML", "disable_web_page_preview": True}
            if reply.get("reply_markup"):
                payload["reply_markup"] = reply["reply_markup"]
            r = tg.call("editMessageText", payload)
            edited = bool(r and r.get("ok"))
    head = f"📋 <b>Главное из документации</b> · <i>{esc(short(name, 70))}</i>"
    body = "\n".join(parts) if parts else "Ключевых условий по словам не нашёл — посмотрите файл вручную."
    if edited:
        body += "\n\n<i>Адрес объекта добавлен в карточку.</i>"
    tg.send(head + "\n\n" + body, reply_to=mid)
    log("Документ в группе:", rec.get("tid"), name, "| объект:", place or "—", "| разделов:", len(parts))
    return True


def inbox_dir():
    return os.environ.get("INBOX_DIR", os.path.join(HERE, "inbox"))


def inbox_keys(key):
    """Ключ шифрования и ключ подписи из INBOX_KEY (так же считает приёмник webhook/api/tg.js)."""
    return hashlib.sha256(key.encode()).hexdigest(), hashlib.sha256(("mac:" + key).encode()).digest()


def read_inbox(key):
    """Нажатия и сообщения, которые приёмник на Vercel положил в ветку inbox (зашифрованы, с подписью).
    Файл: строка iv (hex), строка base64, строка HMAC-SHA256 (hex) от «iv\nbase64». Чужое или битое — пропускаем."""
    out, bad = [], 0
    enc_key, mac_key = inbox_keys(key)
    for path in sorted(glob.glob(os.path.join(inbox_dir(), "*.txt"))):
        try:
            iv, body, mac = (open(path, encoding="utf-8").read().strip().split("\n") + ["", ""])[:3]
            want = hmac.new(mac_key, (iv.strip() + "\n" + body.strip()).encode(), hashlib.sha256).hexdigest()
            if not hmac.compare_digest(want, mac.strip()):
                bad += 1
                continue
            r = subprocess.run(["openssl", "enc", "-d", "-aes-256-cbc", "-base64", "-A", "-K", enc_key, "-iv", iv.strip()],
                               input=body.strip().encode(), capture_output=True, timeout=20)
            if r.returncode:
                bad += 1
                continue
            out.append(json.loads(r.stdout.decode("utf-8")))
        except Exception:
            bad += 1
    if bad:
        log(f"inbox: не прочитано файлов {bad} (разный INBOX_KEY в Vercel и GitHub?)")
    return out, bad


def handle_commands(st, tg, cfg=None):
    if not tg.token:
        return
    off = st.get("tg_offset", 0)
    ups = []
    key = os.environ.get("INBOX_KEY", "")
    if key:
        got, bad = read_inbox(key)
        ups += got
        if bad:
            alert_once(st, tg, "inbox-bad", f"⚠️ {bad} нажатий/сообщений боту не расшифровались и пропущены. "
                       "Почти всегда это разный секрет INBOX_KEY в Vercel и в GitHub — сделайте одинаковым и нажмите Redeploy в Vercel.", 24)
    if not st.get("tg_webhook"):  # при включённом приёмнике getUpdates у Telegram не работает
        r = tg.call("getUpdates", {"offset": off, "timeout": 0, "allowed_updates": ["message", "callback_query"]})
        if r and r.get("ok"):
            ups += r["result"]
    seen = set()
    for upd in sorted(ups, key=lambda u: u.get("update_id", 0)):
        uid = upd.get("update_id")
        if not isinstance(uid, int) or uid < off or uid in seen:
            continue  # уже обработано (файлы inbox удаляются после сохранения памяти)
        seen.add(uid)
        st["tg_offset"] = max(st.get("tg_offset", 0), uid + 1)
        if upd.get("callback_query"):
            cq = upd["callback_query"]
            if cq.get("message"):  # кнопки есть только под сообщениями самого бота; в прежней группе они тоже работают
                try:
                    handle_vote(st, tg, cq)
                except Exception:
                    log("Кнопка:", traceback.format_exc())
            continue
        msg = upd.get("message") or {}
        chat = str((msg.get("chat") or {}).get("id"))
        if chat == tg.chat and msg.get("document") and msg.get("reply_to_message"):
            try:
                handle_doc_reply(st, cfg or load_config(), tg, msg)
            except Exception:
                log("Документ в группе:", traceback.format_exc())
            continue
        text = (msg.get("text") or "").strip()
        if not text.startswith("/"):
            continue
        cmd = text.split()[0].split("@")[0].lower()
        if cmd == "/id":
            tg.send(f"Айди этого чата: <code>{esc(chat)}</code>", chat=chat)
            continue
        if chat != tg.chat or (tg.thread and msg.get("message_thread_id") != tg.thread):  # в других разделах — другие боты
            continue
        if cmd in ("/help", "/start"):
            tg.send(HELP)
        elif cmd == "/status":
            tg.send(status_text(st))


def cleanup(st, cfg, tg, extra_ids):
    """Удаляет из группы сообщения о тендерах других областей (если only_home) и о тендерах
    из списка extra_ids (id Prozorro через запятую). Telegram даёт боту удалять свои сообщения
    только первые 48 часов."""
    extra = {x.strip() for x in extra_ids.split(",") if x.strip()}
    victims = {tid: s for tid, s in st.get("sent", {}).items()
               if (cfg.get("only_home") and not s.get("home")) or tid in extra}
    mids = [s["mid"] for s in victims.values() if s.get("mid")]
    deleted = 0
    for i in range(0, len(mids), 100):
        chunk = mids[i:i + 100]
        r = tg.call("deleteMessages", {"chat_id": tg.chat, "message_ids": chunk})
        if r and r.get("ok"):
            deleted += len(chunk)
            continue
        for m in chunk:  # по одному, если пачкой не вышло
            r = tg.call("deleteMessage", {"chat_id": tg.chat, "message_id": m})
            if r and r.get("ok"):
                deleted += 1
            time.sleep(0.05)
    for tid in victims:
        st["sent"][tid]["final"] = True
        st["sent"][tid]["mid"] = None
    log(f"Очистка: отмечено {len(victims)}, удалено сообщений {deleted} из {len(mids)}")
    tg.send(f"🧹 Удалил {deleted} сообщений о ненужных тендерах (другие области и ложные срабатывания)."
            + ("" if deleted == len(mids) else f" Не удалось удалить {len(mids) - deleted} — Telegram не даёт боту удалять сообщения старше 48 часов, их можно удалить вручную."))


def relocate(st, cfg, tg, arg):
    """Пересобирает уже присланные карточки Zakupivli.Pro / E-Tender (место объекта, ярлыки) и правит сообщения.
    arg — номера тендеров (R-UA-…, UA-…) через запятую."""
    want = [x.strip() for x in (arg or "").split(",") if x.strip()]
    done = 0
    for key, rec in list(st.get("comm_sent", {}).items()):
        if not rec.get("mid") or not any(w in (rec.get("tid"), key) for w in want):
            continue
        try:
            if key.startswith("zk"):
                row = None
                for page in range(1, 20):
                    rows = zakupivli_parse_list(http(f"https://zakupivli.pro/commercial/tenders?p={page}",
                                                     headers={"Accept": "text/html"}, timeout=40).decode("utf-8", "replace"))
                    row = next((r for r in rows if r["id"] == rec["tid"]), None)
                    if row or not rows:
                        break
                if not row:  # старая карточка ушла далеко вниз списка — берём по ссылке, остальное из памяти
                    row = {"id": rec["tid"], "title": rec.get("title") or "", "company": rec.get("company") or "",
                           "amount": None, "url": rec["url"], "end": parse_dt(rec.get("end"))}
                d = zakupivli_parse_detail(http(row["url"], headers={"Accept": "text/html"}, timeout=40).decode("utf-8", "replace"))
                t, extra, end = zk_tender(row, d, cfg), ["🆓 Участие бесплатное"], row["end"]
            elif key.startswith("et"):
                d = etender_get(key[2:])
                x = {"title": d.get("title"), "organizationFullName": d.get("bidOrganizerTitle"),
                     "publicBudget": d.get("lotBudget") or None, "publicBudgetCurrencyCode": d.get("lotBudgetCurrencyCode")}
                t = et_tender(x, d)
                extra = ["🆓 Участие бесплатное" if not d.get("isPaidParticipation") else "💳 Участие платное"]
                end = parse_dt(rec.get("end"))
            else:
                log("Обновление карточки: площадка не поддерживается", key)
                continue
            if rec.get("place_manual"):
                t["_place"] = (rec["place_manual"], rec.get("place_src") or "документация", 0)
            text, home = commercial_card(st, cfg, tg, t, rec["src"], rec["url"], end, extra, rec["tid"])
            if text is None:
                log("Обновление карточки: тендер больше не проходит фильтр", rec["tid"])
                continue
            text += f"\n\n<i>🔄 обновлено {datetime.now(KYIV):%d.%m %H:%M}</i>"
            r = tg.call("editMessageText", {"chat_id": tg.chat, "message_id": rec["mid"], "text": fit_html(text),
                                            "parse_mode": "HTML", "disable_web_page_preview": True,
                                            "reply_markup": {"inline_keyboard": vote_keyboard(rec, rec["url"], cb_key(key))}})
            if r and r.get("ok"):
                done += 1
                rec["home"], rec["cat"] = home, tender_category(t, cfg)[0]
            log("Обновление карточки:", rec["tid"], "→", (t.get("_place") or ("—",))[0], "| ok" if r and r.get("ok") else "| не изменено")
        except Exception as e:
            log("Обновление карточки:", rec.get("tid"), type(e).__name__, e)
    log(f"Обновлено карточек: {done}")


def refresh(st, cfg, tg):
    """Разово: на уже присланные тендеры Одесской области вешает кнопки, а тендеры, которые теперь
    отсекаются фильтром (например, Prozorro Market), удаляет из группы."""
    keep = deleted = buttons = 0
    for tid, s in list(st.get("sent", {}).items()):
        if not s.get("home") or not s.get("mid") or s.get("final"):
            continue
        try:
            t = fetch_tender(tid)
        except Exception:
            continue
        ok, *_ = match_tender(t, cfg)
        if not ok:
            r = tg.call("deleteMessage", {"chat_id": tg.chat, "message_id": s["mid"]})
            if r and r.get("ok"):
                deleted += 1
            s["final"] = True
            s["mid"] = None
            continue
        keep += 1
        s.setdefault("cat", tender_category(t, cfg)[0])
        r = tg.call("editMessageReplyMarkup", {"chat_id": tg.chat, "message_id": s["mid"],
                                               "reply_markup": {"inline_keyboard": vote_keyboard(s, TENDER_URL.format(s.get("tid")), "t" + tid[:16])}})
        if r and r.get("ok"):
            buttons += 1
        time.sleep(0.3)
    log(f"Обновление: оставлено {keep}, кнопки {buttons}, удалено {deleted}")
    tg.send(f"🔄 Обновил присланные тендеры: кнопки добавлены к {buttons}, удалено {deleted} "
            f"(то, что теперь отсекает фильтр: поставка без монтажа, Prozorro Market).")


def purge(st, cfg, tg):
    """Удаляет все сообщения бота в группе, кроме карточек оставшихся тендеров и планов.
    Номера прочих сообщений (напоминания, ответы, служебные) бот не хранил, поэтому идёт по
    диапазону номеров. Если бот — админ с правом удалять чужие сообщения, ничего не делает,
    чтобы не удалить сообщения людей."""
    me = tg.call("getMe", {})
    bot_id = ((me or {}).get("result") or {}).get("id")
    mem = tg.call("getChatMember", {"chat_id": tg.chat, "user_id": bot_id}) if bot_id else None
    info = (mem or {}).get("result") or {}
    if not info or (info.get("status") in ("administrator", "creator") and info.get("can_delete_messages", True)):
        log("Бот — администратор с правом удаления (или статус неизвестен):", info.get("status"))
        tg.send("⚠️ Не стал чистить группу: бот — администратор и мог бы удалить сообщения людей. Уберите у бота права администратора и повторите.")
        return
    keep = {v["mid"] for v in st.get("sent", {}).values() if v.get("mid") and not v.get("final")}
    keep |= {v["mid"] for v in st.get("plans_sent", {}).values() if v.get("mid")}
    keep |= {v["mid"] for v in st.get("comm_sent", {}).values() if v.get("mid")}
    known = [v["mid"] for v in list(st.get("sent", {}).values()) + list(st.get("plans_sent", {}).values()) if (v.get("mid") or 0) > 0]
    lo = max(1, min(known) - 30) if known else 1
    hi = tg.send(HELP)  # свежая памятка — верхняя граница, её не трогаем
    if not hi:
        return
    deleted = 0
    for m in range(lo, hi):
        if m in keep:
            continue
        r = tg.call("deleteMessage", {"chat_id": tg.chat, "message_id": m}, quiet=True)
        if r and r.get("ok"):
            deleted += 1
        time.sleep(0.04)
    log(f"Чистка: номера {lo}–{hi - 1}, оставлено {len(keep)}, удалено {deleted}")


def purge_gov(st, cfg, tg):
    """Удаляет из группы всё по государственным тендерам Prozorro (карточки, планы, ответы, итоги)
    и служебные сообщения; оставляет только карточки коммерческих и донорских тендеров.
    Только если бот не администратор (иначе по диапазону номеров можно задеть сообщения людей)."""
    me = tg.call("getMe", {})
    bot_id = ((me or {}).get("result") or {}).get("id")
    mem = tg.call("getChatMember", {"chat_id": tg.chat, "user_id": bot_id}) if bot_id else None
    info = (mem or {}).get("result") or {}
    if not info or info.get("status") in ("administrator", "creator"):
        tg.send("⚠️ Не стал чистить группу: бот — администратор и мог бы удалить сообщения людей. Уберите у бота права администратора и повторите.")
        return
    keep = {v["mid"] for v in st.get("comm_sent", {}).values() if v.get("mid")}
    gov = {v["mid"] for v in list(st.get("sent", {}).values()) + list(st.get("plans_sent", {}).values()) if v.get("mid")}
    known = [x for x in gov | keep if x > 0]
    lo = max(1, min(known) - 30) if known else 1
    hi = tg.send(HELP)  # свежая памятка — верхняя граница, её не трогаем
    if not hi:
        return
    deleted, gov_left = 0, 0
    for m in range(lo, hi):
        if m in keep:
            continue
        r = tg.call("deleteMessage", {"chat_id": tg.chat, "message_id": m}, quiet=True)
        if r and r.get("ok"):
            deleted += 1
        elif m in gov:
            gov_left += 1
        time.sleep(0.04)
    for store in ("sent", "plans_sent"):
        for v in st.get(store, {}).values():
            v["final"] = True
            v["mid"] = None
    log(f"Чистка гос.: номера {lo}–{hi - 1}, оставлено {len(keep)}, удалено {deleted}, гос. не удалось {gov_left}")
    msg = f"🧹 Удалил {deleted} сообщений по государственным тендерам Prozorro и служебных. Prozorro больше не проверяется — только коммерческие и донорские тендеры."
    if gov_left:
        msg += (f"\n\n{gov_left} {plural(gov_left, 'карточку', 'карточки', 'карточек')} Prozorro удалить не получилось: "
                "Telegram не даёт боту удалять сообщения старше 48 часов. Их нужно удалить вручную (долгое нажатие → Удалить) "
                "или временно сделать бота администратором и запустить режим purge_gov ещё раз.")
    tg.send(msg)


def webhook_mode(st, tg, on):
    """Включить/выключить приёмник на Vercel (мгновенные кнопки). Адрес — файл webhook_url.txt в корне репозитория."""
    key = os.environ.get("INBOX_KEY", "")
    try:
        url = open(os.path.join(HERE, "webhook_url.txt"), encoding="utf-8").read().strip()
    except OSError:
        url = ""
    if on:
        if not (url.startswith("https://") and key):
            tg.send("⚠️ Приёмник не включён: нужен файл <code>webhook_url.txt</code> с адресом и секрет INBOX_KEY (см. README).")
            return
        r = tg.call("setWebhook", {"url": url, "secret_token": hashlib.sha256(("tg:" + key).encode()).hexdigest(),
                                   "allowed_updates": ["message", "callback_query"], "drop_pending_updates": False})
        st["tg_webhook"] = bool(r and r.get("ok"))
        tg.send("⚡️ Кнопки теперь срабатывают за ~1 минуту." if st["tg_webhook"] else "⚠️ Telegram не принял адрес приёмника — см. журнал запуска.")
    else:
        r = tg.call("deleteWebhook", {"drop_pending_updates": False})
        st["tg_webhook"] = not (r and r.get("ok"))
        tg.send("Приёмник выключен, кнопки снова обрабатываются при обычной проверке (до 15 минут)."
                if not st["tg_webhook"] else "⚠️ Не удалось выключить приёмник — см. журнал запуска.")
    log("webhook:", st["tg_webhook"])


# ---------------------------------------------------------------- main

def main():
    mode = (sys.argv[1] if len(sys.argv) > 1 else os.environ.get("MODE") or "check").strip()
    if mode == "probe":  # диагностика: что площадка отвечает боту (только в журнал, память не трогаем)
        for u in [x.strip() for x in os.environ.get("ARG", "").split(",") if x.strip()]:
            try:
                req = urllib.request.Request(u, headers={"User-Agent": UA, "Accept": "text/html"})
                with urllib.request.urlopen(req, timeout=60) as r:
                    b = r.read()
                    print("PROBE", u, r.status, len(b), dict(r.headers))
            except urllib.error.HTTPError as e:
                print("PROBE", u, e.code, dict(e.headers or {}))
                print((e.read() or b"")[:1500].decode("utf-8", "replace"))
            except Exception as e:
                print("PROBE", u, "ERR", repr(e))
        return
    start = now_ts()
    RUN["start"] = start
    tg = TG()
    cfg = load_config()
    try:
        st = load_state()
    except StateCorrupt as e:
        log(str(e))
        tg.send("🆘 Память бота тендеров повреждена — бот остановлен, чтобы не прислать всё заново и не затереть её. "
                "Проверьте ветку <code>state</code> в репозитории (прошлая версия памяти — в ветке <code>state-prev</code>).")
        sys.exit(1)
    RUN["st"], RUN["saved"] = st, now_ts()
    if CFG_ERRORS:
        alert_once(st, tg, "cfg-rx", "⚠️ В config.json ошибка в словах для поиска — эти слова пропущены, остальное работает:\n<code>"
                   + esc("\n".join(CFG_ERRORS)[:800]) + "</code>", 24)
    if not st.get("mig_supply_0312"):
        st["mig_supply_0312"] = True
        for k in ("etf5c9b9f659014cde99e5cb94f95a9fde", "ml056855bab69cefc1dfdb"):
            st.get("comm_sent", {}).pop(k, None)
        # пересмотреть открытые тендеры: раньше поставка отсеивалась, теперь приходит с пометкой
        for src in ("etender", "zakupivli"):
            (st.get(src) or {}).pop("seen", None)
        ms = st.get("mail") or {}
        if ms.get("last_uid"):
            ms["last_uid"] = min(int(ms["last_uid"]), 7)   # перечитать письмо «Столичний млин»
        (st.get("commercial") or {}).pop("last", None)
    if mode == "places":
        now = datetime.now(timezone.utc)
        for pref, store in (("c", st.get("comm_sent", {})), ("t", st.get("sent", {}))):
            for k, r in store.items():
                end = parse_dt(r.get("end")) if isinstance(r, dict) and r.get("end") else None
                if not isinstance(r, dict) or not r.get("title") or (end and end < now) or (not end and now_ts() - (r.get("at") or 0) > 45 * 86400):
                    continue
                old, new = r.get("place"), dict(r)
                try:
                    if pref == "t":
                        t = fetch_tender(k)
                        gov_place(new, t, cfg)
                    else:
                        t = crm_refetch(k, new)
                        new["place"], new["place_kind"] = crm_place(t, cfg)
                        new["places"] = t.get("_places")
                except Exception as e:
                    log("МЕСТА", r.get("tid"), "ошибка", type(e).__name__, e)
                    continue
                log("МЕСТА", r.get("tid"), "|", short(r["title"], 70), "\n   было:", old, "\n   стало:", new.get("place"), new.get("place_kind"), "\n   все:", new.get("places"),
                    "\n   документы:", len(t.get("_docs") or []), [len(x) for x in (t.get("_doc_cache") or {}).values()])
                if not t.get("_docs"):
                    log("      описание:", short(re.sub(r"<[^>]+>", " ", str(t.get("description") or "")), 1500), "|", [short(x[1], 300) for x in t.get("_texts") or []])
                if place_score(new.get("place")) < 3 or "другие объекты" in (new.get("place") or "") and not re.search("[а-яіїєґ]", " ".join(new.get("places") or [])):
                    for u, x in (t.get("_doc_cache") or {}).items():
                        hit = [short(l, 160) for l in x.split("\n") if re.search(r"(?i)адрес|місц|address|location|oblast|street|обл|вул\.|м\. ", l)][:25]
                        log("      ", u[-34:], hit)
        return
    if mode == "where":
        CFG_LOGIN["on"] = CFG_LOGIN["on"] or os.environ.get("ETENDER_TRY_LOGIN") == "1"  # разовая проверка входа  # где объект: arg — ссылки Zakupivli.Pro или id E-Tender через запятую (только в журнал)
        for a in [x.strip() for x in os.environ.get("ARG", "").split(",") if x.strip()]:
            try:
                if "zakupivli.pro" in a:
                    page = http(a, headers={"Accept": "text/html"}, timeout=40).decode("utf-8", "replace")
                    d = zakupivli_parse_detail(page)
                    t = {"_texts": [("страница тендера", d["text"])], "_docs": d["docs"]}
                    log("  ссылки на файлы:", sorted(set(re.findall(r'href="([^"]*(?:files|download|document|attach)[^"]*)"', page, re.I)))[:10])
                    raw = page.replace('\\"', '"').replace("\\/", "/")
                    log("  url в данных:", sorted(set(u for u in re.findall(r'https?://[^"\s<>\\]+', raw)
                                                       if re.search(r"(?i)file|doc|\.pdf|\.xlsx?|\.docx?|\.zip|storage|blob|s3", u)))[:15])
                    for m in re.finditer(r'"(?:documents|files|attachments)"\s*:\s*(\[[^\]]{0,600})', raw):
                        log("  поле:", m.group(0)[:600])
                    log("  текст:", " | ".join(l for l in d["text"].split("\n") if re.search(r"(?i)кВт|Вт\b|документ|файл|кошторис|панел|інвертор|акумулят", l))[:1500])
                else:
                    a = a.split("id=")[-1]
                    d = etender_get(a)
                    log(f"E-Tender вход: {'да' if ETENDER_AUTH['token'] else 'нет — ' + ETENDER_AUTH['err']}; "
                        f"документов в тендере: {len(d.get('documents') or [])}, в лотах: {sum(len(l.get('documents') or []) for l in d.get('lots') or [])}")
                    for doc in (d.get("documents") or []) + [x for l in d.get("lots") or [] for x in (l.get("documents") or [])]:
                        log("  файл:", json.dumps({k: v for k, v in doc.items() if isinstance(v, (str, int)) and "token" not in k.lower()}, ensure_ascii=False)[:400])
                    t = {"description": d.get("description"),
                         "_texts": [("условия поставки", " ".join(str(l.get("incotermsDescription") or "") for l in d.get("lots") or []))],
                         "_docs": _walk_doc_urls([d.get("documents"), [l.get("documents") for l in d.get("lots") or []]], [])}
                place, src, checked = locate_object(t, cfg)
                v = work_volume(t, cfg)
                log("ОБЪЁМ", re.sub(r"<[^>]+>", "", volume_line(v)))
                for u, d in (t.get("_doc_cache") or {}).items():
                    hits = re.findall(r"[^\n]{0,60}(?:кВт|kW|Вт|панел|модул|інвертор|акумулятор)[^\n]{0,60}", d, re.I)[:8]
                    log("  файл", u[-40:], "символов", len(d), "|", " || ".join(h.strip() for h in hits)[:900])
                log(f"ГДЕ {a}: {place or '—'} | {src or ''} | документов {len(t.get('_docs') or [])}, прочитано {checked}, home={is_home(t, cfg)}")
            except Exception as e:
                log("ГДЕ", a, "ошибка:", type(e).__name__, e)
        return
    if mode == "help":
        tg.send(HELP)
        return
    if mode == "delete":
        # тихо удалить сообщения бота по номерам из arg (через запятую)
        for m in [x.strip() for x in os.environ.get("ARG", "").split(",") if x.strip().isdigit()]:
            r = tg.call("deleteMessage", {"chat_id": tg.chat, "message_id": int(m)}, quiet=True)
            log("Удаление", m, bool(r and r.get("ok")))
            for v in st.get("comm_sent", {}).values():
                if v.get("mid") == int(m):
                    v["mid"] = None
                    v["final"] = True
        save_state(st)
        return
    if mode == "docs":
        mid = tg.send(DOCS)
        if mid:
            tg.call("pinChatMessage", {"chat_id": tg.chat, "message_id": mid, "disable_notification": True}, quiet=True)
        return
    if mode == "test":
        tg.send("✅ Бот тендеров Solaris на связи. Тендеры будут приходить сюда.")
        return
    if mode == "status":
        tg.send(status_text(st))
        return
    if mode == "cleanup":
        cleanup(st, cfg, tg, os.environ.get("ARG", ""))
        save_state(st)
        return
    if mode == "setplace":  # вручную: arg «номер тендера = адрес объекта | откуда», затем карточка обновляется
        arg = os.environ.get("ARG", "")
        tid, _, rest = arg.partition("=")
        place, _, src = rest.partition("|")
        for key, rec in st.get("comm_sent", {}).items():
            if rec.get("tid") == tid.strip():
                rec["place_manual"], rec["place_src"] = place.strip(), (src.strip() or "документация (вручную)")
        relocate(st, cfg, tg, tid.strip())
        save_state(st)
        return
    if mode == "relocate":
        relocate(st, cfg, tg, os.environ.get("ARG", ""))
        save_state(st)
        return
    if mode == "refresh":
        refresh(st, cfg, tg)
        save_state(st)
        return
    if mode == "purge_gov":
        purge_gov(st, cfg, tg)
        save_state(st)
        return
    if mode == "purge":
        purge(st, cfg, tg)
        return
    if mode == "open":
        load_rates()
        try:
            crm_pull(st, tg)
        except Exception as e:
            log("CRM, решения:", e)
        requeue_open(st)
        send_digest(st, cfg, tg, force=True)
        save_state(st)
        return
    if mode == "weekly":
        weekly_report(st, cfg, tg, force=True)
        return
    if mode == "setup":
        tg.call("setMyCommands", {"commands": [{"command": "status", "description": "Состояние и сколько найдено"},
                                                 {"command": "help", "description": "Памятка"}]})
        tg.call("setMyDescription", {"description": "Тендеры на СЭС, панели, инверторы, АКБ и резервное питание для Solaris."})
        tg.send("⚙️ Меню бота обновлено.")
        return

    if mode == "cmd":  # быстрый запуск от приёмника: только кнопки и команды, без проверки площадок
        handle_commands(st, tg, cfg)
        save_state(st)
        return
    if mode in ("webhook", "webhook-off"):
        webhook_mode(st, tg, mode == "webhook")
        save_state(st)
        return

    if mode == "commercial":  # проверить коммерческие площадки сейчас, не дожидаясь часа
        st.setdefault("commercial", {})["last"] = 0
    handle_commands(st, tg, cfg)
    if chat_moved(st, tg) is None:  # в новой группе бота ещё нет: тендеры не читаем, чтобы они не потерялись
        save_state(st)
        return
    if tg.token and not tg.chat:
        # айди группы ещё не задан: только отвечаем на /id, тендеры не трогаем, чтобы не «потерять» их
        log("TELEGRAM_CHAT_ID не задан — напишите /id в группе и добавьте айди в секреты")
        save_state(st)
        return
    load_rates()
    # сторож: между запусками был большой перерыв (например, истёк токен cron-job.org)
    gap = now_ts() - st.get("last_run", now_ts())
    if gap > 3 * 3600:
        alert_once(st, tg, "gap", f"⏸ Бот тендеров не запускался {gap / 3600:.0f} ч. Проверьте задание в cron-job.org и запуски в GitHub → Actions.", 6)
    pz = st.setdefault("prozorro", {})
    if cfg.get("prozorro_enabled", True):
        prozorro_run(st, cfg, tg, start, pz)
    elif cfg.get("prozorro_market"):
        # госзакупки не присылаются, но читаются: кто в Одесской области выигрывает СЭС и по какой цене
        prozorro_run(st, dict(cfg, _silent=True, plans={"enabled": False}), tg, start, pz)
    try:
        commercial_scan(st, cfg, tg)
    except Exception:
        log("Коммерческие:", traceback.format_exc())
    try:
        mail_scan(st, cfg, tg)
        st.setdefault("mail", {})["fails"] = 0
    except imaplib.IMAP4.error as e:
        log("Почта:", e)
        alert_once(st, tg, "mail-auth", f"⚠️ Не получается войти в Gmail ({esc(str(e)[:150])}). Проверьте секреты MAIL_USER и MAIL_APP_PASSWORD — возможно, пароль приложения отозван.", 24)
    except Exception:
        m = st.setdefault("mail", {})
        m["fails"] = m.get("fails", 0) + 1
        log("Почта:", traceback.format_exc())
        if m["fails"] == 3:  # один раз за сбой
            alert_once(st, tg, "mail-down", "⚠️ Не получается прочитать почту с рассылками тендеров 3 раза подряд.", 24)
    reminders(st, cfg, tg)
    try:
        crm_pull(st, tg)
    except Exception:
        log("CRM, решения:", traceback.format_exc()[-400:])
    try:
        send_digest(st, cfg, tg)
    except Exception:
        log("Сводка областей:", traceback.format_exc())
    try:
        weekly_report(st, cfg, tg)
    except Exception:
        log("Сводка:", traceback.format_exc())
    handle_commands(st, tg, cfg)
    st["last_run"] = now_ts()
    prune(st)
    try:
        crm_enrich(st, cfg)
        crm_gov_places(st, cfg)
    except Exception:
        log("CRM, поля:", traceback.format_exc()[-400:])
    try:
        crm_sync(st)
    except Exception as e:  # сбой CRM не мешает боту; не ушло — уйдёт в следующий раз
        log("CRM:", e)
        alert_once(st, tg, "crm-sync", f"⚠️ Тендеры не передаются в CRM ({esc(str(e)[:150])}).", 24)
    save_state(st)
    log(f"Готово за {now_ts() - start:.0f} с")


def prozorro_run(st, cfg, tg, start, pz):
    try:
        feed_scan(st, cfg, start + FEED_BUDGET_SEC)
        if pz.get("fails", 0) >= 3:
            tg.send("✅ Prozorro снова отвечает, тендеры проверяются.")
        pz["fails"] = 0
    except Exception as e:
        pz["fails"] = pz.get("fails", 0) + 1
        log("Лента Prozorro:", traceback.format_exc())
        if pz["fails"] == 3:  # один раз за сбой
            alert_once(st, tg, "prozorro-down", f"⚠️ Prozorro не отвечает {pz['fails']} {plural(pz['fails'], 'проверку', 'проверки', 'проверок')} подряд ({esc(str(e)[:200])}). Пропущенные тендеры подтянутся, когда заработает.", 6)
    try:
        process_queue(st, cfg, tg, start + RUN_BUDGET_SEC)
    except Exception:
        log(traceback.format_exc())
        alert_once(st, tg, "queue-crash", f"🐞 Ошибка в боте тендеров:\n<code>{esc(traceback.format_exc()[-900:])}</code>", 6)
    if (cfg.get("plans") or {}).get("enabled"):
        try:
            plans_feed_scan(st, cfg, min(now_ts() + 60, start + RUN_BUDGET_SEC))
            process_plans(st, cfg, tg, start + RUN_BUDGET_SEC + 60)
        except Exception:
            log("Планы:", traceback.format_exc())
            alert_once(st, tg, "plans-crash", f"🐞 Ошибка в модуле планов закупок:\n<code>{esc(traceback.format_exc()[-700:])}</code>", 12)
    cu = pz.get("caught_up_at")
    if cu and now_ts() - cu > 3 * 3600 and not pz.get("backfill"):
        alert_once(st, tg, "lagging", "⏸ Бот тендеров отстаёт от Prozorro больше 3 часов. Проверьте запуски в GitHub → Actions.", 6)


if __name__ == "__main__":
    main()
