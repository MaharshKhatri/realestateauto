"""Regression tests for v8.3.6 outcome watchdogs, draft accuracy, inbound pool sizing, buy-box sync, and buyer matcher."""
from __future__ import annotations

import json
import threading
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from engine import (
    anthropic_dispo_brain as brain,
    auto_negotiator as an,
    business_watchdogs as bw,
    buy_box,
    property_buyer_matcher as pbm,
    routine_replies as rr,
    watchdog_invariants,
)
from scripts import release_health as rh


NOW = datetime(2026, 12, 22, 17, 30, tzinfo=UTC)


def test_email_watchdog_counts_only_accepted_recent_sends(tmp_path, monkeypatch):
    send_state = tmp_path / "national_send_state.json"
    send_state.write_text(json.dumps({
        "sends": [
            {"message_id": "<old@x>", "status": "sent", "timestamp": (NOW - timedelta(hours=30)).isoformat()},
            {"message_id": "<draft@x>", "status": "draft", "timestamp": (NOW - timedelta(hours=1)).isoformat()},
            {"message_id": "<queued@x>", "status": "queued", "timestamp": (NOW - timedelta(hours=1)).isoformat()},
            {"message_id": "<failed@x>", "status": "failed", "timestamp": (NOW - timedelta(hours=1)).isoformat()},
        ]
    }), encoding="utf-8")
    monkeypatch.setenv("NATIONAL_SEND_STATE", str(send_state))
    assert bw._email_provider_sends(NOW) == 0

    findings = bw.evaluate({"provider_sends_24h": 2, "email_sends_24h": 0, "fresh_leads": 10,
                            "unanswered": 0, "pending_approvals": 0, "digest_age_min": 5}, NOW)
    assert any(f["key"] == "provider_email_sends" and f["severity"] == "critical" for f in findings)

    # Add two rows sharing the same message_id (deduped) + one accepted.
    send_state.write_text(json.dumps({
        "sends": [
            {"message_id": "<m1@x>", "status": "sent", "timestamp": (NOW - timedelta(hours=2)).isoformat()},
            {"message_id": "<m1@x>", "status": "delivered", "timestamp": (NOW - timedelta(hours=1)).isoformat()},
            {"message_id": "<m2@x>", "status": "accepted", "timestamp": (NOW - timedelta(minutes=30)).isoformat()},
        ]
    }), encoding="utf-8")
    assert bw._email_provider_sends(NOW) == 2

    # Missing file reports None (unknown), never zero.
    send_state.unlink()
    monkeypatch.setenv("NATIONAL_SEND_STATE", str(tmp_path / "missing_send_state.json"))
    assert bw._email_provider_sends(NOW) is None
    findings_unk = bw.evaluate({"provider_sends_24h": 2, "email_sends_24h": None, "fresh_leads": 10,
                                "unanswered": 0, "pending_approvals": 0, "digest_age_min": 5}, NOW)
    assert any(f["key"] == "provider_email_sends" and f["severity"] == "unknown" for f in findings_unk)


