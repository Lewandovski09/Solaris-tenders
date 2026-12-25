"""Поля тендера для CRM: вид работ, адрес, примерная стоимость (есть всегда)."""
import os, sys, tempfile
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("STATE_DIR", tempfile.mkdtemp())
import tenders as T

CAT = "☀️ СЭС / панели"
PAGE = """<h1>Гібридна СЕС на 125 кВт</h1><p>Очікувана вартість:</p><p>%s</p><p>Гібридна СЕС на 125 кВт</p><p>Код CPV:</p><p>09330000-1 Сонячна енергія</p>
<p>Кількість:</p><p>1 штука</p><p>Місце доставки:</p><p>Україна, Житомирська, Іршанськ</p><p>Адреса:</p><p>Україна, 04073, м. Київ, вул. Куренівська, 16-А</p>
<p>постачання обладнання та матеріалів, а також монтажні та пусконалагоджувальні роботи</p>"""


def cfg(monkeypatch):
    c = T.load_config()
    monkeypatch.setattr(T, "load_prices", lambda c: None)
    monkeypatch.setitem(T.RATES, "USD", 45.0)
    monkeypatch.setenv("CRM_SYNC_KEY", "k")
    return c


def state(**r):
    return {"sent": {str(i): {"cat": CAT, "uah": (i + 1) * 200000} for i in range(12)},
            "comm_sent": {"zkR-1": {"tid": "R-1", "title": "Гібридна СЕС на 125 кВт", "url": "https://x", "cat": CAT, "at": T.now_ts(), "digest": True, "final": True, **r}}}


def test_enrich_page(monkeypatch):
    c, st = cfg(monkeypatch), state()
    monkeypatch.setattr(T, "http", lambda *a, **k: (PAGE % "не визначено").encode())
    assert T.crm_enrich(st, c) == 1
    d = T.crm_docs(st)["czkR-1"]
    assert "Іршанськ" in d["place"] and "Житомирська обл." in d["place"] and d["place_kind"] == "object"
    assert d["est_by"] == "calc" and 1e6 < d["est"] < 9e6 and "uah" not in d and "125 кВт" in d["vol"]
    assert d["kind"] == "both"
    assert T.crm_enrich(st, c) == 0  # второй раз не открываем


def test_budget_and_failures(monkeypatch):
    c, st = cfg(monkeypatch), state()
    monkeypatch.setattr(T, "http", lambda *a, **k: (PAGE % "2 500 000,00 грн").encode())
    T.crm_enrich(st, c)
    assert T.crm_docs(st)["czkR-1"]["uah"] == 2500000
    st = state(title="Тендер на Постачання та встановлення сонячних енерго систем для закладів охорони здоров’я в Миколаївській та Запорізькій областях")
    def boom(*a, **k): raise OSError("нет связи")
    monkeypatch.setattr(T, "http", boom)
    assert [T.crm_enrich(st, c) for _ in range(3)] == [0, 0, 1]
    d = T.crm_docs(st)["czkR-1"]
    assert d["place"] == "Миколаївська обл., Запорізька обл." and d["kind"] == "both"
    assert d["est_by"] == "similar" and "кВт" not in (d.get("vol") or "") and d["est_lo"] < d["est"] < d["est_hi"]


def test_closed_skipped(monkeypatch):
    c = cfg(monkeypatch)
    for r in ({"end": "2020-01-01T00:00:00+02:00"}, {"award": {"name": "x"}}, {"at": 1}):
        assert T.crm_enrich(state(**r), c) == 0


def test_kinds_and_regions(monkeypatch):
    c = cfg(monkeypatch)
    k = lambda s: T.crm_kind({"title": s, "items": []}, c)
    assert k("Закупівля сонячних панелей") == "supply"
    assert k("Виконання будівельних, монтажних робіт: сонячна електростанція") == "install"
    assert k("Поставка та монтаж СЕС") == "both"
    assert T.title_regions("встановлення СЕС в соціальних установах в м. Харків та в Дніпропетровській області") == "м. Харків, Дніпропетровська обл."
    assert k("Обладнання та матеріали для монтажу сонячної електростанції (СЕС)") == "supply"
    assert k("комплекти обладнання для сонячної електростанції (2 комплекти)") == "supply"
    pl = lambda s: T.crm_place({"title": s, "items": []}, c)
    assert pl("Реконструкція за адресою: Дніпропетровська область, село Саївка, вулиця Дніпровська, 31 шляхом встановлення СЕС")[0].endswith("вулиця Дніпровська, 31")
    assert pl("Нове будівництво СЕС по вул. Дачній, 44-в в м. Первомайську, Миколаївська область")[0].startswith("вул. Дачній, 44-в, м. Первомайську")
    assert pl("Нове будівництво СЕС по вул. Дачній, 44-в в м. Первомайську, Миколаївська область (Коригування)")[0] == "вул. Дачній, 44-в, м. Первомайську, Миколаївська обл."
    assert T.clean_place("робіт /Address: Mykhailivka settlement, Mykolaiv oblast") == "Mykhailivka settlement, Mykolaiv oblast"
    assert T.MULTI.search("СЕС для закладів охорони здоров’я") and T.MULTI.search("LOT 1-2 Tender") and not T.MULTI.search("Гібридна СЕС за об'єктом школа")
    assert T.title_regions("Гібридна СЕС на 125 кВт") == ""


def test_lots_and_foreign_office(monkeypatch):
    c, st = cfg(monkeypatch), state()
    monkeypatch.setattr(T, "load_prices", lambda c: [{"group": "Инверторы 1 фаза", "name": "Deye 6 кВт", "spec": "6 кВт", "price": 1000.0}])
    r = {"title": "x", "cat": CAT, "place": "Avenue de Verdun 10 A, Meylan", "place_kind": "buyer"}
    title = "LOT 1-2 Tender: закупівля інверторів, акумуляторів та сонячної електростанції для установ"
    T.crm_info(st, c, r, {"title": title, "items": [], "_positions": [(title, 2)],
                          "procuringEntity": {"address": {"region": "Avenue de Verdun 10 A, Meylan, Auvergne-Rhône-Alpes"}}})
    assert r["est_by"] == "similar" and "place" not in r


if __name__ == "__main__":
    import pytest
    for name, f in [x for x in globals().items() if x[0].startswith("test_")]:
        with pytest.MonkeyPatch.context() as mp:
            f(mp)
        print("ok", name)
