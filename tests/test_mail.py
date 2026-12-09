"""Почта: читаем только ярлык Tenders, режем рассылку на тендеры, без повторов."""
import os, sys, tempfile, re
from email.mime.text import MIMEText
from email.mime.multipart import MIMEMultipart
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ["STATE_DIR"] = tempfile.mkdtemp()
os.environ["MAIL_USER"] = "x@gmail.com"; os.environ["MAIL_APP_PASSWORD"] = "abcd efgh ijkl mnop"
os.environ.pop("TELEGRAM_TOKEN", None)
import tenders as T
cfg = T.load_config(); cfg["digest"] = {"enabled": False}

html_body = """<p>Нові тендери за вашою підпискою:</p>
<p><a href="https://smarttender.biz/komertsiyni-torgy/111/">Монтаж гібридної сонячної електростанції 30 кВт, м. Одеса</a></p>
<p>Замовник: ТОВ Агро. Прийом до 10.12.2026</p>
<p><a href="https://smarttender.biz/komertsiyni-torgy/222/">Канцтовари для офісу</a></p>
<p><a href="https://smarttender.biz/komertsiyni-torgy/333/">Встановлення системи резервного живлення (інвертор, АКБ) на складі</a></p>
<p>Київська область</p>"""
m = MIMEMultipart("alternative"); m["Subject"] = "Нові тендери SmartTender"; m["From"] = "Mercell <noreply@mercell.com>"
m.attach(MIMEText(html_body, "html", "utf-8"))
RAW = m.as_bytes()

class FakeIMAP:
    selected = None
    def __init__(self, *a, **k): pass
    def login(self, u, p): assert p == "abcdefghijklmnop"
    def select(self, box, readonly=False):
        FakeIMAP.selected = (box, readonly); return ("OK", [b"1"])
    def response(self, k): return ("OK", [b"777"])
    def uid(self, cmd, *args):
        if cmd == "search": return ("OK", [b"5"])
        if cmd == "fetch":
            assert "PEEK" in args[1]  # не помечаем прочитанным
            return ("OK", [(b"5 (BODY[] {1}", RAW), b")"])
    def logout(self): pass
T.imaplib.IMAP4_SSL = FakeIMAP
sent = []
T.TG.send = lambda self, text, buttons=None, chat=None, reply_to=None: sent.append((text, buttons)) or len(sent)
st = {}
T.mail_scan(st, cfg, T.TG())
for t, b in sent:
    print("---\n" + re.sub(r"<[^>]+>", "", t)); print([x.get("url", x["text"]) for row in b for x in row][:1])
assert FakeIMAP.selected == ('"Tenders"', True)
assert len(sent) == 2, len(sent)           # СЭС в Одессе + резервное питание (главная категория, другая область); канцтовары — нет
assert sent[0][1][0][0]["url"].endswith("/111/")
sent.clear(); T.mail_scan(st, cfg, T.TG()); assert not sent   # то же письмо второй раз не шлём
print("\nПочта — ОК")
