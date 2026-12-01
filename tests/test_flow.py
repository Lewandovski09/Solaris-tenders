"""Полный цикл без сети: подменяем Prozorro и Telegram."""
import json, os, re, sys, tempfile, time
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ["STATE_DIR"] = tempfile.mkdtemp()
os.environ.pop("TELEGRAM_TOKEN", None)
import tenders as T
_lc = T.load_config
def _load_config_prozorro_on():   # тест проверяет модуль Prozorro, даже если в config.json он выключен
    c = _lc(); c["prozorro_enabled"] = True; c["plans"]["enabled"] = True; c["commercial"] = {}
    return c
T.load_config = _load_config_prozorro_on

real = json.load(open(os.path.join(os.path.dirname(__file__), "real_odesa_2026-11.json")))
for t in real:   # сроки в будущем, чтобы тест не устаревал
    t["tenderPeriod"]["endDate"] = "2099-01-01T10:00:00+02:00"
real[0]["mainProcurementCategory"] = "works"   # остальные — поставка без монтажа или Market
real[2]["mainProcurementCategory"] = "works"
db = {t["id"]: t for t in real}
other = {"id": "f" * 32, "tenderID": "UA-X", "status": "active.tendering", "procurementMethodType": "aboveThreshold",
         "title": "Будівництво сонячної електростанції 1 МВт", "value": {"amount": 25_000_000, "currency": "UAH"},
         "tenderPeriod": {"endDate": "2099-01-01T10:00:00+02:00"},
         "procuringEntity": {"name": "КП Тест", "address": {"region": "Київська область"}}, "items": []}
small = dict(other, id="e" * 32, value={"amount": 300_000, "currency": "UAH"})
db[other["id"]] = other; db[small["id"]] = small
feed_items = [{"id": k, "dateModified": "x", "status": v["status"], "procurementMethodType": v["procurementMethodType"],
               "procuringEntity": v["procuringEntity"]} for k, v in db.items()]
sent_msgs = []
plan_db = {
  "a" * 32: {"id": "a" * 32, "planID": "UA-P-2099-01-01-000001-a", "status": "scheduled",
             "budget": {"description": "Встановлення сонячної електростанції 30 кВт на даху ліцею", "amount": 1500000, "currency": "UAH"},
             "tender": {"procurementMethodType": "aboveThreshold", "tenderPeriod": {"startDate": "2099-03-01T00:00:00+02:00"}},
             "procuringEntity": {"name": "Відділ освіти", "address": {"region": "Одеська область", "locality": "Ізмаїл"}},
             "items": [{"description": "Сонячна електростанція", "classification": {"id": "09332000-5"}}]},
  "b" * 32: {"id": "b" * 32, "planID": "UA-P-2", "status": "scheduled",
             "budget": {"description": "Папір офісний", "amount": 5000},
             "tender": {"procurementMethodType": "belowThreshold"},
             "procuringEntity": {"name": "X", "address": {"region": "Одеська область"}},
             "items": [{"description": "Папір", "classification": {"id": "30197630-1"}}]},
}
plan_feed = [{"id": k, "status": v["status"], "procuringEntity": v["procuringEntity"]} for k, v in plan_db.items()]
calls = {"feed": 0}

def fake_http_json(url, **kw):
    if "/tenders?" in url:
        calls["feed"] += 1
        data = feed_items if calls["feed"] == 1 else []
        return {"data": data, "next_page": {"offset": str(time.time())}}
    if "/plans?" in url:
        return {"data": plan_feed if calls.get("plans", 0) == 0 and not calls.update(plans=1) else [], "next_page": {}}
    if "/plans/" in url:
        return {"data": json.loads(json.dumps(plan_db[url.rsplit("/", 1)[1]]))}
    if "/tenders/" in url:
        return {"data": json.loads(json.dumps(db[url.rsplit("/", 1)[1]]))}
    raise RuntimeError("no net")
T.http_json = fake_http_json
T.TG.send = lambda self, text, buttons=None, chat=None, reply_to=None: sent_msgs.append((text, reply_to)) or len(sent_msgs)

T.main()
st = json.load(open(os.path.join(os.environ["STATE_DIR"], "state.json")))
titles = [m[0].split("\n")[2] for m in sent_msgs]
print("Отправлено:", len(sent_msgs)); [print("  ", x[:90]) for x in titles]
# только Одесская обл., без Prozorro Market: 3 тендера + 1 план (СЕС); киевский, мелкий, Market и «папір» не приходят
assert len(sent_msgs) == 4, len(sent_msgs)
assert sum("План закупки" in m[0] for m in sent_msgs) == 1
assert not any("Deye" in m[0] and "SE-F5" in m[0] for m in sent_msgs)  # Market-тендер на АКБ Deye скрыт
assert not st["queue"]
# второй запуск: тендер отменили, у другого перенесли срок, по третьему итоги
db[real[0]["id"]]["status"] = "cancelled"
db[real[2]["id"]]["tenderPeriod"]["endDate"] = "2099-01-05T10:00:00+02:00"
db[real[4]["id"]]["status"] = "active.awarded"
db[real[4]["id"]]["awards"] = [{"status": "active", "value": {"amount": 290000, "currency": "UAH"}, "suppliers": [{"name": "ТОВ Конкурент"}]}]
db[real[4]["id"]]["bids"] = [{"status": "active"}, {"status": "active"}, {"status": "unsuccessful"}]
calls["feed"] = 0; calls["plans"] = 0; sent_msgs.clear()
T.main()
for m in sent_msgs: print("---\n" + m[0], "\n(ответ на", m[1], ")")
kinds = " ".join(m[0][:3] for m in sent_msgs)
assert "❌" in kinds and "🗓" in kinds and "🏆" in kinds and len(sent_msgs) == 3
# третий запуск: ничего нового — тишина
calls["feed"] = 0; calls["plans"] = 0; sent_msgs.clear(); T.main(); assert not sent_msgs, sent_msgs
print("\nВСЕ ПРОВЕРКИ ПРОШЛИ")

