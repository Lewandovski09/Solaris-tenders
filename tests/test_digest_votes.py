"""Кнопки под списком тендеров и решения из CRM в группе."""
import os, sys, tempfile
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("STATE_DIR", tempfile.mkdtemp())
import tenders as T


class TG:
    dry, token, chat, thread = False, "t", "-1001", 3

    def __init__(self): self.sent, self.calls, self.n = [], [], 500
    def send(self, text, buttons=None, chat=None, reply_to=None):
        self.n += 1; self.sent.append((self.n, text, buttons, reply_to)); return self.n
    def call(self, m, p, quiet=False): self.calls.append((m, p)); return {"ok": True}


def rec(n, **k):
    return {"tid": f"R-{n}", "title": f"СЕС {n}", "at": T.now_ts(), "digest": True, "final": True, "mid": None, "cat": "☀️ СЭС",
            "url": f"https://zakupivli.pro/{n}", "src": "Zakupivli.Pro", "info": 4, "place": f"м. Харків, вул. {n}", "place_kind": "object", **k}


def test_votes(monkeypatch):
    monkeypatch.setattr(T, "_digest_still_open", lambda x, now: True)
    monkeypatch.setattr(T, "checkpoint", lambda *a, **k: None)
    monkeypatch.setenv("CRM_SYNC_KEY", "k")
    st = {"comm_sent": {"zkR-1": rec(1), "zkR-2": rec(2), "et" + "a" * 30: rec(3), "zkR-old": rec(4, at=0)},
          "sent": {"b" * 32: {"tid": "UA-7", "title": "Госзакупка", "at": 1, "silent": True}}}
    tg = TG()
    T.requeue_open(st)
    assert len(st["digest"]["queue"]) == 3  # старый без срока не повторяем
    T.send_digest(st, {}, tg, force=True)
    kb = tg.sent[0][2]
    assert len(kb) == 1 and len(kb[0]) == 1 and kb[0][0]["url"].endswith("/#tend")
    st["comm_sent"]["zkR-9"] = rec(9, digest=False, mid=77)
    picks = [{"id": "czkR-1", "pick": "y", "by": "Георгий", "at": 10}, {"id": "czkR-2", "pick": "n", "by": "Георгий", "at": 10}, {"id": "czkR-9", "pick": "y", "by": "Георгий", "at": 10}]
    monkeypatch.setattr(T, "http_json", lambda url, **k: {"ok": True, "picks": picks, "rate": "45,50"})
    tg.calls.clear()
    assert T.crm_pull(st, tg) == 2 and st["crm_rate"] == 45.5  # «не наше» — без сообщения
    t = tg.sent[-1][1]
    assert "👍 <b>Берём</b>" in t and "СЕС 1" in t and "СЕС 9" in t and "СЕС 2" not in t and "Георгий" not in t
    assert len(tg.calls) == 1 and tg.calls[0][1]["message_id"] == 77 and tg.calls[0][1]["reply_markup"]["inline_keyboard"][1][0]["text"] == "👍 Берём ✓"
    n = len(tg.sent)
    assert T.crm_pull(st, tg) == 0 and len(tg.sent) == n  # второй раз не повторяем
    picks[:] = [{"id": "czkR-1", "pick": "", "by": "Георгий", "at": 20}, {"id": "czkR-2", "pick": "", "by": "Г", "at": 20}]
    assert T.crm_pull(st, tg) == 1 and "Передумали" in tg.sent[-1][1]
    monkeypatch.setattr(T, "http_json", lambda url, **k: {"ok": True})
    assert T.crm_pull(st, tg) == 0


def test_card_buttons():
    st, tg = {"comm_sent": {"zkR-1": rec(1, digest=False, mid=77)}}, TG()
    T.handle_vote(st, tg, {"id": "1", "data": "v:n:" + T.cb_key("zkR-1"), "from": {"id": 1, "first_name": "Ан"}, "message": {"message_id": 77, "chat": {"id": -1001}}})
    kb = tg.calls[0][1]["reply_markup"]["inline_keyboard"]
    assert kb[0][0]["url"] and kb[1][1]["text"] == "👎 Не наше ✓"
