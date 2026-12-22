"""Переезд в раздел другой группы: сообщения идут в раздел, старые номера карточек больше не используются."""
import os, sys, tempfile
from datetime import datetime, timedelta, timezone
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("STATE_DIR", tempfile.mkdtemp())
import tenders as T


def make(monkeypatch, chat, ok=True, no_thread=False):
    monkeypatch.setenv("TELEGRAM_TOKEN", "t"); monkeypatch.setenv("TELEGRAM_CHAT_ID", chat); monkeypatch.setattr(T, "TG_GAP_SEC", 0)
    tg, log = T.TG(), []
    def call(m, p, quiet=False):
        log.append((m, dict(p)))
        if no_thread and p.get("message_thread_id"):
            tg.err = "Bad Request: message thread not found"; return None
        return {"ok": True, "result": {"message_id": 500 + len(log)}} if ok else None
    tg.call = call
    return tg, log


def test_move(monkeypatch):
    end = (datetime.now(timezone.utc) + timedelta(days=3)).isoformat()
    st = {"comm_sent": {"a": {"mid": 40, "title": "СЭС", "end": end, "url": "https://x"}, "b": {"mid": None, "title": "z"}}, "sent": {}}
    tg, log = make(monkeypatch, "-1001")
    assert tg.thread is None and T.chat_moved(st, tg) is False and not log and st["comm_sent"]["a"]["mid"] == 40
    tg, log = make(monkeypatch, "-1002/3", ok=False)
    assert T.chat_moved(st, tg) is None and st["comm_sent"]["a"]["mid"] == 40  # бота ещё нет в группе — ничего не меняем
    tg, log = make(monkeypatch, "-1002/3")
    assert T.chat_moved(st, tg) is True and log[0][1]["chat_id"] == "-1002" and log[0][1]["message_thread_id"] == 3 and "СЭС" in log[0][1]["text"]
    assert st["comm_sent"]["a"]["mid"] == -40 and "-1002" not in str(st) and T.chat_moved(st, tg) is False
    log.clear(); tg.send("итог", reply_to=-40); assert "reply_to_message_id" not in log[0][1]
    tg, log = make(monkeypatch, "-1002/3", no_thread=True)
    assert tg.send("x") and "message_thread_id" not in log[-1][1]