def test_missing_corrupt_stale_business_watchdogs_raise_alarms(tmp_path, monkeypatch):
    # 1. Missing business_watchdogs.json
    probs_missing = dict(watchdog_invariants.evaluate_hourly_invariants(NOW, root=tmp_path, spend_summary={}))
    assert "watchdog-missing" in probs_missing

    monkeypatch.setenv("DESK_STATE_DIR", str(tmp_path))
    (tmp_path / "deals_ledger.json").write_text(json.dumps({"deals": {}}), encoding="utf-8")
    monkeypatch.setattr(bw, "collect", lambda _now: {
        "provider_sends_24h": 1, "email_sends_24h": 1, "fresh_leads": 10,
        "unanswered": 0, "pending_approvals": 0, "digest_age_min": 5.0,
    })
    snap_missing = rh.snapshot(now=NOW, services=(), timers=(), include_outcomes=True)
    hb_missing = next(c for c in snap_missing["checks"] if c["name"] == "watchdog_heartbeat")
    assert hb_missing["status"] == "unknown" and "missing" in hb_missing["detail"]
    assert snap_missing["status"] != "ok"

    # 2. Corrupt business_watchdogs.json
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    (state_dir / "business_watchdogs.json").write_text("{corrupt json", encoding="utf-8")
    probs_corrupt = dict(watchdog_invariants.evaluate_hourly_invariants(NOW, root=tmp_path, spend_summary={}))
    assert "watchdog-unreadable" in probs_corrupt

    (tmp_path / "business_watchdogs.json").write_text("{corrupt json", encoding="utf-8")
    snap_corrupt = rh.snapshot(now=NOW, services=(), timers=(), include_outcomes=True)
    hb_corrupt = next(c for c in snap_corrupt["checks"] if c["name"] == "watchdog_heartbeat")
    assert hb_corrupt["status"] == "unknown" and "unreadable" in hb_corrupt["detail"]

    # 3. Stale business_watchdogs.json + active provider_email_sends alarm
    stale_doc = json.dumps({
        "checked_at": (NOW - timedelta(minutes=60)).isoformat(),
        "active": {"provider_email_sends": "critical"},
        "findings": [{"key": "provider_email_sends", "evidence": "no SMTP-accepted outbound email in 24 hours"}],
    })
    (state_dir / "business_watchdogs.json").write_text(stale_doc, encoding="utf-8")
    probs_stale = dict(watchdog_invariants.evaluate_hourly_invariants(NOW, root=tmp_path, spend_summary={}))
    assert "watchdog-stale" in probs_stale
    assert "outcome-provider_email_sends" in probs_stale

    (tmp_path / "business_watchdogs.json").write_text(stale_doc, encoding="utf-8")
    snap_stale = rh.snapshot(now=NOW, services=(), timers=(), include_outcomes=True)
    hb_stale = next(c for c in snap_stale["checks"] if c["name"] == "watchdog_heartbeat")
    assert hb_stale["status"] == "attention" and "stale" in hb_stale["detail"]


def test_first_look_does_not_reask_phone_for_known_buyer(tmp_path, monkeypatch):
    monkeypatch.setenv("CEO_STATE_DIR", str(tmp_path))
    (tmp_path / "verified_buyers.json").write_text(json.dumps({
        "buyers": [{"email": "beverson@swisspmg.com", "name": "BJ Everson", "phone": "+16148324707"}]
    }), encoding="utf-8")
    reply = brain.first_look(
        "My client is looking for a Columbus duplex under $300k all in with 1.20 DSCR post-refi.",
        {},
        channel="email",
        email="beverson@swisspmg.com",
    )
    assert "What cell should I use" not in reply
    assert "preferred channel" in reply
    assert rr._first_look_only(f"Hi BJ,\n\n{reply}")


def test_buyer_reply_draft_never_repeats_chanceller_answers():
    draft = an.buyer_reply_draft(
        "Chanceller",
        "No set price range, it depends on the house. I usually close in 2-4 weeks, with cash.",
        subject="Re: Your buy box in Detroit",
        profile={"market": "Detroit, MI", "phone": "586-381-2440"},
    )
    low = draft.lower()
    assert "detroit" in low
    assert "cash" in low
    assert "2-4 weeks" in low
    assert "price range" not in low
    assert "how quickly can you close" not in low
    assert "rehab level" in low


def test_auto_negotiator_threadpool_does_not_deadlock_on_11_mailboxes(monkeypatch):
    """With 11 accounts (11 sent_messages + 22 fetch_page = 33 tasks), fetch_page waiting on sent_pages must finish fast."""
    accounts = [f"acct{i}" for i in range(11)]
    sent_started = threading.Event()
    sent_count = 0
    lock = threading.Lock()

    class DeadlockProbeIO:
        def __init__(self):
            self.pending_cursors = {}
            self.accounts = {a: SimpleNamespace(user=f"{a}@example.invalid", email=f"{a}@example.invalid") for a in accounts}

        def own_addresses(self):
            return {f"{a}@example.invalid" for a in accounts}

        def account(self, mb):
            return self.accounts[mb]

        def sent_messages(self, mb, days=45):
            nonlocal sent_count
            with lock:
                sent_count += 1
                if sent_count >= len(accounts):
                    sent_started.set()
            time.sleep(0.05)
            return []

        def fetch(self, mb, folder, days, relevant=None, **kwargs):
            return []

    monkeypatch.setattr(an, "control", lambda: {"enabled": True, "mode": "shadow_approval", "llm_mode": "shadow"})
    monkeypatch.setattr(an, "load_state", lambda: {"baseline": NOW.isoformat(), "processed": [], "imap_cursors": {}})
    monkeypatch.setattr(an, "save_state", lambda _st: None)
    monkeypatch.setattr(an, "invalidate_stale_drafts", lambda _io, _now: 0)
    monkeypatch.setattr(an, "run_scheduled", lambda *a, **k: None)
    monkeypatch.setattr(an, "FETCH_SECONDS", 5)

    t0 = time.monotonic()
    res = an.run_once(NOW, io=DeadlockProbeIO(), st_main={}, queue=[])
    elapsed = time.monotonic() - t0
    assert res["errors"] == 0
    assert sent_started.is_set()
    assert elapsed < 2.0


