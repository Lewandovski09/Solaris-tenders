"""Письма SmartTender: госзакупки из ежедневной подборки не присылаются, поставка оборудования без монтажа
отсеивается, коммерческий тендер с монтажем приходит карточкой с регионом, сроком и ссылкой."""
import os, sys, tempfile
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ["STATE_DIR"] = tempfile.mkdtemp()
os.environ.pop("TELEGRAM_TOKEN", None)
import tenders as T

cfg = T.load_config()
link = "https://click.smarttender.biz/sl?u=https%3A%2F%2Fsmarttender.biz%2F{}%2F{}%2F&iid=x&h=y"

def digest_block(num, path, org, region, subj, budget):
    u = link.format(path, num)
    return (f" Закупівля № {num} [ {u} ]\nЗамовник:\n{org} (Місто: {org}, {region})\n   Предмет закупівлі:\n{subj} [ {u} ]\n"
            f"Тип закупівлі: Відкриті торги з особливостями\nЗакінчення прийому пропозицій: 18.12.2099 01:00\n"
            f" Бюджет: {budget} грн. без ПДВ Перейти до закупівлі <![endif] [ {u} ]\n")

# 1. ежедневная подборка госзакупок — всё помечено как госзакупки
gov = digest_block("34101481", "publichni-zakupivli-prozorro", "ВІДДІЛ ОСВІТИ КАРОЛІНО-БУГАЗЬКОЇ СІЛЬСЬКОЇ РАДИ", "Одеська область",
                   "комплекти обладнання для сонячної електростанції (2 комплекти)", "6 929 200,00")
items = T.smarttender_mail("Нові публічні закупівлі за 02.12.2099!", gov, [])
assert len(items) == 1 and items[0]["gov"] and items[0]["url"] == "https://smarttender.biz/publichni-zakupivli-prozorro/34101481/", items
assert items[0]["t"]["procuringEntity"]["address"]["region"] == "Одеська область"
assert items[0]["t"]["value"]["amount"] == 6929200.0

# 2. подборка коммерческих: монтаж СЭС в Одесской области — подходит
com = digest_block("555", "komertsiyni-torgy", "ТОВ Агро-Південь", "Одеська область",
                   "Будівництво та монтаж сонячної електростанції 100 кВт", "4 000 000,00")
it = T.smarttender_mail("Нові комерційні закупівлі за 02.12.2099!", com, [])[0]
assert not it["gov"] and T.match_commercial(it["t"], cfg)[0] and T.match_commercial(it["t"], cfg)[2]

# 3. отдельное письмо «Запит на комерційну пропозицію»: только оборудование штуками — поставка, отсеивается
letter = ("Організатор ТОВ \"МЛИН\" Адреса: Україна, Київ, м.Київ, ВУЛИЦЯ МЕЖИГІРСЬКА, будинок 83 МФО, код ЄДРПОУ: 1\n"
          "Участь у тендері безкоштовна\nТермін подання пропозиції:\n з 03.12.2099 08:42 по 04.12.2099 15:00 (за Київським часом).\n"
          "| *№* | *Лот (назва)* | *К-сть* |\n| *1* | Deye SUN-5K-SG06LP1-EU 5kW гібридний інвертор | 4 штуки |\n"
          "| *2* | Акумулятор Deye SE-F5 LiFePO4 51.2V/100AH | 7 штуки |\nТел: 0 800 75 10 10\n")
subj = '[ТОВ "МЛИН"] Тендер №34101969 "Гібридний інвертор та акумулятор" Запит на комерційну пропозицію'
it = T.smarttender_mail(subj, letter, [("https://track.smarttender.biz/sl/abc/", "Перейти до тендеру №34101969")])[0]
assert it["num"] == "34101969" and it["url"] == "https://track.smarttender.biz/sl/abc/" and it["end"].day == 4
assert len(it["t"]["items"]) == 2, it["t"]["items"]   # телефон 0 800 75 10 10 — не позиция
ok, reasons, home, uah, why = T.match_commercial(it["t"], cfg)
assert not ok and "поставка" in why, why

# 4. служебные письма (регистрация и т.п.) — ничего
assert T.smarttender_mail("Реєстрація на SmartTender пройшла успішно!", "Вітаємо!", []) == []
print("Письма SmartTender — ОК")

# 5. «Б»: комплект СЭС в Одесской области без слов о монтаже — приходит с пометкой «проверить»
t = {"title": "Комплект обладнання сонячної електростанції 30 кВт", "description": "", "procurementMethodType": "commercial",
     "value": {}, "procuringEntity": {"name": "ТОВ Агро", "address": {"region": "Одеська область"}},
     "items": [{"description": "Комплект СЕС", "classification": {"id": "09331000-8"}}]}
ok, *_ = T.match_commercial(t, cfg)
assert ok and t.get("_unclear"), t
assert "Монтаж не указан" in T.commercial_message(t, "E-Tender", "https://x", ["CPV"], True, None, [], cfg)
# та же, но в Киеве — нет; и «Поставка …» — нет
t2 = dict(t, procuringEntity={"name": "ТОВ", "address": {"region": "Київська область"}}); t2.pop("_unclear", None)
assert not T.match_commercial(t2, cfg)[0]
t3 = dict(t, title="Поставка комплекту сонячної електростанції"); t3.pop("_unclear", None)
assert not T.match_commercial(t3, cfg)[0]
print("Сомнительные с пометкой — ОК")
