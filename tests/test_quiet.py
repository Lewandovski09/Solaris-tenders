"""Тихий режим: в группу ничего, в CRM всё, сбои — в «Сервис»."""
import os, sys, tempfile
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.update(STATE_DIR=tempfile.mkdtemp(), TELEGRAM_TOKEN="x", TELEGRAM_CHAT_ID="-100/3", GROUP_QUIET="1", ALERT_TOPIC="7", CRM_SYNC_KEY="k")
from datetime import datetime, timedelta, timezone
import tenders as T
T.TG_GAP_SEC = 0
cfg = T.load_config(); cfg["pricing"] = {"enabled": False}
tgc, crm = [], []
def hj(url, data=None, **k):
    if "telegram" in url:
        tgc.append((url.rsplit("/", 1)[-1], data)); return {"ok": True, "result": {"message_id": 900 + len(tgc)}}
    crm.append(data)
    if data.get("picks"):
        return {"ok": True, "rate": 45, "picks": [{"id": T.crm_id("c", "zk1"), "pick": "y", "by": "Г", "at": 5}]}
    return {"ok": True}
T.http_json = hj; T._digest_still_open = lambda x, now: True
T.crm_info_safe = lambda *a: None
end = datetime.now(timezone.utc) + timedelta(days=10)
def tender(title, region):
    return {"title": title, "description": "", "procurementMethodType": "commercial", "value": {}, "procuringEntity": {"name": "ТОВ", "address": {"region": region}},
            "items": [{"description": title, "classification": {"id": "45261215-4"}}]}
tg, st = T.TG(), {}
assert T.chat_moved(st, tg) is False
assert T.send_commercial(st, cfg, tg, "zk1", tender("Монтаж СЕС 30 кВт", "Одеська обл."), "Zakupivli.Pro", "https://a/1", end, [], "R-1")
assert T.send_commercial(st, cfg, tg, "zk2", tender("Монтаж СЕС 50 кВт", "Київська обл."), "Zakupivli.Pro", "https://a/2", end, [], "R-2")
assert not T.send_commercial(st, cfg, tg, "zk1", tender("Монтаж СЕС 30 кВт", "Одеська обл."), "Zakupivli.Pro", "https://a/1", end, [], "R-1")
T.send_digest(st, cfg, tg, force=True); assert st["digest"]["queue"] == []
assert T.crm_pull(st, tg) == 1 and st["comm_sent"]["zk1"]["pick"] == "y"
T.weekly_report(st, cfg, tg, force=True)
T._award_reply(st, tg, st["comm_sent"]["zk1"], ["🏆"]); assert st["comm_sent"]["zk1"]["final"]
assert not tgc, tgc  # в группу ничего
T.crm_sync(st); ids = {o["id"] for d in crm for o in d["ops"]}
assert ids == {T.crm_id("c", "zk1"), T.crm_id("c", "zk2")}
T.alert_once(st, tg, "a", "⚠️ сбой")
assert len(tgc) == 1 and tgc[0][1]["message_thread_id"] == 7 and tg.quiet and tg.thread == 3
os.environ["GROUP_QUIET"] = ""; tg = T.TG(); tg.send("x"); assert tgc[-1][1]["message_thread_id"] == 3 and not tg.dry
print("quiet ok")