# Telegram недоступен: тендер не теряется, уходит при следующем запуске
import importlib, tempfile as _tf
os.environ["STATE_DIR"] = _tf.mkdtemp()
importlib.reload(T)
T.load_config = _load_config_prozorro_on
T.http_json = fake_http_json
T.STATE_FILE = os.path.join(os.environ["STATE_DIR"], "state.json")
down = {"on": True}
def flaky_send(self, text, buttons=None, chat=None, reply_to=None):
    if down["on"]:
        return None
    sent_msgs.append((text, reply_to)); return len(sent_msgs)
T.TG.send = flaky_send
os.environ["TELEGRAM_TOKEN"] = "x"; os.environ["TELEGRAM_CHAT_ID"] = "-1"
T.TG.call = lambda self, m, p: {"ok": True, "result": []}
for t in real:
    t["status"] = "active.tendering"; t.pop("awards", None)
calls["feed"] = 0; calls["plans"] = 0; sent_msgs.clear(); T.main(); assert not sent_msgs, sent_msgs
st = json.load(open(T.STATE_FILE)); assert len(st["queue"]) >= 3 and not st["sent"], (len(st["queue"]), len(st["sent"]))
down["on"] = False; calls["feed"] = 0; calls["plans"] = 0; T.main()
assert len(sent_msgs) == 4, len(sent_msgs)
print("Сбой Telegram: тендеры дождались следующего запуска — ОК")

# Кнопки: голос, «взял себе», повторное нажатие снимает отметку
st = json.load(open(T.STATE_FILE))
tid = next(k for k, v in st["sent"].items() if v.get("home"))
edits = []
class FakeTG:
    chat = "-1"
    def call(self, m, p, quiet=False):
        edits.append((m, p)); return {"ok": True}
g = FakeTG()
def press(act, first):
    T.handle_vote(st, g, {"id": "1", "data": f"v:{act}:t{tid[:16]}", "from": {"first_name": first},
                          "message": {"chat": {"id": -1}, "message_id": 5}})
press("y", "Георгий"); press("n", "Иван"); press("y", "Олег")
v = st["sent"][tid]["votes"]
assert v["y"] == ["Георгий", "Олег"] and v["n"] == ["Иван"], v
kb = [e for e in edits if e[0] == "editMessageReplyMarkup"][-1][1]["reply_markup"]["inline_keyboard"]
print("Кнопки после нажатий:", [b["text"] for row in kb for b in row])
assert len(kb) == 2 and len(kb[1]) == 2      # только «Открыть» и две кнопки
press("n", "Георгий"); assert st["sent"][tid]["votes"]["y"] == ["Олег"] and "Георгий" in st["sent"][tid]["votes"]["n"]
press("n", "Георгий"); assert "Георгий" not in st["sent"][tid]["votes"]["n"]
press("o", "Георгий")  # старая кнопка «Взял себе» на старых сообщениях не ломает бота
# Сводка недели
out = []
class G2:
    def send(self, text, *a, **k): out.append(text)
st["sent"][tid]["award"] = {"name": "ТОВ Конкурент", "amount": 290000, "exp": 358324, "bids": 3, "at": time.time()}
T.weekly_report(st, T.load_config(), G2(), force=True)
print("\n" + re.sub(r"<[^>]+>", "", out[0]))
assert "ТОВ Конкурент" in out[0] and "-19%" in out[0]
print("\nКнопки и сводка — ОК")

# Чистая поставка без монтажа не приходит, поставка с монтажом и работы — приходят
cfg = T.load_config()
def mk(title, cat, cpv="09331200-0"):
    return {"title": title, "mainProcurementCategory": cat, "procurementMethodType": "aboveThreshold",
            "value": {"amount": 500000, "currency": "UAH"}, "procuringEntity": {"address": {"region": "Одеська область"}},
            "items": [{"description": title, "classification": {"id": cpv}}]}
assert not T.match_tender(mk("Сонячні панелі 450 Вт", "goods"), cfg)[0]
assert T.match_tender(mk("Придбання та встановлення сонячних панелей", "goods"), cfg)[0]
assert T.match_tender(mk("Сонячна електростанція", "works"), cfg)[0]
assert not T.match_tender(mk("Інвертор гібридний Deye 10 кВт", "goods", "31150000-2"), cfg)[0]
print("Поставка без монтажа отсекается — ОК")
