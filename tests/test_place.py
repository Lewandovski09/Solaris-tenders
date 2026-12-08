"""Где объект: поиск места по описанию и документам (DOCX, XLSX)."""
import io, os, sys, zipfile
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.chdir(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import tenders as T

cfg = T.load_config()
fp = lambda s: T.find_place([("описание", s)])[0]

assert fp("…для модульного містечка в с. Кобзарці. Поставка обладнання на об'єкт за адресою: Миколаївська обл., "
          "Баштанський р-н, с. Кобзарці. Монтажні роботи: …") == "Миколаївська обл., Баштанський р-н, с. Кобзарці"
assert fp("Місце поставки: заклад освіти у м. Київ. Точна адреса надається переможцю.") == "заклад освіти у м. Київ"
assert fp("Місце виконання робіт: Одеська обл., м. Ізмаїл, вул. Тираспольська, 5. Строк — до 30.12.2026.") \
    == "Одеська обл., м. Ізмаїл, вул. Тираспольська, 5"
assert fp("Адреса об'єкта: с. Нерубайське, Одеський р-н, Одеська область; Термін — 20 днів.") \
    == "с. Нерубайське, Одеський р-н, Одеська область"
assert fp("Place of delivery: Kharkiv, Ukraine. Deadline 20 December.") == "Kharkiv, Ukraine"
assert "м. Миколаїв" in fp("Встановлення СЕС 30 кВт для лікарні у м. Миколаїв, Миколаївська область, згідно з ТЗ.")
assert fp("Place of delivery: Odesa Oblast, Bolhrad District, Vinogradivka Village / Одеська обл., Болградський район, с. Виноградівка; Terms") == "Одеська обл., Болградський район, с. Виноградівка"
# без места — ничего не придумывает
assert fp("Закупівля без ПДВ (п. 26 підрозділу 2 розділу ХХ ПКУ). Комплект: інвертор 6 кВт + АКБ.") is None
assert fp("Заказчик: ТОВ Ромашка, м. Київ, вул. Хрещатик 1. Закупівля інверторів.") is None


def docx(text):
    b = io.BytesIO()
    with zipfile.ZipFile(b, "w") as z:
        z.writestr("word/document.xml", "<w:document><w:body>" + "".join(
            f"<w:p><w:r><w:t>{p}</w:t></w:r></w:p>" for p in text.split("\n")) + "</w:body></w:document>")
    return b.getvalue()


def xlsx(cells):
    b = io.BytesIO()
    with zipfile.ZipFile(b, "w") as z:
        z.writestr("xl/sharedStrings.xml", "<sst>" + "".join(f"<si><t>{c}</t></si>" for c in cells) + "</sst>")
        z.writestr("xl/worksheets/sheet1.xml", "<worksheet/>")
    return b.getvalue()


assert "Одеська" in T.doc_text(docx("Технічне завдання\nМісце встановлення: Одеська обл., с. Фонтанка"), "tz.docx")
assert "Ізмаїл" in T.doc_text(xlsx(["Найменування", "Місце поставки", "м. Ізмаїл"]), "spec.xlsx")

# документ находит Одесскую область — тендер становится «одесским»
files = {"https://f/1": (docx("Загальні умови\nМісце виконання робіт: Одеська обл., с. Фонтанка, вул. Морська, 3"), "ТЗ.docx")}
T.fetch_doc = lambda url, max_mb=15: files[url]
t = {"title": "Встановлення СЕС", "procuringEntity": {"address": {"region": "м. Київ"}}, "_docs": ["https://f/1"]}
assert not T.is_home(t, cfg)
place, src, checked = T.locate_object(t, cfg)
assert place == "Одеська обл., с. Фонтанка, вул. Морська, 3" and "ТЗ.docx" in src and checked == 1, (place, src)
assert T.is_home(t, cfg)

# в карточке — место объекта вместо «адрес компании»
msg = T.commercial_message(t, "E-Tender", "u", ["слово"], False, None, [], cfg)
assert "🎯 Объект: <b>Одеська обл., с. Фонтанка" in msg and "адрес компании" not in msg
t2 = {"title": "Комплект резервного живлення", "procuringEntity": {"address": {"region": "м. Київ"}}, "_docs": []}
T.locate_object(t2, cfg)
assert "🎯 Объект: <b>не указан</b>" in T.commercial_message(t2, "E-Tender", "u", ["слово"], False, None, [], cfg)

print("Где объект — ОК")
