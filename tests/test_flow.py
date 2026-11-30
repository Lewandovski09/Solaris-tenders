"""Полный цикл без сети: подменяем Prozorro и Telegram."""
import json, os, sys, tempfile, time
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ["STATE_DIR"] = tempfile.mkdtemp()
os.environ.pop("TELEGRAM_TOKEN", None)
import tenders as T

real = json.load(open(os.path.join(os.path.dirname(__file__), "real_odesa_2026-11.json")))
for t in real:   # сроки в будущем, чтобы тест не устаревал
    t["tenderPeriod"]["endDate"] = "2099-01-01T10:00:00+02:00"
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
calls = {"feed": 0}

def fake_http_json(url, **kw):
    if "/tenders?" in url:
        calls["feed"] += 1
        data = feed_items if calls["feed"] == 1 else []
        return {"data": data, "next_page": {"offset": str(time.time())}}
    if "/tenders/" in url:
        return {"data": json.loads(json.dumps(db[url.rsplit("/", 1)[1]]))}
    raise RuntimeError("no net")
T.http_json = fake_http_json
T.TG.send = lambda self, text, buttons=None, chat=None, reply_to=None: sent_msgs.append((text, reply_to)) or len(sent_msgs)

T.main()
st = json.load(open(os.path.join(os.environ["STATE_DIR"], "state.json")))
titles = [m[0].split("\n")[2] for m in sent_msgs]
print("Отправлено:", len(sent_msgs)); [print("  ", x[:90]) for x in titles]
assert len(sent_msgs) == 5, len(sent_msgs)       # только Одесская обл.: крупный киевский не приходит
assert not st["queue"]
# второй запуск: тендер отменили, у другого перенесли срок, по третьему итоги
db[real[0]["id"]]["status"] = "cancelled"
db[real[2]["id"]]["tenderPeriod"]["endDate"] = "2099-01-05T10:00:00+02:00"
db[real[3]["id"]]["status"] = "active.awarded"
db[real[3]["id"]]["awards"] = [{"status": "active", "value": {"amount": 290000, "currency": "UAH"}, "suppliers": [{"name": "ТОВ Конкурент"}]}]
db[real[3]["id"]]["bids"] = [{"status": "active"}, {"status": "active"}, {"status": "unsuccessful"}]
calls["feed"] = 0; sent_msgs.clear()
T.main()
for m in sent_msgs: print("---\n" + m[0], "\n(ответ на", m[1], ")")
kinds = " ".join(m[0][:3] for m in sent_msgs)
assert "❌" in kinds and "🗓" in kinds and "🏆" in kinds and len(sent_msgs) == 3
# третий запуск: ничего нового — тишина
calls["feed"] = 0; sent_msgs.clear(); T.main(); assert not sent_msgs
print("\nВСЕ ПРОВЕРКИ ПРОШЛИ")

# Telegram недоступен: тендер не теряется, уходит при следующем запуске
import importlib, tempfile as _tf
os.environ["STATE_DIR"] = _tf.mkdtemp()
importlib.reload(T)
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
calls["feed"] = 0; sent_msgs.clear(); T.main(); assert not sent_msgs
st = json.load(open(T.STATE_FILE)); assert len(st["queue"]) >= 5 and not st["sent"], (len(st["queue"]), len(st["sent"]))
down["on"] = False; calls["feed"] = 0; T.main()
assert len(sent_msgs) == 5, len(sent_msgs)
print("Сбой Telegram: тендеры дождались следующего запуска — ОК")
