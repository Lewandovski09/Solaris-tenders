"""Документация ответом на карточку в группе: адрес объекта в карточку + «Главное из документации»."""
import io, os, sys, zipfile
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.chdir(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import tenders as T

cfg = T.load_config()


def docx(text):
    b = io.BytesIO()
    with zipfile.ZipFile(b, "w") as z:
        z.writestr("word/document.xml", "<w:document><w:body>" + "".join(
            f"<w:p><w:r><w:t>{p}</w:t></w:r></w:p>" for p in text.split("\n")) + "</w:body></w:document>")
    return b.getvalue()


TZ = """Технічне завдання
Місце виконання робіт: Одеська обл., м. Ізмаїл, вул. Миру, 10. Строк виконання робіт — до 25.12.2026.
Комерційні пропозиції приймаються без ПДВ.
Оплата здійснюється протягом 10 банківських днів після підписання акту виконаних робіт.
Гарантійний строк на обладнання не менше 24 місяців, на монтажні роботи 12 місяців.
Учасник повинен мати досвід виконання не менше 2 аналогічних договорів на монтаж СЕС.
Учасник повинен надати кошторис та копії сертифікатів на обладнання.
Невідповідність вимогам призводить до дискваліфікації пропозиції.
Інвертор гібридний 10 кВт, 3 фази, Deye SUN-10K-SG04LP3 або аналог.
Умови оплати"""

sent, edited = [], []


class TG:
    token, chat, dry, sent_now = "x", "-100", False, 0

    def call(self, m, p, quiet=False):
        if m == "editMessageText":
            edited.append(p)
        return {"ok": True}

    def send(self, text, buttons=None, chat=None, reply_to=None):
        sent.append((text, reply_to))
        return 999


T.tg_file = lambda tg, fid, max_mb=20: {"f1": docx(TZ), "f2": b"%PDF-1.4 nothing"}[fid]
T.relocate = lambda st, cfg, tg, arg: edited.append(arg)

st = {"comm_sent": {"zkR-UA-9": {"tid": "R-UA-9", "mid": 500, "src": "Zakupivli.Pro", "url": "u"}}}
msg = {"chat": {"id": -100}, "message_id": 77, "reply_to_message": {"message_id": 500},
       "document": {"file_id": "f1", "file_name": "ТЗ.docx"}}
assert T.handle_doc_reply(st, cfg, TG(), msg)
rec = st["comm_sent"]["zkR-UA-9"]
assert rec["place_manual"] == "Одеська обл., м. Ізмаїл, вул. Миру, 10" and "ТЗ.docx" in rec["place_src"]
assert edited == ["R-UA-9"]  # карточка обновлена
text, reply_to = sent[-1]
assert reply_to == 500 and "Главное из документации" in text
for part in ("🧾 НДС", "без ПДВ", "💳 Оплата", "банківських днів", "🛡 Гарантия", "24 місяців", "👷 Требования",
             "аналогічних", "📑 Что приложить", "кошторис", "⚠️ Риски", "дискваліфікації", "⚙️ Оборудование", "Deye"):
    assert part in text, part
assert "• Умови оплати" not in text  # пустой заголовок не попадает

# не текстовый PDF (скан) — честное сообщение
msg2 = dict(msg, document={"file_id": "f2", "file_name": "scan.pdf"})
T.handle_doc_reply(st, cfg, TG(), msg2)
assert "не нашёл текста" in sent[-1][0]

# ответ не на карточку — не трогаем
assert not T.handle_doc_reply(st, cfg, TG(), dict(msg, reply_to_message={"message_id": 1}))
print("Документация ответом на карточку — ОК")
