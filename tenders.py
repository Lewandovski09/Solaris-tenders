#!/usr/bin/env python3
"""Бот тендеров Solaris: ищет тендеры на СЭС, панели, инверторы, АКБ и резервное
питание и шлёт их в группу Telegram.

Источник: Prozorro (открытый API).
Запуск: python tenders.py [check|test|help|status]
Переменные окружения: TELEGRAM_TOKEN, TELEGRAM_CHAT_ID, STATE_DIR (по умолчанию ./state).
"""
import html
import json
import os
import re
import sys
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

KYIV = ZoneInfo("Europe/Kyiv")
HERE = os.path.dirname(os.path.abspath(__file__))
STATE_DIR = os.environ.get("STATE_DIR", os.path.join(HERE, "state"))
STATE_FILE = os.path.join(STATE_DIR, "state.json")
API = "https://public-api.prozorro.gov.ua/api/2.5"
TENDER_URL = "https://prozorro.gov.ua/tender/{}"
UA = "Solaris-tenders-bot/1.0 (+https://github.com)"

RUN_BUDGET_SEC = int(os.environ.get("RUN_BUDGET_SEC", "600"))   # сколько секунд можно работать за запуск
FEED_BUDGET_SEC = 240
ACTIVE_STATUSES = {"active.enquiries", "active.tendering"}
FINAL_STATUSES = {"complete", "cancelled", "unsuccessful"}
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
            if e.code in (404, 410):
                raise
            if e.code == 429:
                time.sleep(10 * (attempt + 1))
                continue
        except Exception as e:  # сеть, таймаут
            last = e
        time.sleep(2 * (attempt + 1))
    raise last


def http_json(url, **kw):
    return json.loads(http(url, **kw).decode("utf-8"))


def parse_dt(s):
    if not s:
        return None
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return None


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

def load_state():
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return {}
    except Exception:
        log("state.json повреждён, начинаю заново:", traceback.format_exc())
        return {"_corrupt": True}


def save_state(st):
    os.makedirs(STATE_DIR, exist_ok=True)
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(st, f, ensure_ascii=False, separators=(",", ":"))
    os.replace(tmp, STATE_FILE)


def load_config():
    with open(os.path.join(HERE, "config.json"), encoding="utf-8") as f:
        c = json.load(f)
    c["_kw"] = [(re.compile(p, re.I), label) for p, label in c["keywords"]]
    c["_ex"] = [re.compile(p, re.I) for p in c["exclude_words"]]
    c["_cat"] = [(name, re.compile(p, re.I), bool(main)) for name, p, main in c.get("categories", [])]
    return c


# ---------------------------------------------------------------- Telegram

class TG:
    def __init__(self):
        self.token = os.environ.get("TELEGRAM_TOKEN", "").strip()
        self.chat = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
        self.dry = not (self.token and self.chat)
        self.sent_now = 0

    def call(self, method, payload):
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
                        wait = json.loads(body)["parameters"]["retry_after"]
                    except Exception:
                        wait = 5
                    time.sleep(wait + 1)
                    continue
                log("Telegram", method, e.code, body[:300])
                return None
            except Exception as e:
                log("Telegram", method, e)
                time.sleep(3)
        return None

    def send(self, text, buttons=None, chat=None, reply_to=None):
        if not self.token or not (chat or self.chat):
            log("[dry-run]\n" + re.sub(r"<[^>]+>", "", text))
            return None
        payload = {"chat_id": chat or self.chat, "text": text[:4090], "parse_mode": "HTML",
                   "disable_web_page_preview": True}
        if buttons:
            payload["reply_markup"] = {"inline_keyboard": buttons}
        if reply_to:
            payload["reply_to_message_id"] = reply_to
            payload["allow_sending_without_reply"] = True
        if self.sent_now:
            time.sleep(1.1)  # не больше ~1 сообщения в секунду в группу
        self.sent_now += 1
        r = self.call("sendMessage", payload)
        if r and r.get("ok"):
            return r["result"]["message_id"]
        return None


def alert_once(st, tg, key, text, every_hours=12):
    al = st.setdefault("alerts", {})
    if now_ts() - al.get(key, 0) < every_hours * 3600:
        return
    al[key] = now_ts()
    tg.send(text)


