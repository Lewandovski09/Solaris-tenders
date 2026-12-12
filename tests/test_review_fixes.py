"""Регрессии из проверки 12.12.2026: сводка с письмами без бюджета, кнопки голосования,
даты (год в январе, летнее время), деление длинных сообщений, повреждённая память."""
import os, sys, tempfile, json, re
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ["STATE_DIR"] = tempfile.mkdtemp()
from datetime import datetime, timedelta, timezone
from unittest import mock
import tenders as T

cfg = T.load_config()
cfg["digest"] = {"enabled": True, "hour": 9}


class TG:
    token, chat, dry, sent_now = "x", "-100", False, 0
    def __init__(self, fail_at=None):
        self.sent, self.calls, self.fail_at = [], [], fail_at
    def send(self, text, buttons=None, chat=None, reply_to=None):
        if self.fail_at is not None and len(self.sent) == self.fail_at:
            self.fail_at = None
            return None
        self.sent.append(text)
        return len(self.sent)
    def call(self, method, payload, quiet=False):
        self.calls.append((method, payload))
        return {"ok": True}


# 1. сводка: письмо из рассылки без поля budget (так лежат записи в памяти с 10.12) — раньше KeyError
end = (datetime.now(timezone.utc) + timedelta(days=5)).isoformat()
st = {"digest": {"queue": [
    {"cat": "☀️ СЭС", "title": "Монтаж СЕС", "url": "https://mail/1?a=1&b=\"2\"", "src": "рассылка x.ua",
     "where": "Київ", "end": None, "est": None, "kind": ""},                       # старая запись: нет budget/who/at
    {"cat": "🔋 АКБ", "title": "АКБ 10 кВт·год", "url": "https://a/2", "src": "E-Tender", "where": "Львів",
     "end": end, "budget": "100 000 грн", "who": "ТОВ", "est": 2500, "kind": "supply"},
    {"cat": "☀️ СЭС", "title": "Старая из рассылки", "url": "https://a/3", "src": "рассылка", "where": "—",
     "end": None, "at": T.now_ts() - 8 * 86400},                                    # старше недели — выпадает
]}}
tg = TG()
T.send_digest(st, cfg, tg, force=True)
assert len(tg.sent) == 1 and "Монтаж СЕС" in tg.sent[0] and "АКБ 10" in tg.sent[0], tg.sent
assert "Старая из рассылки" not in tg.sent[0]
assert "Бюджет: не указан" in tg.sent[0]
assert 'href="https://mail/1?a=1&amp;b=&quot;2&quot;"' in tg.sent[0]       # кавычка в ссылке экранирована
assert st["digest"]["queue"] == []

# 1b. сводка из нескольких частей: вторая не ушла — первая при повторе не повторяется
q = [{"cat": "☀️ СЭС", "title": f"Тендер {i} " + "х" * 150, "url": f"https://a/{i}", "src": "E-Tender",
      "where": "Київ", "end": end, "budget": None} for i in range(60)]
st = {"digest": {"queue": [dict(x) for x in q]}}
tg = TG(fail_at=1)
T.send_digest(st, cfg, tg, force=True)
assert len(tg.sent) == 1
left = len(st["digest"]["queue"])
assert 0 < left < 60
T.send_digest(st, cfg, tg, force=True)
assert st["digest"]["queue"] == []
titles = re.findall(r"Тендер (\d+) ", "".join(tg.sent))
assert sorted(map(int, titles)) == list(range(60)), titles          # каждый ровно один раз

# 1c. запись в сводку из письма теперь с budget/who/at
st, tg = {}, TG()
raw = ("From: Tenders <info@tender.example.ua>\r\nSubject: =?utf-8?b?" +
       __import__("base64").b64encode("Нові тендери".encode()).decode() + "?=\r\nContent-Type: text/plain; charset=utf-8\r\n\r\n"
       "Монтаж сонячної електростанції 50 кВт, Київська область\r\n").encode()
with mock.patch.object(T, "mail_items", return_value=[("Монтаж сонячної електростанції 50 кВт", "Київська область", "https://t/1")]):
    res, n = T._mail_one(st, cfg, tg, raw)
assert res == "ok"
assert st["digest"]["queue"], st
for x in st["digest"]["queue"]:
    assert "budget" in x and "who" in x and "at" in x

# 2. кнопки: у двух тендеров Zakupivli одинаковые первые 16 символов — голос не должен уйти в чужой
st = {"comm_sent": {"zkR-UA-2026-12-01-000123": {"mid": 10, "url": "https://a/123", "tid": "A"},
                    "zkR-UA-2026-12-01-000456": {"mid": 11, "url": "https://a/456", "tid": "B"}}}
ka, kb = (T.cb_key(k) for k in st["comm_sent"])
assert ka != kb and len("v:y:" + ka) <= 64
assert T.find_by_key(st, kb)[0] == "zkR-UA-2026-12-01-000456"
# старые кнопки (префикс) — ищем по сообщению, которое нажали
old = "c" + "zkR-UA-2026-12-01-000456"[:16]
assert T.find_by_key(st, old, 11)[0] == "zkR-UA-2026-12-01-000456"
tg = TG()
cq = {"id": "1", "data": f"v:y:{kb}", "from": {"id": 7, "first_name": "Иван"}, "message": {"message_id": 11, "chat": {"id": -100}}}
T.handle_vote(st, tg, cq)
assert st["comm_sent"]["zkR-UA-2026-12-01-000456"]["votes"]["y"] == ["Иван"]
assert "votes" not in st["comm_sent"]["zkR-UA-2026-12-01-000123"]
# второй Иван (другой id) — голос добавляется, а не снимает первый
T.handle_vote(st, tg, dict(cq, **{"from": {"id": 8, "first_name": "Иван"}}))
assert st["comm_sent"]["zkR-UA-2026-12-01-000456"]["votes"]["y"] == ["Иван", "Иван"]
T.handle_vote(st, tg, cq)  # повторное нажатие первого — снимает только его голос
assert st["comm_sent"]["zkR-UA-2026-12-01-000456"]["votes"]["y"] == ["Иван"]
# кнопка «Открыть» у карточки B ведёт на B
kb_markup = [p for m, p in tg.calls if m == "editMessageReplyMarkup"][-1]["reply_markup"]["inline_keyboard"]
assert kb_markup[0][0]["url"] == "https://a/456"

