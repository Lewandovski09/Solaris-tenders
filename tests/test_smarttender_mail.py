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
assert ok and T.work_kind(it["t"], cfg) == "supply", why     # с 03.12 поставка приходит с пометкой «Поставка»
assert "Поставка</b> (без монтажа)" in T.commercial_message(it["t"], "SmartTender", "https://x", reasons, home, None, [], cfg)

# 4. служебные письма (регистрация и т.п.) — ничего
assert T.smarttender_mail("Реєстрація на SmartTender пройшла успішно!", "Вітаємо!", []) == []
print("Письма SmartTender — ОК")

# 5. «Б»: комплект СЭС в Одесской области без слов о монтаже — приходит с пометкой «проверить»
t = {"title": "Комплект обладнання сонячної електростанції 30 кВт", "description": "", "procurementMethodType": "commercial",
     "value": {}, "procuringEntity": {"name": "ТОВ Агро", "address": {"region": "Одеська область"}},
     "items": [{"description": "Комплект СЕС", "classification": {"id": "09331000-8"}}]}
ok, *_ = T.match_commercial(t, cfg)
assert ok and T.work_kind(t, cfg) == "supply"   # CPV 09331 — товар: помечается «Поставка»
t4 = dict(t, title="Сонячна електростанція 30 кВт для складу", items=[{"description": "СЕС", "classification": {"id": ""}}])
assert T.match_commercial(t4, cfg)[0] and T.work_kind(t4, cfg) == "unclear"
assert "не указано" in T.commercial_message(t4, "E-Tender", "https://x", ["слово"], True, None, [], cfg)
print("Пометки Поставка / Монтаж / не указано — ОК")

# лоты, разбитые по строкам (13.12.2026, Київмедпрепарат): «1» / название / «24 штуки»
it = T.smarttender_mail('[АТ "КИЇВМЕДПРЕПАРАТ"] Тендер №34263435 "Сонячна панель Longi LR7-72HYD-650M 650 Вт" Запит на комерційну пропозицію',
                        "Загальна інформація по тендеру:\n№\nЛот (назва)\nК-сть\n1\nСонячна панель Longi LR7-72HYD-650M 650 Вт\n24 штуки\n"
                        "Подати комерційну пропозицію до даного тендеру можна лише на майданчику SmartTender.biz", [])[0]
assert it["t"]["_positions"] == [("Сонячна панель Longi LR7-72HYD-650M 650 Вт", 24)], it["t"]["_positions"]
assert it["t"]["mainProcurementCategory"] == "goods"
print("Лоты по строкам — ОК")