# ---------------------------------------------------------------- фильтр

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
    return " \n ".join(p for p in head if p).lower(), [i.lower() for i in items if i]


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
    if amount is None:
        return None
    return amount * RATES.get(cur or "UAH", RATES["USD"])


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
    home = is_home(t, cfg)
    amount, cur, _ = tender_value(t)
    uah = to_uah(amount, cur)
    if home:
        if cfg.get("home_min_uah") and (uah or 0) < cfg["home_min_uah"]:
            return False, reasons, home, uah, "сумма ниже порога для Одесской области"
        return True, reasons, home, uah, ""
    if cfg.get("only_home"):
        return False, reasons, home, uah, "не Одесская область"
    if uah is None or uah < cfg["outside_min_uah"]:
        return False, reasons, home, uah, f"не Одесская область и сумма {fmt_money(uah)} меньше {fmt_money(cfg['outside_min_uah'])}"
    return True, reasons, home, uah, ""


# ---------------------------------------------------------------- сообщения

def short(s, n):
    s = re.sub(r"\s+", " ", str(s or "")).strip()
    return s if len(s) <= n else s[: n - 1] + "…"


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
    money = fmt_money(amount, cur)
    if cur and cur != "UAH" and uah:
        money += f" (≈ {fmt_money(uah)})"
    if amount is not None:
        money += " с НДС" if vat else (" без НДС" if vat is False else "")
    lines = [head, "", f"<b>{esc(short(t.get('title'), 300))}</b>", ""]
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
    buttons = [[{"text": "Открыть в Prozorro", "url": TENDER_URL.format(tid)}]]
    return "\n".join(lines), buttons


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
            if it.get("status") not in ACTIVE_STATUSES or it.get("procurementMethodType") in skip:
                continue
            if tid[:16] in checked:
                continue
            reg = (((it.get("procuringEntity") or {}).get("address") or {}).get("region") or "").lower()
            home = any(w in reg for w in cfg["home_region_words"])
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
                        if ok and tid not in sent:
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
    new_end = (t.get("tenderPeriod") or {}).get("endDate")
    if new_end and s.get("end") and new_end != s["end"] and status in ACTIVE_STATUSES:
        a, b = parse_dt(s["end"]), parse_dt(new_end)
        if a and b and abs((b - a).total_seconds()) > 600:
            tg.send(f"🗓 <b>Срок изменён</b>: {title}\nБыло до {fmt_dt(a)}, теперь до <b>{fmt_dt(b)}</b>{days_left(b)}", btn, reply_to=mid)
            s["reminded"] = False
    s["end"] = new_end or s.get("end")
    if status != s.get("st"):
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
    # обновления по старым отправленным, если очередь раздулась
    q = st.get("queue", {})
    if len(q) > 60000:
        log("Очередь слишком большая, обрезаю старое")
        st["queue"] = dict(list(q.items())[-60000:])


# ---------------------------------------------------------------- команды в группе

HELP = """<b>Бот тендеров Solaris</b>

Ищет тендеры на СЭС, солнечные панели, инверторы, АКБ, ДБЖ и резервное питание.

<b>Что присылает</b>
☀️ Новые тендеры по Одесской области (любой суммы) с ярлыком категории; 🔥 — СЭС, панели, гибридные станции и АКБ
🗓 Перенос срока, ❌ отмена, ⚪ не состоялся
🏆 Итоги: кто победил и за сколько (видно цены конкурентов)
⏰ Напоминание за 2 дня до конца приёма предложений

<b>Откуда</b>: Prozorro — все государственные закупки Украины.
Проверка — каждые 15 минут, новые тендеры приходят с задержкой до ~30 минут.

<b>Команды</b>
/status — как работает бот, сколько найдено
/help — эта памятка

Фильтры (коды CPV, слова, пороги) — файл <code>config.json</code> в репозитории."""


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
    active = sum(1 for s in st.get("sent", {}).values() if not s.get("final") and s.get("st") in ACTIVE_STATUSES
                 and (parse_dt(s.get("end")) or datetime.max.replace(tzinfo=timezone.utc)) > datetime.now(timezone.utc))
    return (f"📊 <b>Состояние</b>\n"
            f"Последняя проверка: {fmt_dt(datetime.fromtimestamp(st.get('last_run', now_ts()), timezone.utc))}"
            f"{lag}\nВ очереди на проверку: {len(st.get('queue', {}))}\n"
            f"Найдено сегодня: {stats.get(str(today), 0)}, за 7 дней: {week}\n"
            f"Открытых тендеров из присланных: {active}")


