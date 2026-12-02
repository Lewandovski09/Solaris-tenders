"""Итоги и рынок: тихий режим Prozorro (ничего не присылает, копит победителей Одесской области),
итоги E-Tender и Zakupivli.Pro по присланным карточкам, итоги ПРООН, сводка недели."""
import json, os, sys, tempfile, time
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ["STATE_DIR"] = tempfile.mkdtemp()
os.environ.pop("TELEGRAM_TOKEN", None)
import tenders as T

cfg = T.load_config()
cfg["prozorro_enabled"] = False
cfg["prozorro_market"] = True
cfg["commercial"] = {"interval_min": 60, "results": True, "undp_awards": True}

real = json.load(open(os.path.join(os.path.dirname(__file__), "real_odesa_2026-11.json")))
t0 = json.loads(json.dumps(real[0]))
t0["mainProcurementCategory"] = "works"
t0["status"] = "active.awarded"
t0["tenderPeriod"]["endDate"] = "2026-11-01T10:00:00+02:00"
t0["awards"] = [{"status": "active", "suppliers": [{"name": "ТОВ Сонячний Конкурент"}], "value": {"amount": 900000, "currency": "UAH"}}]
t0["bids"] = [{"status": "active"}, {"status": "active"}, {"status": "unsuccessful"}]
db = {t0["id"]: t0}
feed = [{"id": t0["id"], "status": t0["status"], "procurementMethodType": t0["procurementMethodType"], "procuringEntity": t0["procuringEntity"]}]

def fake_http_json(url, **kw):
    if "/tenders?" in url:
        data, feed[:] = list(feed), []
        return {"data": data, "next_page": {"offset": str(time.time())}}
    if "/tenders/" in url:
        return {"data": json.loads(json.dumps(db[url.rsplit("/", 1)[1]]))}
    raise RuntimeError(url)

et_detail = {"result": {"isClosed": True, "bids": [{"orgName": "A"}, {"orgName": "B"}],
                        "lots": [{"awards": [{"status": 7, "orgName": "ТОВ \"СОЛ ЮНІОН\"", "amount": 384568.46,
                                              "value": {"currency": {"code": "UAH"}}},
                                             {"status": 2, "orgName": "ФОП Інший", "amount": 261258}]}]}}
zk_page = "<div>Очікувана вартість</div><div>не визначено</div><div>Завершена</div><div>Учасники</div><div>Ця інформація недоступна</div>"
undp_awards = ("<html>" + "".join(
    f'<div class="contractsTable__row"><div><h3>{title}</h3></div>'
    f'<div class="contractsTable__category"><span class="contractsTable__category__title">Contract Reference Number: </span> {ref}</div>'
    f'<div class="contractsTable__category"><span class="contractsTable__category__title">UNDP Office: </span> Ukraine - UKRAINE</div>'
    f'<div class="contractsTable__category"><span class="contractsTable__category__title">Name of Contractor: </span> {who}</div>'
    f'<div class="contractsTable__category"><span class="contractsTable__category__title">Contract Amount in USD: </span> $ {amt}</div>'
    f'<div class="contractsTable__category"><span class="contractsTable__category__title">Description of Contract: </span> {title}</div></div>'
    for title, ref, who, amt in [
        ("Installation of hybrid solar power plants for hospitals in Odesa oblast", "10600001/UNDP-UKR-01999", "Energy-Plus LLC", "250,000"),
        ("Purchase of minivans", "10600002/UNDP-UKR-01998", "Talisman LLC", "90,000")]) + "</html>")

def fake_http(url, data=None, headers=None, timeout=30, retries=3):
    if "GetTender" in url:
        return json.dumps(et_detail).encode()
    if "zakupivli.pro" in url:
        return zk_page.encode()
    if "view_awards" in url:
        return undp_awards.encode()
    raise RuntimeError(url)

T.http_json = fake_http_json
T.http = fake_http
sent = []
T.TG.send = lambda self, text, buttons=None, chat=None, reply_to=None: sent.append((text, reply_to)) or len(sent)
tg = T.TG()

# 1. Тихий режим Prozorro: в группу ничего, победитель запомнен
st = {"prozorro": {"offset": "1"}}
T.prozorro_run(st, dict(cfg, _silent=True, plans={"enabled": False}), tg, T.now_ts(), st["prozorro"])
assert not sent, sent
rec = st["sent"][t0["id"]]
assert rec["silent"] and rec["award"]["name"] == "ТОВ Сонячний Конкурент" and rec["award"]["bids"] == 3, rec

# 2. Итоги коммерческих: E-Tender — победитель ответом на карточку; Zakupivli.Pro — «завершена, победителя не показывают»
past = "2026-11-20T10:00:00+02:00"
st["comm_sent"] = {
    "et" + "a" * 32: {"tid": "UA-1", "title": "Гібридна СЕС 30 кВт", "at": T.now_ts(), "mid": 11, "url": "https://biz.e-tender.ua/x", "src": "E-Tender", "end": past},
    "zkR-UA-1": {"tid": "R-UA-1", "title": "Резервне живлення складу", "at": T.now_ts(), "mid": 12, "url": "https://zakupivli.pro/commercial/tenders/r-ua-1", "src": "Zakupivli.Pro", "end": past},
    "unUNDP": {"tid": "UNDP-UKR-01999", "title": "Hybrid solar for hospitals", "at": T.now_ts(), "mid": 13, "url": "https://procurement-notices.undp.org/x", "src": "UNDP Україна (донорская программа)", "end": past},
}
T.commercial_scan(st, cfg, tg)
by_reply = {r: t for t, r in sent}
assert "СОЛ ЮНІОН" in by_reply[11] and "Участников: 2" in by_reply[11] and "Інший" not in by_reply[11], by_reply[11]
assert "завершена" in by_reply[12] and "не показывает" in by_reply[12], by_reply[12]
assert "Energy-Plus" in by_reply[13], by_reply   # итог ПРООН — ответом на карточку
assert len(st["market_awards"]) == 1, st["market_awards"]   # микроавтобусы не по теме
# повторный запуск — без повторов
n = len(sent); st["commercial"]["last"] = 0; T.commercial_scan(st, cfg, tg); assert len(sent) == n

# 3. Сводка недели: победители из всех источников
st["weekly"] = "old"
T.weekly_report(st, cfg, tg, force=True)
rep = sent[-1][0]
print(rep)
assert "Сонячний Конкурент" in rep and "СОЛ ЮНІОН" in rep and "Energy-Plus" in rep and "Кто выигрывает" in rep
assert "Госзакупки по теме" in rep
print("\nИтоги и рынок — ОК")
