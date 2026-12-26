"""Адрес объекта — как можно точнее: документы дальше первой области, несколько объектов, старые .doc, госзакупки."""
import os, sys, time
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.chdir(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import tenders as T

cfg = T.load_config()
docs = {}
T.fetch_doc = lambda url, max_mb=15: docs[url]
txt = lambda s: (s.encode(), "ТЗ.txt")

assert [T.place_score(x) for x in ("", "Херсонська обл.", "Херсонська обл., м. Берислав", "м. Берислав, вул. Шевченка, 5", "Mykhailivka settlement, 17 Sheptytskogo street")] == [0, 1, 2, 3, 3]
assert T.same_region("Херсонська обл.", "Херсонська область, м. Берислав") and not T.same_region("Херсонська обл.", "Київська обл., м. Бровари")

# в карточке только область, улица — в третьем документе; адрес заказчика и юридический адрес не подходят
docs.update({"1": txt("Загальні умови"), "2": txt("Юридична адреса: Київська обл., м. Бровари, вул. Київська, 1"),
             "3": txt("Місце виконання робіт: Херсонська обл., м. Берислав, вул. Шевченка, 5.")})
t = {"title": "Встановлення СЕС", "_texts": [("страница тендера", "Місце доставки: Херсонська обл.")], "_docs": ["1", "2", "3"],
     "procuringEntity": {"address": {"region": "м. Київ, вул. Гончара, 35"}}}
assert T.crm_place(t, cfg) == ("Херсонська обл., м. Берислав, вул. Шевченка, 5", "object"), T.crm_place(t, cfg)

# чужая область из документа не заменяет область объекта
docs["4"] = txt("Місце поставки: Київська обл., м. Бровари, вул. Київська, 1.")
t = {"title": "Встановлення СЕС", "_texts": [("страница тендера", "Місце доставки: Херсонська обл.")], "_docs": ["4"]}
assert T.crm_place(t, cfg)[0] == "Херсонська обл."

# несколько объектов — все адреса, без повторов и без реквизитов
docs["5"] = txt("Замовник: м. Київ, вул. Гончара, 35\nПерелік об'єктів\nм. Миргород, вул. Сорочинська, буд. 5\nм. Миргород, вул. Гоголя, 12\n"
                "Полтавська обл., м. Миргород, вулиця Гоголя, буд. 12\nПолтавська обл., Миргородський р-н, с. Петрівці, вул. Центральна, 3а\nр/р UA12 м. Полтава, вул. Банкова, 1")
t = {"title": "Закупівля СЕС для установ громади", "_texts": [], "_docs": ["5"], "procuringEntity": {"address": {"region": "м. Київ, вул. Гончара, 35"}}}
T.crm_place(t, cfg)
assert len(t["_places"]) == 3 and "с. Петрівці, вул. Центральна, 3а" in t["_places"][2] and not any("Гончара" in x or "Банкова" in x for x in t["_places"]), t["_places"]

# старый .doc
ole = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + b"\0" * 503 + "Місце поставки: Одеська обл., м. Ізмаїл, вул. Морська, 7.\r".encode("utf-16-le") + b"\0" * 300
assert "вул. Морська, 7" in T.doc_text(ole, "ТЗ.doc")

# Prozorro: адрес поставки из позиций; у нескольких позиций — список
r = {"title": "x"}
T.gov_place(r, {"title": "Капітальний ремонт електроживлення", "items": [{"deliveryAddress": {"region": "Одеська область", "locality": "м. Одеса", "streetAddress": "вул. Дачна, 5"}},
            {"deliveryAddress": {"region": "Одеська область", "locality": "м. Одеса", "streetAddress": "вул. Паркова, 8"}}], "documents": []}, cfg)
assert "Дачна" in r["place"] and len(r["places"]) == 2 and r["place_kind"] == "object" and r["info"] == T.INFO_V, r

# большой документ не подвешивает поиск
s = time.time(); T.all_places([("д", "Одеська обл., Ізмаїльський р-н, " * 20000 + "м. Рені " * 20000)]); assert time.time() - s < 5, time.time() - s
print("OK")
