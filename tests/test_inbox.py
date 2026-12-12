"""Мгновенные кнопки: файлы, которые кладёт приёмник webhook/api/tg.js, читает handle_commands.
Файлы шифрует настоящий JS-код приёмника (нужен node; без него тест пропускается)."""
import json, os, shutil, subprocess, sys, tempfile
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
if not shutil.which("node"):
    print("node нет — тест пропущен")
    sys.exit(0)
os.environ["STATE_DIR"] = tempfile.mkdtemp()
INBOX = tempfile.mkdtemp()
os.environ["INBOX_DIR"] = INBOX
os.environ["INBOX_KEY"] = KEY = "test-inbox-key-123"
os.environ["TELEGRAM_TOKEN"] = "x"
os.environ["TELEGRAM_CHAT_ID"] = "-100"
import tenders as T

calls = []
T.TG.call = lambda self, method, payload, quiet=False: calls.append((method, payload)) or {"ok": True, "result": []}
T.TG.send = lambda self, text, buttons=None, chat=None, reply_to=None: calls.append(("send", text)) or 1


def put(upd, name=None):
    js = "process.stdout.write(require(process.argv[1]).encode(JSON.parse(process.argv[2]), process.argv[3]))"
    out = subprocess.run(["node", "-e", js, os.path.join(ROOT, "webhook/api/tg.js"), json.dumps(upd), KEY],
                         capture_output=True, text=True, check=True).stdout
    path = os.path.join(INBOX, f"{name or upd['update_id']}.txt")
    open(path, "w").write(out)
    return path


key = "zkR-UA-2026-12-05-000123"
st = {"tg_offset": 100, "tg_webhook": True,
      "comm_sent": {key: {"tid": "UA-2026-12-05-000123", "title": "СЕС", "mid": 55, "url": "https://x", "at": 1}}}
cq = {"id": "cq1", "data": f"v:y:{T.cb_key(key)}", "from": {"id": 7, "first_name": "Іван"},
      "message": {"message_id": 55, "chat": {"id": -100}}}
put({"update_id": 101, "callback_query": cq})
put({"update_id": 99, "callback_query": dict(cq, id="old", data=f"v:n:{T.cb_key(key)}")})  # уже обработано раньше
put({"update_id": 102, "message": {"chat": {"id": -100}, "text": "/status@bot"}})
bad = put({"update_id": 103, "message": {"chat": {"id": -100}, "text": "/help"}})
lines = open(bad).read().split("\n")
lines[2] = "0" * 64  # подделанная подпись
open(bad, "w").write("\n".join(lines))

T.handle_commands(st, T.TG(), {})

methods = [m for m, _ in calls]
assert "getUpdates" not in methods, "при включённом приёмнике getUpdates не вызывается"
assert st["comm_sent"][key]["votes"]["y"] == ["Іван"], st["comm_sent"][key]
assert "n" not in st["comm_sent"][key]["votes"] or not st["comm_sent"][key]["votes"]["n"], "старое событие (99) не обрабатывается"
assert any(m == "editMessageReplyMarkup" for m in methods), "карточка обновлена"
assert any(m == "send" and "Bot" not in str(p) for m, p in calls), "ответ на /status"
assert not any(m == "send" and "Памятка" in str(p) for m, p in calls), "файл с подделанной подписью пропущен"
assert any(m == "send" and "не расшифровались" in str(p) for m, p in calls), "предупреждение о битом файле"
assert st["tg_offset"] == 103, st["tg_offset"]

# повторный запуск с теми же файлами (ветка ещё не почищена) — ничего не делает повторно
calls.clear()
T.handle_commands(st, T.TG(), {})
assert not any(m == "editMessageReplyMarkup" for m, _ in calls)
assert st["comm_sent"][key]["votes"]["y"] == ["Іван"]

# приёмник выключен: снова getUpdates
st["tg_webhook"] = False
for f in os.listdir(INBOX):
    os.remove(os.path.join(INBOX, f))
calls.clear()
T.handle_commands(st, T.TG(), {})
assert [m for m, _ in calls] == ["getUpdates"], calls

# что приёмник пропускает к боту
js = """const w=require(process.argv[1]).wanted; const s='-100'; const r=[
 w({callback_query:{message:{chat:{id:-100}}}},s), w({callback_query:{message:{chat:{id:5}}}},s),
 w({message:{chat:{id:5},text:'/id'}},s), w({message:{chat:{id:5},text:'привіт'}},s),
 w({message:{chat:{id:-100},text:'/status'}},s), w({message:{chat:{id:-100},text:'просто текст'}},s),
 w({message:{chat:{id:-100},document:{},reply_to_message:{}}},s)]; process.stdout.write(JSON.stringify(r))"""
got = json.loads(subprocess.run(["node", "-e", js, os.path.join(ROOT, "webhook/api/tg.js")],
                                capture_output=True, text=True, check=True).stdout)
assert got == ["-100", None, "5", None, "-100", None, "-100"], got
print("inbox ok")
