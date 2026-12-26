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
st = {"crm_rate": 45.5, "comm_sent": {
    "a": {"info": 4, "title": "Т a", "url": "https://x", "src": "Zakupivli.Pro", "cat": "☀️ СЭС / панели", "kind": "both", "place": "м. Харків, вул. Мирослава Мисли, 22/39 и другие объекты", "place_kind": "object",
          "places": ["м. Харків", "м. Дніпро"], "est": 592000, "est_by": "part", "vol": "30 кВт"},
    "b": {"info": 4, "title": "Т b", "url": "https://x", "src": "UNDP Україна (донорская программа)", "cat": "🔋 АКБ", "kind": "supply", "place": "м. Миргород", "place_kind": "buyer", "est": 533000, "est_lo": 252000, "est_hi": 1680000, "est_by": "similar"},
    "e": {"info": 4, "title": "Т e", "url": "https://x", "src": "E-Tender", "cat": "☀️ СЭС", "kind": "supply", "place": "Ужгород", "place_kind": "object", "uah": 5000000},
    "c": {}}, "digest": {"queue": [item("a"), item("b"), item("c"), item("d", budget="100 000 грн"),
                                   item("e", end=(T.datetime.now(T.KYIV) + T.timedelta(days=5)).isoformat())]}}
T.send_digest(st, {}, TG(), force=True)
t = "".join(out); print(t)
for s in ("Частный · Поставка и монтаж · Солнечная станция", "Где монтаж: <b>м. Харків, вул. Мирослава Мисли, 22/39</b> · всего 2 объекта",
          "<b>от ≈ 13 000 $</b> несколько объектов, посчитана часть, 592 тыс грн: 30 кВт",
          "Донорский · Поставка · Резерв, АКБ", "Объект не указан. Заказчик: <b>м. Миргород</b>",
          "<b>≈ 11 700 $</b> грубо, 533 тыс грн, похожие стоят 5 550 $ – 36 900 $",
          "Куда везти: <b>Ужгород</b>", "<b>≈ 110 000 $</b> бюджет заказчика", "ещё 5 дней · E-Tender", "<b>На этой неделе</b> · 1", "<b>Срок не указан</b> · 4"):
    assert s in t, s
assert t.index("Т e") < t.index("Т a")  # сначала срочные
assert t.count("м. Київ") == 2 and "≈13 212 $" in t  # без данных CRM — как раньше
assert not st["digest"]["queue"]
print("OK")
