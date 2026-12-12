"""Поставка: присылается, только если по прайсу (лист «Цены Вайбера») маржа ≥10% и прибыль ≥800 $ с доставкой 2%.
Цены в тесте выдуманные — настоящий прайс в репозиторий не кладём."""
import os, sys, tempfile
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ["STATE_DIR"] = tempfile.mkdtemp()
os.environ.pop("TELEGRAM_TOKEN", None)
os.environ["PRICE_SHEET_URL"] = "https://docs.google.com/spreadsheets/d/TEST/edit#gid=1"
import tenders as T

CSV = """,,,
"Источник: тест",,,
,,,
Товар,Характеристики,01.12,03.12,"Последняя цена, $","Мин, $",Наличие на 03.12
"Инверторы Deye гибридные, 1 фаза (LV, 48 В)",,,,,,
SUN-6K-SG06LP1-EU-BM2/CM2,6 кВт,900,850,850,850,Есть
SUN-8K-SG05LP1-EU-AM2-P,8 кВт,1 250,1 200,1 200,1 200,Есть
SUN-8K-SG06LP1-EU-CM3/BM3,8 кВт,1 250,1 100,1 100,1 100,Есть
"Инверторы Deye гибридные, 3 фазы (LV)",,,,,,
SUN-12K-SG05LP3-EU,12 кВт,1 750,1 650,1 650,1 650,Есть
"Аккумуляторы Deye низковольтные (51,2 В, LiFePO4)",,,,,,
Deye SE-F5-PRO-C (с экраном),"5,12 кВт·ч",810,800,800,800,Есть
Deye SE-F16-C,16 кВт·ч,1 850,1 800,1 800,1 800,Есть
Солнечные панели (цена за шт.),,,,,,
Jinko 72HL4-BDV,"590 Вт, двусторонняя",100,100,100,100,Есть
Longi Hi-MO 7 LR8-66HGD,620 Вт,110,110,110,110,Ожидаем
"""
T.http = lambda url, **kw: CSV.encode()
T.RATES["USD"] = 42.0
cfg = T.load_config(); cfg["digest"] = {"enabled": False}  # карточки других областей проверяем как раньше
cfg["pricing"] = {"enabled": True, "delivery_pct": 2, "margin_pct": 10, "min_profit_usd": 800}
rows = T.load_prices(cfg)
assert len(rows) == 8 and T.PRICES["date"] == "03.12", (rows, T.PRICES)

def tender(title, positions, amount=None, region="Київська"):
    return {"title": title, "description": "", "procurementMethodType": "commercial",
            "value": {"amount": amount, "currency": "UAH"}, "procuringEntity": {"name": "ТОВ", "address": {"region": region}},
            "items": [{"description": title, "classification": {"id": "31155000-7"}}], "_positions": positions}

# 1. точные модели, заказ маленький (3 инвертора + 6 АКБ ≈ 7 350 $): 10% — меньше 800 $ → не присылать
c = T.supply_calc(tender("Поставка інверторів Deye", [("Гібридний інвертор Deye SUN-6K-SG06LP1-EU-BM2 Deye WiFi", 3),
                                                       ("Акумуляторна батарея Deye SE-F5 Pro-С Deye (LiFePO4 51,2V 100Ah 5,12kWh)", 6)]), cfg)
assert c["cost"] == 3 * 850 + 6 * 800 and not c["ok"] and "800" in c["why"], c

# 2. общее описание: 30 гибридных инверторов 8 кВт 1 фаза → самый дешёвый подходящий (1 100 $), заказ большой → присылать
c = T.supply_calc(tender("Однофазні гібридні інвертори 8 кВт, 30 шт.", [("Однофазний гібридний інвертор номінальною потужністю 8 кВт", 30)]), cfg)
assert c["ok"] and c["cost"] == 33000 and "аналог" in c["lines"][0], c
assert abs(c["min_sell"] - 33000 * 1.02 * 1.10) < 1, c

# 3. бюджет указан и меньше нужного → не присылать; бюджет с запасом → присылать и показать прибыль
c = T.supply_calc(tender("Інвертори 8 кВт", [("інвертор 8 кВт", 30)], amount=33000 * 42), cfg)
assert not c["ok"] and "бюджет" in c["why"], c
c = T.supply_calc(tender("Інвертори 8 кВт", [("інвертор 8 кВт", 30)], amount=45000 * 42), cfg)
assert c["ok"], c
text = "\n".join(T.calc_lines(c, cfg))
assert "Ставить не ниже" in text and "Бюджет заказчика без НДС 37 500 $" in text and "33 000 $" in text, text

# 4. панели по мощности: 600 Вт → берётся ближайшая не слабее (620 Вт, 110 $)
c = T.supply_calc(tender("Сонячні панелі", [("Сонячна панель 600 Вт", 100)]), cfg)
assert c["cost"] == 11000 and c["ok"] and "ожидаем" in c["lines"][0], c

# 5. позиций нет в прайсе → не присылать
c = T.supply_calc(tender("Повербанки", [("Павербанк 20000 mAh", 50)]), cfg)
assert not c["ok"] and c["why"] == "позиций нет в прайсе", c

# 6. в отправке: маленькая поставка не уходит, монтаж не проверяется по прайсу
sent = []
T.TG.send = lambda self, text, buttons=None, chat=None, reply_to=None: sent.append(text) or len(sent)
st = {}
small = tender("Поставка інверторів Deye", [("Deye SUN-6K-SG06LP1-EU-BM2", 3)])
assert T.send_commercial(st, cfg, T.TG(), "et1", small, "E-Tender", "https://x", None, [], "1") is False and not sent
big = tender("Поставка інверторів", [("інвертор 8 кВт однофазний", 30)])
assert T.send_commercial(st, cfg, T.TG(), "et2", big, "E-Tender", "https://x", None, [], "2") and "Ставить не ниже" in sent[-1]
mont = tender("Монтаж гібридної СЕС 10 кВт під ключ", [("Монтаж СЕС", 1)], region="Одеська область")
mont["items"][0]["classification"]["id"] = "45261215-4"
assert T.send_commercial(st, cfg, T.TG(), "et3", mont, "E-Tender", "https://x", None, [], "3") and "Прайс" not in sent[-1] and "Расчёт" not in sent[-1]
print("Поставка: расчёт по прайсу Viber — ОК")
