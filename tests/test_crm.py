"""Передача тендеров в CRM: только изменения, без секрета — тишина, после сбоя — повтор."""
import os, sys, tempfile
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("STATE_DIR", tempfile.mkdtemp())
import tenders as T


def test_crm(monkeypatch):
    calls = []
    monkeypatch.setattr(T, "http_json", lambda url, **kw: calls.append(kw) or {"ok": True})
    st = {"sent": {"a" * 32: {"tid": "UA-1", "title": "СЭС", "at": 1, "home": True}},
          "comm_sent": {f"zkR-{n}": {"tid": f"R-{n}", "title": "АКБ", "at": 1, "src": "Zakupivli.Pro", "url": "https://x", "votes": {"y": ["Ivan"], "u": {"7": ["y", "Ivan"]}}} for n in range(35)}}
    monkeypatch.delenv("CRM_SYNC_KEY", raising=False)
    assert T.crm_sync(st) == 0 and not calls
    monkeypatch.setenv("CRM_SYNC_KEY", "k")
    assert T.crm_sync(st) == 36 and [len(c["data"]["ops"]) for c in calls] == [30, 6]
    ops = {o["id"]: o for c in calls for o in c["data"]["ops"]}
    assert ops["t" + "a" * 16]["data"]["url"].endswith("UA-1") and ops["czkR-0"]["merge"]
    assert ops["czkR-0"]["data"]["votes"] == {"y": ["Ivan"], "n": []}  # id людей из Telegram в CRM не уходят
    assert T.crm_sync(st) == 0
    st["comm_sent"]["zkR-3"]["final"] = True
    assert T.crm_sync(st) == 1

    def boom(*a, **k):
        raise RuntimeError("нет связи")
    st["comm_sent"]["zkR-4"]["final"] = True
    monkeypatch.setattr(T, "http_json", boom)
    try:
        T.crm_sync(st); assert False
    except RuntimeError:
        pass
    monkeypatch.setattr(T, "http_json", lambda url, **kw: {"ok": True})
    assert T.crm_sync(st) == 1
