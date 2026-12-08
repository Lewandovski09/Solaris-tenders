"""Обновление уже присланных карточек (relocate): место объекта, голоса сохраняются."""
import sys,os,json
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.chdir(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import tenders as T
cfg=T.load_config()
calls=[]
class TG:
    dry=False; chat="-1"
    def call(s,m,p,quiet=False): calls.append((m,p)); return {"ok":True}
    def send(s,*a,**k): return 1
lst='''<li class="zkb-list__row"> <p> ID: <span class="h"> R-UA-1 </span></p>
<h3><a class="zkb-list__heading x" href="https://zakupivli.pro/commercial/tenders/r-ua-1"> <span class="s"> Встановлення гібридної сонячної електростанції </span> </a></h3>
<button class="zkb-company-bubble" aria-label="NGO">x</button>
<div><span class="h">Прийом пропозицій</span> <div> 30 лист. 20:51 – 18 груд. 13:00 </div></div><p class="zkb-list__price-value"> не визначено </p></li>'''
det='''<div>Адреса:</div><div>м. Київ</div><div>Код CPV:</div><div>45310000-3 Роботи</div><a href="https://my.zakupivli.pro/api/files/rfp/1">f</a>'''
def http(url,**k):
    if "?p=" in url: return lst.encode()
    if url.endswith("r-ua-1"): return det.encode()
    if "GetTender" in url: return json.dumps({"result":{"title":"Портативна зарядна станція LiFePO4 3000 Вт·год","bidOrganizerTitle":"ГО","description":"Закупівля станції","lots":[]}}).encode()
    raise RuntimeError(url)
T.http=http
import io,zipfile
b=io.BytesIO(); z=zipfile.ZipFile(b,"w"); z.writestr("xl/sharedStrings.xml","<sst><si><t>Place of delivery: Одеська обл., с. Виноградівка</t></si></sst>"); z.close()
T.fetch_doc=lambda u,max_mb=15:(b.getvalue(),"spec.xlsx")
st={"comm_sent":{"zkR-UA-1":{"tid":"R-UA-1","title":"x","mid":277,"home":False,"url":"https://zakupivli.pro/commercial/tenders/r-ua-1","src":"Zakupivli.Pro","end":"2026-12-18T13:00:00+02:00","votes":{"y":["Vitalii"]}},
 "etabc":{"tid":"UA-2","title":"y","mid":279,"home":False,"url":"u2","src":"E-Tender","end":"2026-12-11T18:00:00+02:00"}}}
T.relocate(st,cfg,TG(),"R-UA-1,UA-2")
texts = {p["message_id"]: (p["text"], p["reply_markup"]) for m, p in calls if m == "editMessageText"}
assert set(texts) == {277, 279}
t1, kb1 = texts[277]
assert "🎯 Объект: <b>Одеська обл., с. Виноградівка" in t1 and "место объекта найдено" in t1 and "Одесская область" in t1
assert kb1["inline_keyboard"][1][0]["text"] == "👍 Берём: Vitalii"
assert st["comm_sent"]["zkR-UA-1"]["home"] is True
t2, _ = texts[279]
assert "🎯 Объект: <b>не указан</b>" in t2 and "в открытых данных его нет" in t2
print("Обновление карточек — ОК")