def test_buy_box_sync_preserves_bj_requirement_and_drops_zip_as_price_min(tmp_path, monkeypatch):
    monkeypatch.setenv("DESK_STATE_DIR", str(tmp_path))
    monkeypatch.setenv("CEO_STATE_DIR", str(tmp_path))
    (tmp_path / "buy_boxes.json").write_text(json.dumps({
        "boxes": {
            "beverson@swisspmg.com": {
                "metros": ["Columbus, OH"],
                "products": ["multi"],
                "price_max": 300000,
                "condition": ["light", "medium"],
                "sources": {"metros": "buyer", "products": "buyer", "price_max": "buyer", "condition": "buyer"},
                "confirmed_at": NOW.isoformat(),
                "confirmed_by": "buyer",
            },
            "tess@roguebearllc.com": {
                "zips": ["48228"],
                "price_min": 48228,
                "sources": {"zips": "research", "price_min": "research"},
            },
        }
    }), encoding="utf-8")
    (tmp_path / "verified_buyers.json").write_text(json.dumps({
        "buyers": [
            {
                "email": "beverson@swisspmg.com",
                "name": "BJ Everson",
                "active_requirement": True,
                "box_structured": "Columbus, OH | duplex | under $300K all-in | >=1.20 DSCR post-refi",
                "property_type": "duplex",
                "units": 2,
                "all_in": True,
                "min_dscr_post_refi": 1.2,
                "requirements": [{"id": "bj-everson-columbus-duplex-20261222", "property_type": "duplex", "max_all_in_usd": 300000, "min_dscr_post_refi": 1.2}],
            },
            {"email": "tess@roguebearllc.com", "name": "Tess", "zips": ["48228"]},
        ]
    }), encoding="utf-8")

    # Parser itself must never emit a ZIP as price_min.
    parsed = buy_box.parse("Buying from 48228 SFH under $120k")
    assert parsed.get("price_min") != 48228

    buy_box.sync_registry(NOW)
    rows = {r["email"]: r for r in json.loads((tmp_path / "verified_buyers.json").read_text())["buyers"]}
    assert "duplex" in rows["beverson@swisspmg.com"]["box_structured"]
    assert "1.20 DSCR" in rows["beverson@swisspmg.com"]["box_structured"]
    assert rows["beverson@swisspmg.com"]["property_type"] == "duplex"
    assert rows["tess@roguebearllc.com"].get("price_min") is None


