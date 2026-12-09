"""v5.6 item 13: one [CALL-NOW] per (phone, house) per 6 hours. Dec 8: one text about 2327 Glenside raised five alerts. A later different
text in the window is appended to the same alert (a "Re:" note in its thread, no new push); an identical copy is dropped."""
from __future__ import annotations

import email as _email
from datetime import timedelta

from engine import hot_reply_alerts as hra
from test_national_autopilot import JOY_BOOK, SAT, gv_raw, na  # noqa: F401 - fixtures


def voice(na, text, mid, now, alerts, pushes):
    hdr = _email.message_from_bytes(gv_raw(text, mid))
    return na.process_voice(hdr, text, na.load_state(), JOY_BOOK, now, lambda s, b: alerts.append((s, b)))


def test_five_relays_of_one_text_raise_one_alert(na, monkeypatch):  # noqa: F811
    monkeypatch.setattr(na, "HOT_ALERTS", True)
    pushes = []
    monkeypatch.setattr(na, "push_hot", lambda **kw: pushes.append(kw))
    monkeypatch.setattr(na, "notify_desktop", lambda *a: None)
    alerts = []
    for i in range(5):
        voice(na, "Call me about the house, seller is ready", f"<g{i}@x>", SAT + timedelta(minutes=i), alerts, pushes)
    call_now = [s for s, _ in alerts if "[CALL-NOW]" in s]
    assert len(call_now) == 1 and not call_now[0].startswith("Re:")
    assert len(pushes) == 1


def test_a_new_text_in_the_window_appends_and_a_later_one_alerts_again(na, monkeypatch):  # noqa: F811
    monkeypatch.setattr(na, "HOT_ALERTS", True)
    pushes = []
    monkeypatch.setattr(na, "push_hot", lambda **kw: pushes.append(kw))
    monkeypatch.setattr(na, "notify_desktop", lambda *a: None)
    alerts = []
    voice(na, "Call me about the house", "<a1@x>", SAT, alerts, pushes)
    voice(na, "Also the seller can do 95k", "<a2@x>", SAT + timedelta(hours=2), alerts, pushes)
    subjects = [s for s, _ in alerts]
    assert subjects[0].startswith("[CALL-NOW]") and subjects[1] == "Re: " + subjects[0]
    assert "95k" in alerts[1][1] and len(pushes) == 1
    voice(na, "Any update? Call me", "<a3@x>", SAT + timedelta(hours=7), alerts, pushes)
    assert alerts[-1][0].startswith("[CALL-NOW]") and len(pushes) == 2


def test_gate_keys_on_phone_and_house():
    store = {}
    first = hra.call_now_gate(store, phone="(614) 555-0142", house="2327 Glenside Ave", text="hi", subject="s", now=SAT)
    assert first[0] == "new"
    assert hra.call_now_gate(store, phone="6145550142", house="2327 Glenside Ave", text="hi", subject="s", now=SAT)[0] == "duplicate"
    assert hra.call_now_gate(store, phone="6145550142", house="9 Other St", text="hi", subject="s", now=SAT)[0] == "new"
    assert hra.call_now_gate(store, phone="6145550199", house="2327 Glenside Ave", text="hi", subject="s", now=SAT)[0] == "new"
    assert hra.call_now_gate(store, phone="6145550142", house="2327 Glenside Ave", text="hi", subject="s", now=SAT + timedelta(hours=6, minutes=1))[0] == "new"
