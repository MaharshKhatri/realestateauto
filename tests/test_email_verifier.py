from __future__ import annotations

import requests

from engine import email_verifier as ev


class Resp:
    def __init__(self, data, code=200):
        self._d, self.status_code = data, code

    def json(self):
        return self._d


def setup(monkeypatch, tmp_path, keys=("MEV_API_KEY", "EMAILABLE_API_KEY", "CAMPAIGNKIT_API_KEY")):
    monkeypatch.setattr(ev, "load_dotenv", lambda: None)
    for k in ("MEV_API_KEY", "EMAILABLE_API_KEY", "CAMPAIGNKIT_API_KEY"):
        monkeypatch.delenv(k, raising=False)
    for k in keys:
        monkeypatch.setenv(k, "x")
    return tmp_path / "c.db"


def test_mev_integer_flags(monkeypatch, tmp_path):
    db = setup(monkeypatch, tmp_path)
    monkeypatch.setattr(requests, "get", lambda *a, **k: Resp({"Status": "Valid", "catch_all": 0, "Disposable_Domain": 0}))
    assert ev.verify("a@b.com", db)["verdict"] == ev.SAFE


def test_catch_all_and_invalid(monkeypatch, tmp_path):
    db = setup(monkeypatch, tmp_path)
    monkeypatch.setattr(requests, "get", lambda *a, **k: Resp({"Status": "Valid", "catch_all": 1, "Disposable_Domain": 0}))
    assert ev.verify("a@b.com", db)["verdict"] == ev.CATCH_ALL
    monkeypatch.setattr(requests, "get", lambda *a, **k: Resp({"Status": "Invalid", "catch_all": 0, "Disposable_Domain": "0"}))
    assert ev.verify("c@d.com", db)["verdict"] == ev.INVALID


def test_cache_hit(monkeypatch, tmp_path):
    db = setup(monkeypatch, tmp_path)
    calls = []
    monkeypatch.setattr(requests, "get", lambda *a, **k: calls.append(1) or Resp({"Status": "Valid", "catch_all": 0, "Disposable_Domain": 0}))
    ev.verify("a@b.com", db)
    r = ev.verify("A@b.com", db)
    assert r["cached"] and len(calls) == 1


def test_fallback_to_emailable(monkeypatch, tmp_path):
    db = setup(monkeypatch, tmp_path)

    def get(url, **k):
        if "myemailverifier" in url:
            return Resp({}, 429)
        return Resp({"state": "deliverable", "accept_all": False, "disposable": False})
    monkeypatch.setattr(requests, "get", get)
    r = ev.verify("a@b.com", db)
    assert (r["verdict"], r["provider"]) == (ev.SAFE, "emailable")


def test_fallback_to_campaignkit(monkeypatch, tmp_path):
    db = setup(monkeypatch, tmp_path)
    monkeypatch.setattr(requests, "get", lambda *a, **k: (_ for _ in ()).throw(requests.Timeout()))
    monkeypatch.setattr(requests, "post", lambda *a, **k: Resp({"results": [{"classifier": "valid", "score": 10, "description": []}]}))
    assert ev.verify("a@b.com", db)["provider"] == "campaignkit"


def test_fail_closed_and_not_cached(monkeypatch, tmp_path):
    db = setup(monkeypatch, tmp_path)
    boom = lambda *a, **k: (_ for _ in ()).throw(requests.ConnectionError())  # noqa: E731
    monkeypatch.setattr(requests, "get", boom)
    monkeypatch.setattr(requests, "post", boom)
    assert ev.verify("a@b.com", db)["verdict"] == ev.FAIL_CLOSED
    monkeypatch.setattr(requests, "get", lambda *a, **k: Resp({"Status": "Valid", "catch_all": 0, "Disposable_Domain": 0}))
    assert ev.verify("a@b.com", db)["verdict"] == ev.SAFE
