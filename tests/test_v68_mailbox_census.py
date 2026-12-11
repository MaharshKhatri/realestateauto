"""2026-12-10 mailbox audit: the digest's per-mailbox numbers say what the sender really counts, self-mail never fills a mailbox,
and a read-only Gmail Sent census counts what every mailbox sent today.

The operator believed the ten pool mailboxes sent nothing on Dec 10 (he reads only the primary Gmail). The 22:00Z digest showed
223/258 in 24 h with nine pool mailboxes at 21-28 of their caps, but "primary 12/28 <- under 50%": the primary was in fact full,
because ~23 notes typed in its Gmail (and its replies) share the same 24-hour budget and the digest printed the desk ledger only."""
from __future__ import annotations

import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from test_national_autopilot import SAT, make_pool, na  # noqa: F401 - fixtures

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

WEEKDAY = SAT - timedelta(days=5)                  # Monday 2026-11-16 09:00 ET


def _cache(na, account_id, now, messages):  # noqa: F811
    path = na._sent_disk_cache_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    doc = na.read_json(path, {}) or {}
    doc[account_id] = {"saved_at": na.utc_iso(now), "to": [], "subjects": [], "subject_mids": [], "ids": [], "latest": None,
                       "external_24h": [], "messages": messages}
    na.atomic_write_json(path, doc)


def test_the_sent_cache_never_counts_notes_to_ourselves_as_external_sends(na, monkeypatch):  # noqa: F811
    make_pool(na, monkeypatch, 1)
    now = WEEKDAY.replace(hour=14).astimezone(timezone.utc)
    t = (now - timedelta(hours=1)).isoformat()
    msgs = [[t, ["operator@example.com"], "[DESK-DIGEST]", f"<d{i}@x>"] for i in range(40)]      # digests and alerts to itself
    msgs += [[t, ["agent@brokerage.example.com"], "14 Example Ave", "<a1@x>"], [t, ["buyer@example.org"], "Re: deal", "<a2@x>"]]
    _cache(na, "primary", now, msgs)
    idx = na._load_sent_cache("primary", now)
    assert idx is not None and idx.count_24h_external == 2          # was 42: 40 self-mails made the primary look full


def test_the_capacity_line_shows_the_number_the_sender_compares_with_the_cap(na, monkeypatch):  # noqa: F811
    make_pool(na, monkeypatch, 1)
    now = WEEKDAY.replace(hour=14)
    t = (now.astimezone(timezone.utc) - timedelta(hours=2)).isoformat()
    _cache(na, "primary", now, [[t, [f"person{i}@example.org"], f"note {i}", f"<p{i}@x>"] for i in range(28)])   # typed in Gmail
    st = na.load_state()
    rows = {r["id"]: r for r in na.mailbox_capacity(st, now)}
    assert rows["primary"]["used"] == 28 and rows["primary"]["desk"] == 0 and rows["primary"]["other"] == 28
    lines = na.capacity_lines(st, now)
    prim = next(ln for ln in lines if "operator@example.com" in ln)
    assert " 28/" in prim and "typed in Gmail" in prim and "under 50%" not in prim
    assert "since midnight ET" in lines[0]


def test_the_status_snapshot_counts_gmail_sent_so_the_2pm_alarm_never_fires_on_a_full_mailbox(na, monkeypatch):  # noqa: F811
    make_pool(na, monkeypatch, 1)
    now = WEEKDAY.replace(hour=14)
    t = (now.astimezone(timezone.utc) - timedelta(hours=2)).isoformat()
    _cache(na, "primary", now, [[t, [f"person{i}@example.org"], f"note {i}", f"<p{i}@x>"] for i in range(20)])
    rows = {r["id"]: r for r in na.status_rows(na.load_state(), now, queue=[], partner_queue=[])}
    assert rows["primary"]["sent_cap"].startswith("20/")
    assert rows["pool1"]["sent_cap"].startswith("0/")


def test_census_classifies_new_replies_and_self_inside_the_eastern_day():
    import sent_census as sc
    day = date(2026, 12, 10)
    hs = [
        {"to": "agent@brokerage.example.com", "subject": "14 Example Ave", "date": "Thu, 10 Dec 2026 14:00:00 +0000"},
        {"to": "buyer@example.org", "subject": "Re: 14 Example Ave", "date": "Thu, 10 Dec 2026 20:00:00 +0000"},
        {"to": "me@example.com", "subject": "[DESK-DIGEST]", "date": "Thu, 10 Dec 2026 21:00:00 +0000"},
        {"to": "late@example.org", "subject": "x", "date": "Fri, 11 Dec 2026 04:30:00 +0000"},    # 11:30 PM ET Dec 10: counts
        {"to": "early@example.org", "subject": "x", "date": "Thu, 10 Dec 2026 04:30:00 +0000"},   # 11:30 PM ET Dec 9: does not
        {"to": "bad", "subject": "x", "date": "not a date"},
    ]
    assert sc.classify(hs, "me@example.com", day) == {"new": 2, "replies": 1, "self": 1}


def test_census_reports_every_mailbox_and_an_unreadable_one_by_exception_name_only(na, monkeypatch):  # noqa: F811
    import sent_census as sc
    accts = make_pool(na, monkeypatch, 2)
    day = date(2026, 12, 10)

    def reader(a, d):
        if a.id == "pool2":
            raise TimeoutError("secret detail")
        return [{"to": "x@example.org", "subject": "hi", "date": "Thu, 10 Dec 2026 15:00:00 +0000"}] * (3 if a.primary else 5)
    rows = {r["id"]: r for r in sc.census(day, reader=reader, accounts=accts, st={})}
    assert rows["primary"]["outreach"] == 3 and rows["pool1"]["outreach"] == 5
    assert rows["pool2"]["error"] == "TimeoutError"
    text = "\n".join(sc.render(list(rows.values()), day))
    assert "TOTAL to other people: 8" in text and "secret detail" not in text and "x@example.org" not in text


def test_census_never_writes_or_sends():
    src = (Path(__file__).resolve().parent.parent / "scripts" / "sent_census.py").read_text()
    assert "readonly=True" in src
    for banned in ("send_smtp", "sendmail", "atomic_write", "save_state"):
        assert banned not in src
    assert "conn.append" not in src and "conn.store" not in src and "expunge" not in src
