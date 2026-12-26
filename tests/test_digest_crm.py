"""Сводка в группе показывает то же место и ту же сумму, что карточка CRM."""
import os, sys
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import tenders as T
T.RATES["USD"] = 44.6
T._digest_still_open = lambda x, now: True
T.checkpoint = lambda *a, **k: None
out = []
class TG:
    dry = False
    def send(self, text, *a, **k): out.append(text); return 1
def item(key, **k): return {"key": key, "cat": "☀️ СЭС", "title": "Т " + key, "url": "https://x", "src": "Zakupivli.Pro", "where": "м. Київ", "est": 13212, "kind": "both", **k}
st = {"comm_sent": {
    "a": {"info": 4, "place": "м. Харків, вул. Мирослава Мисли, 22/39 и другие объекты", "place_kind": "object", "est": 592000, "est_by": "part"},
    "b": {"info": 4, "place": "м. Миргород", "place_kind": "buyer", "est": 533000, "est_lo": 252000, "est_hi": 1680000, "est_by": "similar"},
    "c": {}}, "digest": {"queue": [item("a"), item("b"), item("c"), item("d", budget="100 000 грн")]}}
T.send_digest(st, {}, TG(), force=True)
t = "".join(out); print(t)
assert "Мирослава Мисли" in t and "от ≈13 300 $" in t
assert "заказчик: м. Миргород" in t and "грубо ≈12 000 $, похожие стоят 5 700–37 700 $" in t
assert t.count("м. Київ") == 2 and "≈13 212 $" in t  # без данных CRM — как раньше
assert "срок не указан" in t and not st["digest"]["queue"]
print("OK")
