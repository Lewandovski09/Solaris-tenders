"""Коммерческие тендеры: разбор SmartTender (JSON) и Zakupivli.Pro (HTML), правило по региону."""
import json, os, sys, tempfile
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ["STATE_DIR"] = tempfile.mkdtemp()
os.environ.pop("TELEGRAM_TOKEN", None)
import tenders as T

cfg = T.load_config(); cfg["commercial"]["smarttender"] = True; cfg["digest"] = {"enabled": False}

def st_item(i, subject, code, region):
    return {"Id": i, "Number": str(i), "Subject": subject, "InitialRate": {"Amount": 0.0},
            "Organizer": {"Title": "ТОВ Тест", "Address": {"RegionTitle": region}},
            "Classification": {"Code": code}, "TenderingPeriod": {"DateEnd": "2099-01-01T10:00:00"},
            "BiddingTypeInfo": {"Title": "Відкритий тендер на закупівлю"}}

st_page = {"Tenders": [
    st_item(1, "Виконання робіт під ключ: мережева СЕС 80 кВт", "45310000-3", "Київська область"),         # главная категория, Киев → да
    st_item(2, "Щітка телескопічна для очищення панелей СЕС", "39224300-1", "Київська область"),           # товар без монтажа → нет
    st_item(3, "Технічне обслуговування генераторів", "50532300-6", "Київська область"),                   # генератор не в Одессе → нет
    st_item(4, "Підключення резервного живлення (генератор) на складі", "45310000-3", "Одеська область"),  # Одесса → да
    st_item(5, "Склоочисники до тепловозів", "34630000-2", "Дніпропетровська область"),                    # не наше
]}

li = '''<li class="zkb-list__row qa_purchase_list"> <div class="zkb-list__id-line"><p> ID: <span class="h-select-all"> {id} </span></p></div>
<h3><a class="zkb-list__heading qa_title_link" href="https://zakupivli.pro/commercial/tenders/{lid}" data-x="1"> <span class="js-show-split-text"> {title} </span> </a></h3>
<button type="button" class="zkb-company-bubble h-button-reset js-bubble__toggle" aria-label="{company}">x</button>
<div class="zkb-list__date-item"><span class="h-color-grey">Прийом пропозицій</span> <div> 30 лист. 20:51 – 31 груд. 11:00 </div></div>
<p class="zkb-list__price-value"> {price} </p></li>'''
zk_list = "".join([
    li.format(id="R-UA-2026-11-30-1000201-k", lid="r-ua-2026-11-30-1000201-k", title="Встановлення гібридної сонячної електростанції 30 кВт", company="ТОВ Агро", price="2 450 000,00 грн"),
    li.format(id="R-UA-2026-11-30-1000202-k", lid="r-ua-2026-11-30-1000202-k", title="Закупівля води бутильованої", company="ТОВ ДТЕК", price="не визначено"),
])
zk_detail = """<div>Адреса:</div><div>Україна, 65000, Одеська обл., м. Одеса, вул. Тестова 1</div>
<div>Код CPV:</div><div>45310000-3 Електромонтажні роботи</div><div>Місце доставки:</div><div>Одеська обл., Ізмаїл</div>"""

sent = []
et_list = {"result": {"tender": [
    {"id": "e1" * 16, "number": "UA-2026-11-30-1", "title": "Монтаж сонячної електростанції 50 кВт на складі", "organizationFullName": "ТОВ Логістик",
     "tenderEndDate": "2099-01-01T10:00:00+02:00", "isClosed": False, "publicBudget": 0, "isPaidParticipation": False},
    {"id": "e2" * 16, "number": "UA-2026-11-30-2", "title": "Картридж Canon", "organizationFullName": "ПрАТ Х",
     "tenderEndDate": "2099-01-01T10:00:00+02:00", "isClosed": False, "publicBudget": 0}]}}
et_detail = {"result": {"regionTitle": "Одеська область", "cityTitle": "Одеса", "description": "",
                        "lots": [{"items": [{"cpv": {"code": "45310000-3", "description": "Електромонтажні роботи"}}]}]}}

cf_data = {"releases": [
    {"ocid": "ocds-b5fd17-aaaa", "buyer": {"name": "Chemonics International, Inc."},
     "tender": {"title": "Turnkey installation of hybrid solar power plant for a hospital in Odesa", "description": "Ukraine, Odesa oblast",
                "tenderPeriod": {"endDate": "2099-01-01T15:00:00Z"}, "value": {"amount": 1, "currency": "GBP"}}},
    {"ocid": "ocds-b5fd17-bbbb", "buyer": {"name": "Chemonics International, Inc."},
     "tender": {"title": "Procurement of Monocrystalline Photovoltaic Solar Modules", "description": "Ukraine",
                "tenderPeriod": {"endDate": "2099-01-01T15:00:00Z"}}}], "links": {}}