def handle_commands(st, tg):
    if not tg.token:
        return
    off = st.get("tg_offset", 0)
    r = tg.call("getUpdates", {"offset": off, "timeout": 0, "allowed_updates": ["message"]})
    if not r or not r.get("ok"):
        return
    for upd in r["result"]:
        st["tg_offset"] = upd["update_id"] + 1
        msg = upd.get("message") or {}
        chat = str((msg.get("chat") or {}).get("id"))
        text = (msg.get("text") or "").strip()
        if not text.startswith("/"):
            continue
        cmd = text.split()[0].split("@")[0].lower()
        if cmd == "/id":
            tg.send(f"Айди этого чата: <code>{esc(chat)}</code>", chat=chat)
            continue
        if chat != tg.chat:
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


# ---------------------------------------------------------------- main

def main():
    mode = (sys.argv[1] if len(sys.argv) > 1 else os.environ.get("MODE") or "check").strip()
    start = now_ts()
    cfg = load_config()
    st = load_state()
    tg = TG()
    if st.pop("_corrupt", False):
        tg.send("⚠️ Память бота тендеров повреждена, начинаю с чистого листа (могут повториться тендеры за последние дни).")
    if mode == "help":
        tg.send(HELP)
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
    if mode == "setup":
        tg.call("setMyCommands", {"commands": [{"command": "status", "description": "Состояние и сколько найдено"},
                                                 {"command": "help", "description": "Памятка"}]})
        tg.call("setMyDescription", {"description": "Тендеры на СЭС, панели, инверторы, АКБ и резервное питание для Solaris."})
        tg.send("⚙️ Меню бота обновлено.")
        return

    handle_commands(st, tg)
    if tg.token and not tg.chat:
        # айди группы ещё не задан: только отвечаем на /id, тендеры не трогаем, чтобы не «потерять» их
        log("TELEGRAM_CHAT_ID не задан — напишите /id в группе и добавьте айди в секреты")
        save_state(st)
        return
    load_rates()
    pz = st.setdefault("prozorro", {})
    try:
        feed_scan(st, cfg, start + FEED_BUDGET_SEC)
        if pz.get("fails", 0) >= 3:
            tg.send("✅ Prozorro снова отвечает, тендеры проверяются.")
        pz["fails"] = 0
    except Exception as e:
        pz["fails"] = pz.get("fails", 0) + 1
        log("Лента Prozorro:", traceback.format_exc())
        if pz["fails"] >= 3:
            alert_once(st, tg, "prozorro-down", f"⚠️ Prozorro не отвечает {pz['fails']} проверки подряд ({esc(str(e)[:200])}). Пропущенные тендеры подтянутся, когда заработает.", 6)
    try:
        process_queue(st, cfg, tg, start + RUN_BUDGET_SEC)
    except Exception:
        log(traceback.format_exc())
        alert_once(st, tg, "queue-crash", f"🐞 Ошибка в боте тендеров:\n<code>{esc(traceback.format_exc()[-900:])}</code>", 6)
    reminders(st, cfg, tg)
    handle_commands(st, tg)
    # сторож: лента давно не дочитывалась до конца
    cu = pz.get("caught_up_at")
    if cu and now_ts() - cu > 3 * 3600 and not pz.get("backfill"):
        alert_once(st, tg, "lagging", "⏸ Бот тендеров отстаёт от Prozorro больше 3 часов. Проверьте запуски в GitHub → Actions.", 6)
    st["last_run"] = now_ts()
    prune(st)
    save_state(st)
    log(f"Готово за {now_ts() - start:.0f} с")


if __name__ == "__main__":
    main()
