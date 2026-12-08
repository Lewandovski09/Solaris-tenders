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

# карточка ПРООН так, как её присылает Telegram: текст + entities (смещения в UTF-16, эмодзи = 2 единицы)
card = ("💼 Донорский тендер · UNDP Україна\n☀️ СЭС / панели · Одесская область\n🛠 Монтаж (с установкой)\n\n"
        "Supply and installation of solar PV for hospitals\n\n🏢 Заказчик: UNDP\n"
        "ℹ️ Это адрес компании; где объект — смотрите в документации\n💰 Ожидаемая стоимость: не указана")
def u16(sub):
    a = card.index(sub)
    return {"offset": len(card[:a].encode("utf-16-le")) // 2, "length": len(sub.encode("utf-16-le")) // 2}
ents = [dict(u16("Донорский тендер"), type="bold"), dict(u16("СЭС / панели"), type="bold"),
        dict(u16("Supply and installation of solar PV for hospitals"), type="bold")]
kb = {"inline_keyboard": [[{"text": "Открыть", "url": "u"}], [{"text": "👍 Берём: Vitalii", "callback_data": "y"}]]}
st = {"comm_sent": {"unX1": {"tid": "UNDP-1", "mid": 500, "src": "UNDP Україна", "url": "u"}}}
msg = {"chat": {"id": -100}, "message_id": 77,
       "reply_to_message": {"message_id": 500, "text": card, "entities": ents, "reply_markup": kb},
       "document": {"file_id": "f1", "file_name": "ТЗ.docx"}}
assert T.handle_doc_reply(st, cfg, TG(), msg)
rec = st["comm_sent"]["unX1"]
assert rec["place_manual"] == "Одеська обл., м. Ізмаїл, вул. Миру, 10" and "ТЗ.docx" in rec["place_src"]
e = edited[-1]  # карточка поправлена на месте
assert e["message_id"] == 500 and e["reply_markup"] == kb
assert "🎯 Объект: <b>Одеська обл., м. Ізмаїл, вул. Миру, 10</b> <i>(из файла ТЗ.docx)</i>" in e["text"]
assert "<b>Донорский тендер</b>" in e["text"] and "<b>СЭС / панели</b>" in e["text"]
assert "<b>Supply and installation of solar PV for hospitals</b>" in e["text"]
assert "адрес компании" not in e["text"] and "🔄 обновлено" in e["text"]
lines = e["text"].split("\n")
assert lines.index([l for l in lines if l.startswith("🎯")][0]) == lines.index("🏢 Заказчик: UNDP") + 1
text, reply_to = sent[-1]
assert reply_to == 500 and "Главное из документации" in text and "Адрес объекта добавлен в карточку" in text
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
