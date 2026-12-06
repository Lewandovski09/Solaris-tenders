"""Генераторы «інверторні» — это не инверторы: не гибридная станция и не цена инвертора из прайса."""
import os, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.chdir(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import tenders as T

cfg = T.load_config()


def mk(title, region="Одеська область", cpv="31120000-3"):
    return {"title": title, "procuringEntity": {"address": {"region": region}},
            "items": [{"description": title, "classification": {"id": cpv}}]}


# генератор сам по себе не присылается
for title in ["Закупівля генераторів бензинових інверторних",
              "Генератор інверторний 3 кВт",
              "Інверторний бензиновий генератор 3,5 кВт"]:
    ok, *_ , why = T.match_commercial(mk(title), cfg)
    assert not ok, title
    assert T.tender_category(mk(title), cfg)[0] == "⛽ Генератор", title

# инверторы по-прежнему проходят
for title in ["Гібридний інвертор 8 кВт", "Комплект: інвертор гібридний 10 кВт, акумулятор, генератор"]:
    ok, *_ = T.match_commercial(mk(title, cpv="31155000-7"), cfg)
    assert ok, title
    assert T.tender_category(mk(title), cfg)[0].startswith("🔋"), title

# генератор не сопоставляется с инвертором из прайса
rows = [{"name": "SUN-3K-SG04LP1-EU", "group": "Инверторы гибридные 1 фаза", "spec": "3 кВт", "price": 500, "stock": ""}]
assert T.price_match("Генератор інверторний 3 кВт", rows)[0] is None
assert T.price_match("Гібридний інвертор 3 кВт", rows)[0] is not None

print("Генераторы не путаются с инверторами — ОК")
