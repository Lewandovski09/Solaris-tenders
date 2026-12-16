"""Сводка других областей: перед отправкой бот перепроверяет тендеры на площадке
и не шлёт те, где приём уже закрыт или закупка отменена (случай UA-2026-12-15-16723857)."""
import os, sys, tempfile
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ["STATE_DIR"] = tempfile.mkdtemp()
from datetime import datetime, timedelta, timezone
import tenders as T

cfg = T.load_config()
cfg["digest"] = {"enabled": True, "hour": 9}


class TG:
    token, chat, dry, sent_now = "x", "-100", False, 0
    def __init__(self):
        self.sent = []
    def send(self, text, buttons=None, chat=None, reply_to=None):
        self.sent.append(text)
        return len(self.sent)
    def call(self, *a, **k):
        return {"ok": True}


end = (datetime.now(timezone.utc) + timedelta(days=6)).isoformat()
new_end = datetime.now(timezone.utc) + timedelta(days=9)
ET = "https://biz.e-tender.ua/v2/tender-details/info?id="
ZK = "https://zakupivli.pro/commercial/tenders/"

def row(title, url):
    return {"cat": "☀️ СЭС / панели", "title": title, "url": url, "src": "E-Tender" if "e-tender" in url else "Zakupivli.Pro",
            "where": "Волинська обл.", "end": end, "who": "ТОВ", "budget": None, "est": 68535, "est_why": None, "kind": "install"}

et = {"closed1": {"isClosed": True},                                    # закрыт досрочно
      "open1": {"isClosed": False, "tenderEndDate": new_end.isoformat()},  # открыт, срок перенесли
      "boom": None}                                                     # площадка не ответила
def fake_get(tid):
    if et[tid] is None:
        raise OSError("timeout")
    return et[tid]

zk_pages = {ZK + "z-closed": "<div>Очікувана вартість</div><div>1 000 грн</div><div>Відмінена</div>",
            ZK + "z-open": "<div>Очікувана вартість</div><div>1 000 грн</div><div>Прийом пропозицій</div>"}
T.etender_get = fake_get
T.http = lambda url, **k: zk_pages[url].encode()

st = {"digest": {"queue": [row("Закрытый E-Tender", ET + "closed1"), row("Открытый E-Tender", ET + "open1"),
                           row("E-Tender без ответа", ET + "boom"), row("Отменённый Zakupivli", ZK + "z-closed"),
                           row("Открытый Zakupivli", ZK + "z-open")]}}
tg = TG()
T.send_digest(st, cfg, tg, force=True)
assert len(tg.sent) == 1, tg.sent
d = tg.sent[0]
assert "· 3" in d.split("\n")[0], d
assert "Открытый E-Tender" in d and "E-Tender без ответа" in d and "Открытый Zakupivli" in d
assert "Закрытый E-Tender" not in d and "Отменённый Zakupivli" not in d
assert f"до {new_end.astimezone(T.KYIV):%d.%m}" in d  # перенесённый срок

# все закрыты — сводка не уходит
st = {"digest": {"queue": [row("Закрытый E-Tender", ET + "closed1")]}}
tg = TG()
T.send_digest(st, cfg, tg, force=True)
assert tg.sent == [] and st["digest"]["queue"] == []
print("Перепроверка сводки перед отправкой — ОК")