def undp_row(nid, title, office, deadline="15-Dec-30<br>10:00 AM (New York time)"):
    cell = '<div class="vacanciesTable__cell"><div class="vacanciesTable__cell__label">\r\n {} \r\n</div>\r\n <span>{}</span></div>'
    return (f'<a href="view_negotiation.cfm?nego_id={nid}" class="vacanciesTableLink vacanciesTable__row">'
            + cell.format("Title", title) + cell.format("Ref No", f"UNDP-UKR-{nid}") + cell.format("UNDP Office/Country", office)
            + cell.format("Process", "RFQ - Request for quotation") + cell.format("Deadline", f"<nobr>{deadline}</nobr>")
            + cell.format("Posted", "<nobr>01-Dec-26</nobr>") + "</a>")
undp_page = "".join([
    undp_row(1, "Installation of hybrid solar power plants for hospitals in Odesa oblast", "UNDP-UKR/UKRAINE"),   # да
    undp_row(2, "Supply of solar PV modules", "UNDP-UKR/UKRAINE"),                                         # поставка без монтажа — нет
    undp_row(3, "Installation of solar panels for schools", "UNDP-KEN/KENYA"),                              # не Украина — нет
    undp_row(4, "Purchase of IT equipment", "UNDP-UKR/UKRAINE"),                                            # не наше
])
undp_detail = "<h2>Introduction</h2><p>Turnkey installation of 3 hybrid PV systems with LiFePO4 storage, Odesa oblast</p>"

def fake_http(url, data=None, headers=None, timeout=30, retries=3):
    if "undp.org/search.cfm" in url:
        return undp_page.encode()
    if "view_negotiation" in url:
        return (undp_detail if url.endswith("=1") else "<h2>Introduction</h2><p>Delivery of 200 PV modules to Kyiv warehouse</p>").encode()
    if "contractsfinder" in url:
        return json.dumps(cf_data).encode()
    if "GetTenders" in url and "e-tender" in url:
        return json.dumps(et_list if data["page"] == 1 else {"result": {"tender": []}}).encode()
    if "GetTender" in url and "e-tender" in url:
        return json.dumps(et_detail).encode()
    if "smarttender" in url:
        page = data["searchParam"]["Page"]
        return json.dumps(st_page if page == 1 else {"Tenders": []}).encode()
    if "commercial/tenders?p=" in url:
        return (zk_list if url.endswith("p=1") else "").encode()
    if "commercial/tenders/" in url:
        return zk_detail.encode()
    raise RuntimeError(url)
T.http = fake_http
T.TG.send = lambda self, text, buttons=None, chat=None, reply_to=None: sent.append((text, buttons)) or len(sent)
st = {}
T.commercial_scan(st, cfg, T.TG())
titles = [t.split("\n")[4] for t, _ in sent]
for t, b in sent:
    print("---\n" + __import__("re").sub(r"<[^>]+>", "", t)); print([x["text"] for row in b for x in row])
print("TITLES", titles)
assert len(sent) == 8, titles   # с 03.12 поставка тоже приходит, с пометкой
assert sum("Поставка</b> (без монтажа)" in t for t, _ in sent) == 2 and not any("Щітка" in t for t, _ in sent)
assert any("UNDP" in t and "hospitals in Odesa" in t and "Одесская область" in t for t, _ in sent)
assert any("Донорский" in t and "hospital in Odesa" in t and "Монтаж</b>" in t for t, _ in sent)
assert any("E-Tender" in t and "Одесская область" in t and "50 кВт" in t for t, _ in sent)
assert any("80 кВт" in t for t, _ in sent) and any("складі" in t for t, _ in sent) and any("гібридної" in t for t, _ in sent)
assert any("Одеська обл" in t for t, _ in sent if "гібридної" in t)
# повторный запуск через час — без повторов
st["commercial"]["last"] = 0; sent.clear(); T.commercial_scan(st, cfg, T.TG()); assert not sent
# кнопки работают для коммерческих
key = next(iter(st["comm_sent"]))
class G:
    chat = "-1"
    calls = []
    def call(self, m, p, quiet=False): self.calls.append((m, p)); return {"ok": True}
g = G()
T.handle_vote(st, g, {"id": "1", "data": f"v:y:c{key[:16]}", "from": {"first_name": "Георгий"}, "message": {"chat": {"id": -1}, "message_id": 3}})
kb = [p for m, p in g.calls if m == "editMessageReplyMarkup"][0]["reply_markup"]["inline_keyboard"]
assert kb[0][0]["url"].startswith("https://") and kb[1][0]["text"] == "👍 Берём ✓", kb
print("\nКоммерческие тендеры — ОК")