def test_property_buyer_matcher_bj_duplex_dscr_and_missing_inputs():
    bj = {
        "email": "beverson@swisspmg.com",
        "name": "BJ Everson",
        "market": "Columbus, OH",
        "active_requirement": True,
        "operator_only": True,
        "requirements": [{
            "id": "bj-everson-columbus-duplex-20261222",
            "status": "active",
            "market": "Columbus, OH",
            "state": "OH",
            "property_type": "duplex",
            "units": 2,
            "all_in": True,
            "max_all_in_usd": 300000,
            "min_dscr_post_refi": 1.20,
        }],
    }
    # 1. Clean pass: purchase $200k + rehab $60k = $260k all-in < $300k; ARV $360k @ 75% LTV = $270k refi >= $260k HML;
    #    rent $2,600 / PITIA (~$1,796 P&I @ 7% 30y + $220 tax + $120 ins = $2,136) = ~1.217 >= 1.20.
    good = pbm.evaluate_match({
        "city": "Columbus", "state": "OH", "zip": "43207", "property_type": "duplex", "units": 2,
        "purchase_price": 200000, "rehab": 60000, "arv": 360000, "monthly_rent": 2600,
        "monthly_taxes": 220, "monthly_insurance": 120, "refi_ltv": 0.75, "refi_rate": 0.07,
    }, bj)
    assert good["status"] == "match"
    assert good["funding_verified"] is False
    assert good["operator_only"] is True
    assert good["dscr_check"]["clears_hml"] is True
    assert good["dscr_check"]["dscr"] >= 1.20

    # 2. DSCR fail
    low_dscr = pbm.evaluate_match({
        "city": "Columbus", "state": "OH", "zip": "43207", "property_type": "duplex", "units": 2,
        "purchase_price": 200000, "rehab": 60000, "arv": 360000, "monthly_rent": 2100,
        "monthly_taxes": 220, "monthly_insurance": 120, "refi_ltv": 0.75, "refi_rate": 0.07,
    }, bj)
    assert low_dscr["status"] == "no_match"
    assert any("dscr_below_min" in d for d in low_dscr["disqualifiers"])

    # 3. All-in > $300k fail
    over_budget = pbm.evaluate_match({
        "city": "Columbus", "state": "OH", "zip": "43207", "property_type": "duplex", "units": 2,
        "purchase_price": 240000, "rehab": 75000, "arv": 430000, "monthly_rent": 3200,
        "monthly_taxes": 250, "monthly_insurance": 120, "refi_ltv": 0.75, "refi_rate": 0.07,
    }, bj)
    assert over_budget["status"] == "no_match"
    assert any("all_in:" in d for d in over_budget["disqualifiers"])

    # 4. Missing inputs -> unknown (never fabricates rent/LTV/rate)
    unk = pbm.evaluate_match({
        "city": "Columbus", "state": "OH", "zip": "43207", "property_type": "duplex", "units": 2,
        "purchase_price": 180000,
    }, bj)
    assert unk["status"] == "unknown"
    assert {"rehab_estimate", "arv", "monthly_rent", "taxes", "insurance", "refi_ltv", "refi_rate"} <= set(unk["missing_inputs"])

    # 5. Excluded ZIP fail (Benjamin Alesi: no 43211, built 1941+)
    alesi = {"email": "alesiben9@gmail.com", "market": "Columbus, OH", "excluded_zips": ["43211"], "min_year_built": 1941}
    ex = pbm.evaluate_match({"city": "Columbus", "state": "OH", "zip": "43211", "year_built": 1960}, alesi)
    assert ex["status"] == "no_match"
    assert "excluded_zip:43211" in ex["disqualifiers"]
    old_yr = pbm.evaluate_match({"city": "Columbus", "state": "OH", "zip": "43204", "year_built": 1925}, alesi)
    assert old_yr["status"] == "no_match"
    assert "year_built:1925<1941" in old_yr["disqualifiers"]


def test_listing_waterfall_sold_parser_and_geocode_address_key(monkeypatch):
    from engine import listing_waterfall as lw, public_data_enricher as pde

    md = (
        "SOLD NOV 18, 2026\n$200,000Last sold price\n4 beds2.5 baths2,810sq ft\n"
        "[4031 Pasadena St, Detroit, MI 48238](https://www.redfin.com/MI/Detroit/4031-Pasadena-St-48238/home/59336289)\n"
        "SOLD OCT 30, 2026\n$170,000Last sold price\n3 beds2 baths1,862sq ft\n"
        "[3210 Glendale St, Detroit, MI 48238](https://www.redfin.com/MI/Detroit/3210-Glendale-St-48238/home/59849515)\n"
    )
    rows = lw._parse_redfin_sold_markdown(md, "48238")
    assert len(rows) == 2
    assert rows[0]["sqft"] == 2810.0 and rows[0]["sold_price"] == 200000.0
    assert rows[1]["sqft"] == 1862.0 and rows[1]["sold_price"] == 170000.0

    seen = []

    def fake_geocode_batch(batch):
        seen.extend(batch)
        return {str(i): {"lat": 42.39, "lon": -83.13} for i, *_ in batch}

    monkeypatch.setattr(pde, "geocode_batch", fake_geocode_batch)
    out = lw._attach_geocode(rows)
    assert seen[0][1] == "4031 Pasadena St"
    assert seen[1][1] == "3210 Glendale St"
    assert all(r["lat"] == 42.39 and r["lon"] == -83.13 for r in out)

