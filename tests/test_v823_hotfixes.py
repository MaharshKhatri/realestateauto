"""v8.2.3 hot-fixes (Dec 17):
1. 1:31 PM: the sender's first tick after the restart died with NameError 'brand_name' in human_copy.apply_mailbox_signature (any e-mail whose
   sign-off is followed by a line the signature cleaner doesn't know, e.g. the Hamilton "Disclosure: ..." lines), so no pool e-mail went out.
2. 1:29 PM: offer_letter.send_pending retried every row whose status was not "sent" / "duplicate", so a letter ops parked as "held_ops" went out
   at the restart. Only the statuses the module itself writes for an unfinished letter are retried; anything else is held."""
from __future__ import annotations

import pathlib

import pytest

from engine import deal_ledger, desk_state, human_copy, offer_letter
from test_v52_autonomous_sms import NOW, live  # noqa: F401 - fixture

ROOT = pathlib.Path(__file__).resolve().parents[1]


def test_signature_cleaner_survives_an_unknown_line_after_the_signoff():
    op = {"name": "Maharsh Khatri", "company": "Khatri Acquisitions", "postal": "25 Example Rd, Iselin, NJ 08830", "phone": "6145550100"}
    body = ("Hi Pat,\n\nThe numbers are below.\n\nThanks,\nMaharsh\nKhatri Acquisitions\n"
            "Disclosure: the buyer-agent fee is paid on top of the price.\n")
    out = human_copy.apply_mailbox_signature(body, "pool1@example.com", op)      # NameError on v8.2.2
    assert "Disclosure: the buyer-agent fee is paid on top of the price." in out


def test_no_undefined_names_in_runtime_code():
    """A NameError only shows when the line runs (brand_name on Dec 17, DESK_PITCH_KINDS on Dec 15). pyflakes finds them before deploy.
    Annotation-only names (`Any` under `from __future__ import annotations`) never run, and pyflakes misreads a closure over an
    except-clause name; both are ignored."""
    pyflakes = pytest.importorskip("pyflakes.api")
    from pyflakes import messages
    from pyflakes.reporter import Reporter
    import io

    found = []

    class R(Reporter):
        def flake(self, msg):                                         # noqa: D401
            if isinstance(msg, messages.UndefinedName) and msg.message_args[0] not in {"Any", "exc"}:
                found.append(f"{msg.filename}:{msg.lineno} {msg.message_args[0]}")

    rep = R(io.StringIO(), io.StringIO())
    for folder in ("engine", "scripts", "core", "db", "swarm", "web"):
        for p in sorted((ROOT / folder).rglob("*.py")):
            pyflakes.check(p.read_text(encoding="utf-8", errors="ignore"), str(p.relative_to(ROOT)), rep)
    assert found == []


def _seed(statuses):
    key = deal_ledger.upsert("14 Example Ave", "OH", NOW, city="Columbus", zip="43211", ask=125000, agent_email="agent@example.test",
                             stage="FLOOR_CONFIRMED")
    with desk_state.edit(deal_ledger.path(), {"deals": {}}) as doc:
        rows = doc["deals"][key].setdefault("offer_letters", {})
        for i, status in enumerate(statuses):
            rows[f"loi{i}"] = {"status": status, "created_at": "2026-12-01T12:00:00+00:00", "recipient": "agent@example.test",
                               "price": 68000, "thread": {}}
    return key


def test_send_pending_retries_only_unfinished_letters(live, monkeypatch):  # noqa: F811
    monkeypatch.setenv("AUTO_LOI_ENABLED", "1")
    key = _seed(["pending", "held_ops", "sent", "duplicate", "unknown", "reserved", "cancelled", "on_hold", "", "reply_queued"])
    called = []
    monkeypatch.setattr(offer_letter, "dispatch", lambda k, ident, now: called.append(ident) or "pending")
    offer_letter.send_pending(NOW)
    rows = deal_ledger.doc()["deals"][key]["offer_letters"]
    assert sorted(called) == sorted(i for i, r in rows.items() if r["status"] in ("pending", "unknown", "reserved", "reply_queued"))
    assert "loi1" not in called and "loi6" not in called and "loi7" not in called and "loi8" not in called


def test_dispatch_never_sends_an_operator_hold(live, monkeypatch):  # noqa: F811
    monkeypatch.setenv("AUTO_LOI_ENABLED", "1")
    key = _seed(["held_ops"])
    assert offer_letter.dispatch(key, "loi0", NOW) == "held"
    assert deal_ledger.doc()["deals"][key]["offer_letters"]["loi0"]["status"] == "held_ops"


def test_old_behaviour_retried_a_hold(live, monkeypatch):  # noqa: F811
    monkeypatch.setenv("AUTO_LOI_ENABLED", "1")
    monkeypatch.setattr(offer_letter, "STRICT_STATUS", False)
    _seed(["held_ops"])
    called = []
    monkeypatch.setattr(offer_letter, "dispatch", lambda k, ident, now: called.append(ident) or "pending")
    offer_letter.send_pending(NOW)
    assert called == ["loi0"]
