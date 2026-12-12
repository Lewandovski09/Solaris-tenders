"""Бюджета нет — бот всё равно оценивает: по прайсу, а если позиции нет в прайсе (или прайс не открылся) — по средним ценам.
Если не из чего — пишет почему. Случай Саївки 12.12.2026: мощность только в ТЗ."""
import os, sys, tempfile
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ["STATE_DIR"] = tempfile.mkdtemp()
os.environ.pop("TELEGRAM_TOKEN", None)
os.environ.pop("PRICE_SHEET_URL", None)
import tenders as T

T.RATES["USD"] = 42.0
cfg = T.load_config()
TZ = ("8 монокристалічних двосторонніх модулів по 615 Вт; гібридний трифазний інвертор Deye SUN-8K-SG05LP3 "
      "номінальною потужністю 8 кВт; LiFePO4; 3 модулі SE-G 5.1-Pro-B по 5,12 кВт·год; загальна номінальна ємність 15,36 кВт·год")


def saivka():
    return {"title": "Виконання робіт: Реконструкція електричних мереж шляхом встановлення наземної сонячної електростанції",
            "description": "", "_docs": ["https://x/tz.docx"], "_doc_cache": {"https://x/tz.docx": TZ},
            "value": {"amount": None, "currency": "UAH"}}


def test_rough_estimate_without_price_list():
    assert T.load_prices(cfg) in (None, [])
    e = T.estimate(saivka(), cfg)
    assert e and e["kw"] == 8.0 and e["kwh"] == 15.36 and e["rough"]
    ec = cfg["estimate"]
    eq = 8 * ec["rough_inverter_usd_per_kw"] + 15.36 * ec["rough_battery_usd_per_kwh"] + 8 * ec["dc_ac_ratio"] * ec["rough_panels_usd_per_kw"]
    assert abs(e["eq"] - eq) < 1, e
    text = "\n".join(T.estimate_lines(e))
    assert "средним ценам" in text and "инвертор 8 кВт" in text


def test_card_and_digest_show_estimate_when_no_budget():
    t = saivka()
    e = T.estimate(t, cfg)
    t["_est"] = e["total"]
    msg = T.commercial_message(t, "Zakupivli.Pro", "https://x", [], False, None, [], cfg)
    assert "не указана · <b>оценка бота ≈" in msg
    st = {}
    T.queue_digest(st, cfg, t, "Zakupivli.Pro", "https://x", None)
    x = st["digest"]["queue"][0]
    assert x["budget"] is None and x["est"] == round(e["total"])


def test_reason_when_nothing_to_estimate():
    t = {"title": "Монтаж сонячної електростанції", "description": "", "_doc_cache": {"a": "", "b": ""}}
    assert T.estimate(t, cfg) is None
    msg = T.commercial_message(t, "Zakupivli.Pro", "https://x", [], False, None, [], cfg)
    assert "оценить не удалось: мощность и ёмкость не указаны в описании и 2 док." in msg
    st = {}
    T.queue_digest(st, cfg, t, "Zakupivli.Pro", "https://x", None)
    sent = []
    class TG:
        dry = False
        def send(self, text, *a, **k):
            sent.append(text); return 1
    st["digest"]["queue"][0]["end"] = None
    T.send_digest(st, cfg, TG(), force=True)
    assert "Бюджет: не указан · оценить не удалось: мощность" in sent[0], sent


if __name__ == "__main__":
    for name, f in list(globals().items()):
        if name.startswith("test_"):
            f()
    print("Оценка без бюджета — ОК")
