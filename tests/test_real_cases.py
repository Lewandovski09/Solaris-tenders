"""Реальные случаи из сводки 12.12.2026: адрес из заголовка страницы, мощность и АКБ из ТЗ, порядок документов."""
import os, sys, tempfile
os.environ.setdefault("STATE_DIR", tempfile.mkdtemp())
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import tenders as T

TZ = """| 2 | Потужність фотомодулів | 4,92 кВт; 8 монокристалічних двосторонніх модулів по 615 Вт (Longi LR8-66HGD-615M або еквівалент) |
| 3 | Інверторне обладнання | 1 гібридний трифазний інвертор Deye SUN-8K-SG05LP3-EU-SM2 (або еквівалент) номінальною потужністю 8 кВт |
| 4 | Система накопичення енергії | LiFePO₄; 3 модулі SE-G 5.1-Pro-B по 5,12 кВт·год; загальна номінальна ємність 15,36 кВт·год |"""


def test_volume_from_spec():
    assert T._inv_kw(TZ) == 8.0
    assert T._kwh(TZ) == 15.36
    assert T._panels(TZ)[:2] == (8, 615)


def test_kwh_ignores_yearly_generation():
    assert T._kwh("СЕС 30 кВт, виробіток 36000 кВт·год на рік, АКБ 20 кВт·год") == 20.0
    assert T._kwh("2 батареї по 5 кВт·год") == 10.0


def test_panels_next_to_battery_words():
    assert T._panels("Інвертор 5 кВт, 12 панелей 450 Вт, акумулятор 48 В 200 Ah")[:2] == (12, 450)


def test_address_from_page_title():
    t = ("Закупівля - UKRC004026 - Монтаж системи накопичення електричної енергії потужністю 50 кВт в КНП «Херсонська "
         "дитяча обласна клінічна лікарня» Херсонської обласної ради Херсонська область, м. Херсон, вул. Українська, 81 "
         "/ UKRC004026 - Installation of a 50 kW Storage - R-UA-2026-12-10-1000115-k - Zakupivli.Pro")
    assert T.find_place([("страница", t)])[0] == "Херсонська область, м. Херсон, вул. Українська, 81"


def test_address_without_tail():
    t = ("за адресою: Дніпропетровська область, Камʼянський район, село Саївка, вулиця Дніпровська, 31 "
         "шляхом встановлення наземної сонячної електростанції")
    assert T.find_place([("страница", t)])[0] == "Дніпропетровська область, Камʼянський район, село Саївка, вулиця Дніпровська, 31"


def test_spec_documents_read_first():
    names = ["Додаток 6 Кодекс поведінки.docx", "Договір підряду.zip", "Проєктна документація.zip",
             "ТЗ на будівництво СЕС Саївка (Додаток 3).docx", "Додаток 8 Гарантійний лист Саївка.docx"]
    assert sorted(names, key=T.doc_rank)[0].startswith("ТЗ")
    assert T.doc_rank("Додаток 6 Кодекс поведінки.docx") > T.doc_rank("Проєктна документація.zip")


def test_title_with_nested_span():
    html = ('<li class="zkb-list__row"> ID: <span>R-UA-2026-12-10-1000115-k</span> <a class="zkb-list__heading x" '
            'href="https://zakupivli.pro/t/1"><span>Installation at the <span class="hl">Municipal</span> Enterprise</span></a>')
    assert T.zakupivli_parse_list(html)[0]["title"] == "Installation at the Municipal Enterprise"


if __name__ == "__main__":
    for name, f in list(globals().items()):
        if name.startswith("test_"):
            f()
    print("Реальные случаи — ОК")
