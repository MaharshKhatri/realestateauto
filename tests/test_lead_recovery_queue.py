"""End-to-end tests for the durable lead recovery queue (v8.3.8)."""
from __future__ import annotations

import json
import threading
from datetime import UTC, datetime, timedelta

from engine import lead_recovery_queue as lrq


NOW = datetime(2026, 12, 22, 19, 0, tzinfo=UTC)


def test_full_synthetic_lifecycle_from_acquisition_to_eligibility(tmp_path):
    qpath = tmp_path / "lead_recovery_queue.json"
    cand = {"street": "101 Oak Street", "city": "Detroit", "state": "MI", "zip": "48238", "price": 75000}

    # 1. Enqueue with duplicate spelling -> deduplicated to one canonical key.
    r1 = lrq.enqueue(cand, "needs_comps", detail="no sold comps", now=NOW, path=qpath)
    r2 = lrq.enqueue({**cand, "street": "101 Oak St."}, "needs_comps", detail="seen again", now=NOW, path=qpath)
    assert r1["action"] == "enqueued" and r2["action"] == "updated"
    assert r1["key"] == r2["key"] == "MI|48238|101 oak st"
    assert lrq.metrics(NOW, path=qpath)["parked"] == 1

    # 2. Progress through every stage as missing evidence arrives.
    state = {"comps": False, "details": False, "contact": False, "provider_up": False, "uw": False, "buyer_ok": False}

    def processor(entry):
        if not state["comps"]:
            return {"outcome": "missing_comps"}
        if not state["provider_up"]:
            return {"outcome": "source_failure", "provider": "firecrawl"}
        if not state["details"]:
            return {"outcome": "partial_enrichment", "candidate_patch": {"beds": 3, "sqft": 1200}}
        if not state["contact"]:
            return {"outcome": "missing_contact"}
        if not state["uw"]:
            return {"outcome": "awaiting_underwriting", "candidate_patch": {"arv": 145000}}
        if not state["buyer_ok"]:
            return {"outcome": "awaiting_buyer_match", "candidate_patch": {"agent_email": "agent@example.invalid"}}
        return {"outcome": "eligible", "detail": "ready_for_queue"}

    # Missing comps initially -> backs off 15 minutes
    d0 = lrq.drain(NOW, processor=processor, path=qpath)
    assert d0["reparked"] == 1
    assert lrq.metrics(NOW, path=qpath)["due_now"] == 0

    # Comps arrive -> wake bypasses backoff immediately!
    state["comps"] = True
    d1 = lrq.drain(NOW + timedelta(minutes=1), processor=processor, available_comp_zips=["48238"], path=qpath)
    assert d1["processed"] == 1 and d1["transitions"][0]["to"] == "source_failure"

    # Provider recovers -> progresses through remaining stages
    state["provider_up"] = True
    d2 = lrq.drain(NOW + timedelta(minutes=2), processor=processor, recovered_providers=["firecrawl"], path=qpath)
    assert d2["transitions"][0]["to"] == "partial_enrichment"

    state["details"] = True
    d3 = lrq.drain(NOW + timedelta(minutes=3), processor=processor, path=qpath)
    assert d3["transitions"][0]["to"] == "missing_contact"

    state["contact"] = True
    d4 = lrq.drain(NOW + timedelta(minutes=4), processor=processor, path=qpath)
    assert d4["transitions"][0]["to"] == "awaiting_underwriting"

    state["uw"] = True
    d5 = lrq.drain(NOW + timedelta(minutes=5), processor=processor, path=qpath)
    assert d5["transitions"][0]["to"] == "awaiting_buyer_match"

    state["buyer_ok"] = True
    d6 = lrq.drain(NOW + timedelta(minutes=6), processor=processor, path=qpath)
    assert d6["eligible"] == 1

    m = lrq.metrics(NOW + timedelta(minutes=6), path=qpath)
    assert m["eligible"] == 1 and m["parked"] == 0
    saved = json.loads(qpath.read_text(encoding="utf-8"))["items"][r1["key"]]
    assert saved["candidate"]["arv"] == 145000
    assert saved["candidate"]["agent_email"] == "agent@example.invalid"

    # Once eligible, a later recoverable enqueue must NOT regress it.
    r3 = lrq.enqueue(cand, "missing_comps", now=NOW + timedelta(minutes=10), path=qpath)
    assert r3["action"] == "kept_eligible"


def test_bounded_retries_and_permanent_rejections_and_alerts(tmp_path):
    qpath = tmp_path / "lead_recovery_queue.json"
    c1 = {"street": "202 Elm Ave", "state": "OH", "zip": "43207"}
    c2 = {"street": "303 Pine Rd", "state": "OH", "zip": "43207"}
    c3 = {"street": "404 Maple St", "state": "OH", "zip": "43207"}

    lrq.enqueue(c1, "awaiting_buyer_match", now=NOW, path=qpath)  # max_attempts=3
    lrq.enqueue(c2, "blocked", detail="STOP", now=NOW, path=qpath)
    lrq.enqueue(c3, "retail", detail="turnkey", now=NOW, path=qpath)

    # Permanent rejections are never resurrected by a recoverable signal.
    assert lrq.enqueue(c2, "missing_comps", now=NOW, path=qpath)["action"] == "kept_permanent"
    assert lrq.enqueue(c3, "missing_contact", now=NOW, path=qpath)["action"] == "kept_permanent"

    # Exhaust c1 across 3 retries advancing past backoff.
    t = NOW
    for i in range(3):
        rep = lrq.drain(t, processor=lambda _e: "awaiting_buyer_match", path=qpath)
        assert rep["processed"] == 1
        t = t + timedelta(days=2)

    m = lrq.metrics(t, path=qpath)
    assert m["permanent"] == 3 and m["parked"] == 0
    assert m["permanent_by_reason"] == {
        "permanent_max_retries": 1,
        "permanent_not_viable": 1,
        "permanent_suppressed": 1,
    }
    assert any(a["key"] == "recovery_exhausted" for a in m["alerts"])


def test_corrupt_queue_recovery_and_concurrent_enqueues(tmp_path):
    qpath = tmp_path / "lead_recovery_queue.json"
    qpath.write_text("{corrupt", encoding="utf-8")
    m = lrq.metrics(NOW, path=qpath)
    assert any(a["key"] == "recovery_corrupt" for a in m["alerts"])

    # 12 concurrent enqueues must all survive without lost updates.
    def add_one(i):
        lrq.enqueue({"street": f"{100 + i} Main St", "state": "OH", "zip": "43204"}, "missing_comps", now=NOW, path=qpath)

    threads = [threading.Thread(target=add_one, args=(i,)) for i in range(12)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    m2 = lrq.metrics(NOW, path=qpath)
    assert m2["total"] == 12 and m2["parked"] == 12


def test_stalled_comps_alert_fires_after_threshold(tmp_path):
    qpath = tmp_path / "lead_recovery_queue.json"
    lrq.enqueue({"street": "505 Birch St", "state": "MI", "zip": "48238"}, "missing_comps", now=NOW - timedelta(hours=15), path=qpath)
    m = lrq.metrics(NOW, path=qpath)
    assert any(a["key"] == "recovery_stalled_comps" for a in m["alerts"])
