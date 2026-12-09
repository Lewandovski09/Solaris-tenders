"""Одесская область — сразу карточкой; другие области — одним списком раз в день."""
import os, sys, tempfile
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ["STATE_DIR"] = tempfile.mkdtemp()
from datetime import datetime, timedelta, timezone
import tenders as T

cfg = T.load_config()
cfg["digest"] = {"enabled": True, "hour": 9}
cfg["pricing"] = {"enabled": False}


class TG:
    token, chat, dry, sent_now = "x", "-100", False, 0
    def __init__(self):
        self.sent = []
    def send(self, text, buttons=None, chat=None, reply_to=None):
        self.sent.append(text)
        return len(self.sent)
    def call(self, *a, **k):
        return {"ok": True}


def tender(title, region):
    return {"title": title, "description": "", "procurementMethodType": "commercial", "value": {},
            "procuringEntity": {"name": "ТОВ", "address": {"region": region}},
            "items": [{"description": title, "classification": {"id": "45261215-4"}}]}

end = datetime.now(timezone.utc) + timedelta(days=10)
tg, st = TG(), {}
assert T.send_commercial(st, cfg, tg, "zk1", tender("Монтаж СЕС 30 кВт на даху", "Одеська обл."), "Zakupivli.Pro", "https://a/1", end, [], "R-1")
assert len(tg.sent) == 1 and "Одесская область" in tg.sent[0]  # одесский — сразу карточкой
assert T.send_commercial(st, cfg, tg, "zk2", tender("Монтаж СЕС 50 кВт на складі", "Київська обл."), "Zakupivli.Pro", "https://a/2", end, [], "R-2")
assert T.send_commercial(st, cfg, tg, "zk3", tender("Гібридна СЕС 15 кВт для лікарні", "Львівська обл."), "E-Tender", "https://a/3", end, [], "R-3")
assert len(tg.sent) == 1  # другие области — не карточками
assert st["comm_sent"]["zk2"]["digest"] and st["comm_sent"]["zk2"]["mid"] is None
assert not T.send_commercial(st, cfg, tg, "zk2", tender("Монтаж СЕС 50 кВт на складі", "Київська обл."), "Zakupivli.Pro", "https://a/2", end, [], "R-2")
assert len(st["digest"]["queue"]) == 2

T.send_digest(st, cfg, tg, force=True)
assert len(tg.sent) == 2
d = tg.sent[1]
assert d.startswith("🗂 <b>Тендеры других областей</b> · 2") and '<a href="https://a/2">' in d and "Київська обл." in d and "Львівська обл." in d
assert st["digest"]["queue"] == [] and st["digest"]["last"]
T.send_digest(st, cfg, tg, force=True)
assert len(tg.sent) == 2  # пустая очередь — ничего не шлёт
print("Одесса сразу, другие области сводкой — ОК")
