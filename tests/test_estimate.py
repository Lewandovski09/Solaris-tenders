"""Примерная стоимость монтажного тендера: оборудование по прайсу Viber + материалы + монтаж. Цены выдуманные."""
import os, sys, tempfile
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ["STATE_DIR"] = tempfile.mkdtemp()
os.environ.pop("TELEGRAM_TOKEN", None)
os.environ["PRICE_SHEET_URL"] = "https://docs.google.com/spreadsheets/d/TEST/edit#gid=1"
import tenders as T

CSV = """Товар,Характеристики,03.12,"Последняя цена, $",Наличие
"Инверторы Deye гибридные, 1 фаза (LV, 48 В)",,,,
SUN-6K-SG06LP1-EU,6 кВт,850,850,Есть
SUN-8K-SG05LP1-EU,8 кВт,1 200,1 200,Есть
"Инверторы Deye гибридные, 3 фазы (LV)",,,,
SUN-12K-SG05LP3-EU,12 кВт,1 650,1 650,Есть
"Аккумуляторы Deye низковольтные (51,2 В, LiFePO4)",,,,
Deye SE-F5-PRO-C,"5,12 кВт·ч",800,800,Есть
Deye SE-F16-C,16 кВт·ч,1 800,1 800,Есть
Солнечные панели (цена за шт.),,,,
Jinko 72HL4-BDV,"590 Вт, двусторонняя",100,100,Есть
Longi Hi-MO 7,620 Вт,110,110,Есть
"""
T.http = lambda url, **kw: CSV.encode()
T.RATES["USD"] = 42.0
cfg = T.load_config()
cfg["estimate"] = {"enabled": True, "bos_pct": 15, "install_usd_per_kw": 100, "install_min_usd": 400, "dc_ac_ratio": 1.1}
assert len(T.load_prices(cfg)) == 7

# 1. СЭС 30 кВт: 3 × 12 кВт (3 фазы) + панели 30×1.1 кВт / 590 Вт = 56 шт + 15% + монтаж 30×100
e = T.estimate({"title": "Монтаж сонячної електростанції 30 кВт на даху школи", "description": ""}, cfg)
assert e["eq"] == 3 * 1650 + 56 * 100, e
assert round(e["bos"]) == round(e["eq"] * 0.15) and e["install"] == 3000
assert 14000 < e["total"] < 16000, e["total"]

# 2. гибридный комплект: инвертор 6 кВт + АКБ 10 кВт·год → 6 кВт 1 фаза + 2×5,12 (дешевле 16 кВт·ч)
e = T.estimate({"title": "Встановлення резервного живлення: інвертор 6 кВт + АКБ 10 кВт·год", "description": ""}, cfg)
assert e["eq"] == 850 + 2 * 800 and e["install"] == 600, e

# 3. документ «Позитивні жінки»: «інвертор … 6000 Вт», АКБ 48 В × 280 Аh — оценка без мощности в кВт
doc = "Комплект резервного живлення гібридний інвертор LUXPOWER SNA6000 WPV, 48 В, 6000 Вт (або аналог) + Акумулятори 51,2V/280AH"
e = T.estimate({"title": ""}, cfg, text=doc)
assert e and e["kw"] == 6 and e["kwh"] and 13 <= e["kwh"] <= 15, e

# 4. в карточке: оценка и сравнение с бюджетом
t = {"title": "Монтаж СЕС 30 кВт", "description": "", "value": {"amount": 420000, "currency": "UAH"}}
lines = T.estimate_lines(T.estimate(t, cfg), t, cfg)
assert lines[0].startswith("💵 Оценка: <b>≈") and "грн" in lines[0]
# бюджет считается с НДС (не указано иное): 420 000 / 1.2 / 42 = 8 333 $ без НДС
assert lines[2].startswith("⚠️ Бюджет без НДС ≈ 8 333 $") and "% от оценки" in lines[2], lines
t2 = dict(t, value={"amount": 420000, "currency": "UAH", "valueAddedTaxIncluded": False})
assert T.estimate_lines(T.estimate(t2, cfg), t2, cfg)[2].startswith("⚠️ Бюджет без НДС ≈ 10 000 $")

# 5. нечего считать — None
assert T.estimate({"title": "Послуги з обслуговування", "description": ""}, cfg) is None
print("Примерная стоимость — ОК")

# 6. мощность только в файле документации
import io, zipfile
b = io.BytesIO()
with zipfile.ZipFile(b, "w") as z:
    z.writestr("xl/sharedStrings.xml", "<sst><si><t>Гібридна СЕС потужністю 15 кВт, АКБ 16 кВт·год</t></si></sst>")
T.fetch_doc = lambda url, max_mb=15: (b.getvalue(), "spec.xlsx")
e = T.estimate({"title": "Закупівля обладнання та послуг з встановлення гібридної сонячної електростанції",
                "description": "", "_docs": ["https://f/1"]}, cfg)
assert e and e["kw"] == 15 and e["kwh"] == 16, e
print("Мощность из документации — ОК")

# 7. объём работ в карточке
vl = lambda title, desc="": T.re.sub("<[^>]+>", "", T.volume_line(T.work_volume({"title": title, "description": desc}, cfg)))
assert vl("Монтаж СЕС 30 кВт") == "🔧 Объём: инвертор 30 кВт · панели ≈33 кВт (~56 шт по 590 Вт) · АКБ —"
assert vl("СЕС", "40 шт сонячних панелей 450 Вт, інвертор 15 кВт, акумулятор 51,2 В 100 Ah") == \
    "🔧 Объём: инвертор 15 кВт · панели 18 кВт (40 шт по 450 Вт) · АКБ 5.12 кВт·ч"
assert vl("Резервне живлення: інвертор 6 кВт + АКБ 10 кВт·год") == "🔧 Объём: инвертор 6 кВт · АКБ 10 кВт·ч"
assert vl("Реконструкція мереж шляхом встановлення дахової сонячної електростанції").startswith("🔧 Объём: не указан")
print("Объём работ — ОК")

# 8. SmartTender 13.12.2026: «Сонячна панель Longi … 650 Вт — 24 штуки» — это 24 панели (15,6 кВт), а не 650 шт.
#    Закупают только панели — без инвертора, материалов и монтажа.
assert T._panels("Сонячна панель Longi LR7-72HYD-650M 650 Вт\nСонячна панель Longi LR7-72HYD-650M 650 Вт — 24 штуки") == (24, 650, 15.6)
assert T._panels("Сонячна панель 650 Вт")[0] is None
e = T.estimate({"title": "Сонячна панель Longi LR7-72HYD-650M 650 Вт",
                "description": "Сонячна панель Longi LR7-72HYD-650M 650 Вт — 24 штуки"}, cfg, text=None)
assert e and e["install"] == 0 and e["bos"] == 0, e
assert round(e["eq"]) == round(24 * 650 * 100 / 590), e  # самая дешёвая цена за Вт — Jinko 590 Вт по 100 $
assert "только панели" in T.estimate_lines(e)[1]
print("Только панели штуками — ОК")