# 3. даты
class FakeDT(datetime):
    @classmethod
    def now(cls, tz=None):
        return datetime(2027, 1, 5, 12, 0, tzinfo=T.KYIV).astimezone(tz) if tz else datetime(2027, 1, 5, 12, 0)
with mock.patch.object(T, "datetime", FakeDT):
    d = T.parse_ua_date("28 груд. 11:00")
    assert (d.year, d.month, d.day) == (2026, 12, 28), d          # прошлый декабрь, а не 2027
    d = T.parse_ua_date("3 лют. 10:00")
    assert (d.year, d.month) == (2027, 2), d
# SmartTender из письма, лето: 10:00 по Киеву = 07:00 UTC
assert T._st_dt("15.07.2026 10:00") == datetime(2026, 7, 15, 7, 0, tzinfo=timezone.utc)
assert T._st_dt("15.01.2026 10:00") == datetime(2026, 1, 15, 8, 0, tzinfo=timezone.utc)
# UNDP: летом Нью-Йорк UTC-4
assert T._undp_deadline("15-Jul-26 10:00 AM (New York time)") == datetime(2026, 7, 15, 14, 0, tzinfo=timezone.utc)
assert T._undp_deadline("15-Dec-26 10:00 AM (New York time)") == datetime(2026, 12, 15, 15, 0, tzinfo=timezone.utc)
# дата без пояса — считается киевской и сравнивается без TypeError
assert T.parse_dt("2026-12-20T10:00:00") < datetime(2026, 12, 21, tzinfo=timezone.utc)

# 4. длинные сообщения делятся по строкам, теги и &amp; не режутся
lines = [f"<b>Строка {i}</b> &amp; <a href=\"https://x/{i}\">ссылка</a>" for i in range(300)]
text = "<i>начало\n" + "\n".join(lines) + "\nконец</i>"
parts = T.split_html(text)
assert len(parts) > 1 and all(len(p) <= T.TG_LIMIT for p in parts)
for p in parts:
    for tag in ("b", "i", "a"):
        assert len(re.findall(f"<{tag}[ >]", p)) == p.count(f"</{tag}>"), (tag, p[:200], p[-200:])
    assert not re.search(r"&[a-z]*$", p) and "&am\n" not in p
assert re.sub(r"</?i>", "", "\n".join(parts)) == re.sub(r"</?i>", "", text)
huge = "<b>" + "я" * 9000 + "</b>"
assert all(len(p) <= T.TG_LIMIT for p in T.split_html(huge))
assert T.fit_html(text).endswith("…") and len(T.fit_html(text)) <= T.TG_LIMIT

# 5. повреждённая память — остановка, а не «начать с чистого листа»
path = os.path.join(os.environ["STATE_DIR"], "state.json")
open(path, "w").write("{обрыв")
try:
    T.load_state()
    raise SystemExit("ожидалась ошибка StateCorrupt")
except T.StateCorrupt:
    pass
os.remove(path)
assert T.load_state() == {}

# 6. неизвестная валюта не считается по курсу доллара
assert T.to_uah(100, "JPY") is None and T.to_uah(100, "USD") == 100 * T.RATES["USD"]

# 7. Telegram: длинный текст — несколько сообщений, кнопки под первым; 429 на 5 минут — не ждём
import io, urllib.error
real = T.TG.__new__(T.TG)
real.token, real.chat, real.dry, real.sent_now = "t", "-100", False, 0
got = []
def fake_call(method, payload, quiet=False):
    got.append(payload)
    return {"ok": True, "result": {"message_id": 100 + len(got)}}
real.call = fake_call
with mock.patch.object(T, "TG_GAP_SEC", 0):
    mid = real.send(text, [[{"text": "x", "url": "https://x"}]])
assert mid == 101 and len(got) == len(parts) and "reply_markup" in got[0] and "reply_markup" not in got[1]
assert got[1]["reply_to_message_id"] == 101

def http_429(*a, **k):
    raise urllib.error.HTTPError("u", 429, "Too Many", {}, io.BytesIO(b'{"parameters":{"retry_after":300}}'))
tg2 = T.TG.__new__(T.TG); tg2.token = "t"
with mock.patch.object(T, "http_json", http_429), mock.patch.object(T.time, "sleep") as sl:
    assert tg2.call("sendMessage", {}) is None
    assert not sl.called                                        # 5 минут не ждём — откладываем

# 8. http(): 403 не повторяем, 503 повторяем
calls = []
def opener(code):
    def f(req, timeout=None):
        calls.append(code)
        raise urllib.error.HTTPError("u", code, "x", {}, io.BytesIO(b""))
    return f
for code, n in ((403, 1), (503, 3)):
    calls.clear()
    with mock.patch.object(T.urllib.request, "urlopen", opener(code)), mock.patch.object(T.time, "sleep"):
        try:
            T.http("https://x", retries=3)
        except urllib.error.HTTPError:
            pass
    assert len(calls) == n, (code, calls)

print("Исправления после проверки — ОК")
