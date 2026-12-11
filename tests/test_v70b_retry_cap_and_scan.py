"""v7.0b: a scheduled draft that keeps failing its send-time checks is parked after 3 tries (10 / 30 minute backoff, one alert, no model
call again), and the unanswered scan reads the mailboxes in parallel under one deadline."""
from __future__ import annotations

import time
from datetime import timedelta, timezone

from test_ai_negotiator import ai, pending, run, setup                    # noqa: F401  (fixture re-exported)
from test_auto_negotiator import MON_10, hub                              # noqa: F401

UTC = timezone.utc


def _due_now(ai_, when):
    st = ai_.hub.an.load_state()
    for p in st["ai_pending"].values():
        p["send_after"] = when.astimezone(UTC).isoformat().replace("+00:00", "Z")
    ai_.hub.an.save_state(st)


def _send_due(ai_, io, now):
    out: dict = {}
    st = ai_.hub.an.load_state()
    idx = ai_.hub.an.build_index(ai_.hub.na.load_state(), [], [])
    ai_.mod.send_due(now, io=io, st=st, st_main=ai_.hub.na.load_state(), idx=idx, out=out)
    ai_.hub.an.save_state(st)
    return out, st


def test_the_old_safe_note_had_no_next_step_and_the_new_one_does(ai):
    old = "Hi Pat,\n\nThanks for the update. I'll follow up here if I have something useful to add."
    assert not ai.mod.closer_step(old)                                # the night-long loop: the fallback failed its own check
    assert ai.mod.closer_step("Hi Pat,\n\n" + ai.mod.SAFE_NEXT_STEP)


def test_a_draft_that_keeps_failing_is_parked_after_three_tries_with_one_alert(ai, monkeypatch):
    alerts = []
    monkeypatch.setattr(ai.mod, "PARK_ALERT", lambda kind, entity, body: alerts.append((kind, entity, body)))
    monkeypatch.setattr(ai.mod, "closer_step", lambda body: False)    # every draft, the safe note too, fails the check
    api, io = setup(ai)
    run(ai, io)
    assert pending(ai)
    t = MON_10 + timedelta(minutes=30)
    _due_now(ai, t)
    out, st = _send_due(ai, io, t)
    (p,) = st["ai_pending"].values()
    assert p["check_failures"] == 1 and io.sent == []
    assert ai.hub.na.parse_iso(p["send_after"]) - t >= timedelta(minutes=10)          # backoff, not 2 minutes
    out, st = _send_due(ai, io, t + timedelta(minutes=5))
    assert st["ai_pending"] and next(iter(st["ai_pending"].values()))["check_failures"] == 1   # not re-checked before the backoff
    out, st = _send_due(ai, io, t + timedelta(minutes=11))
    (p,) = st["ai_pending"].values()
    assert p["check_failures"] == 2 and ai.hub.na.parse_iso(p["send_after"]) - (t + timedelta(minutes=11)) >= timedelta(minutes=30)
    out, st = _send_due(ai, io, t + timedelta(minutes=45))
    assert out.get("parked") == 1 and st["ai_pending"] == {} and io.sent == []
    assert len(alerts) == 1 and alerts[0][0] == "DRAFT-PARKED"
    mid = next(iter(st["parked_drafts"]))
    assert st["decisions"][mid]["what"] == "ai_parked"
    assert any(a.get("message_id") == mid for a in ai.hub.an.load_approvals()["items"])  # the operator still has the draft
    for later in (60, 120, 600):                                      # nothing re-checks, re-alerts or calls the model again
        out, st = _send_due(ai, io, t + timedelta(minutes=later))
    assert len(alerts) == 1 and io.sent == []
    calls = len(api.calls)
    st = ai.hub.an.load_state()
    st["processed"] = []
    ai.hub.an.save_state(st)
    run(ai, io, now=t + timedelta(minutes=700))                        # a re-read of the same message: parked = no model call
    assert len(api.calls) == calls and len(alerts) == 1


def test_a_failed_check_with_a_passing_safe_note_sends_it_after_the_backoff(ai, monkeypatch):
    monkeypatch.setattr(ai.mod, "PARK_ALERT", lambda *a: None)
    real = ai.mod.closer_step
    monkeypatch.setattr(ai.mod, "closer_step", lambda body: ai.mod.SAFE_NEXT_STEP[:20] in body and real(body))
    api, io = setup(ai)
    run(ai, io)
    t = MON_10 + timedelta(minutes=30)
    _due_now(ai, t)
    _send_due(ai, io, t)
    assert io.sent == []
    _send_due(ai, io, t + timedelta(minutes=11))
    assert len(io.sent) == 1 and pending(ai) == {}


class _Acct:
    def __init__(self, primary=False):
        self.primary = primary


class _SlowIO:
    """Each mailbox read takes `delay` seconds; `hang` mailboxes never answer."""

    def __init__(self, n, delay=0.3, hang=()):
        self.accounts = {f"mb{i}": _Acct(i == 0) for i in range(n)}
        self.delay, self.hang = delay, set(hang)

    def own_addresses(self):
        return []

    def _wait(self, mb):
        time.sleep(3600 if mb in self.hang else self.delay)

    def sent_messages(self, mb, days=3):
        self._wait(mb)
        return []

    def fetch(self, mb, folder, days, relevant=None, **_k):
        self._wait(mb)
        return []


def test_mailboxes_are_read_in_parallel_under_one_deadline(monkeypatch):
    from engine import unanswered
    monkeypatch.setattr(unanswered, "WORKERS", 11)
    io = _SlowIO(11, delay=0.3)
    start = time.monotonic()
    sent, inbound, errors = unanswered.read_mailboxes(io, 3, object(), deadline=30)
    took = time.monotonic() - start
    assert len(sent) == 11 and len(inbound) == 22 and errors == []
    assert took < 11 * 3 * 0.3 * 0.5                                  # serial would take ~9.9 s


def test_a_hung_mailbox_stops_at_the_deadline_and_the_rest_still_count(monkeypatch):
    from engine import unanswered
    monkeypatch.setattr(unanswered, "WORKERS", 4)
    monkeypatch.setattr(unanswered, "FETCH_SECONDS", 60.0)
    io = _SlowIO(5, delay=0.05, hang={"mb0"})
    start = time.monotonic()
    sent, inbound, errors = unanswered.read_mailboxes(io, 3, object(), deadline=2)
    assert time.monotonic() - start < 4
    assert set(sent) == {"mb1", "mb2", "mb3", "mb4"} and "mb0: deadline" in errors


def _queue_file(tmp_path, ages_h):
    import json
    from datetime import datetime
    now = datetime.now(UTC)
    items = [{"id": f"F{i}", "to": f"agent{i}@brokerage.example.com", "street": f"{i + 10} Example St", "state": "OH",
              "freshness_checked": (now - timedelta(hours=h)).isoformat()} if h is not None else
             {"id": f"F{i}", "to": f"agent{i}@brokerage.example.com", "street": f"{i + 10} Example St", "state": "OH"}
             for i, h in enumerate(ages_h)]
    path = tmp_path / "queue.json"
    path.write_text(json.dumps({"items": items, "freshness_required_on": now.date().isoformat()}))
    return path


def test_a_listing_checked_inside_the_freshness_window_is_not_held(tmp_path, monkeypatch):
    import national_autopilot as na
    monkeypatch.setattr(na, "FRESHNESS_MAX_AGE_HOURS", 72.0)
    got = {i["id"]: bool(i.get("freshness_hold")) for i in na.load_queue(_queue_file(tmp_path, [30, 71, 80, None]), tmp_path / "none.md")}
    assert got == {"F0": False, "F1": False, "F2": True, "F3": True}
    monkeypatch.setattr(na, "FRESHNESS_MAX_AGE_HOURS", 0.0)            # the old rule: anything not re-checked today is held
    got = {i["id"]: bool(i.get("freshness_hold")) for i in na.load_queue(_queue_file(tmp_path, [30]), tmp_path / "none.md")}
    assert got == {"F0": True}


def test_the_freshness_recheck_leaves_the_providers_last_calls_to_the_refill(tmp_path, monkeypatch):
    import json
    from contextlib import nullcontext
    from datetime import datetime
    from types import SimpleNamespace
    from zoneinfo import ZoneInfo
    from engine import anthropic_dispo_brain as brain, desk_state, free_lead_sourcing as fls
    now = datetime(2026, 12, 11, 15, 0, tzinfo=UTC)
    path = tmp_path / "queue.json"
    rows = [{"id": str(n), "street": f"{n} Example St", "city": "Detroit", "state": "MI", "zip": "48204"} for n in range(1, 4)]
    rows[0]["freshness_checked"] = (now - timedelta(hours=30)).isoformat()      # inside the 48-hour re-check: no call
    path.write_text(json.dumps({"items": rows}))
    monkeypatch.setattr(brain, "_na", lambda: SimpleNamespace(
        QUEUE_PATH=path, load_queue=lambda: desk_state.read(path, {})["items"], ET=ZoneInfo("America/New_York"), FRESHNESS_MAX_AGE_HOURS=72.0,
        rank_items=lambda r: list(r), parse_iso=lambda t: datetime.fromisoformat(t) if t else None, file_lock=lambda *_: nullcontext(),
        atomic_write_json=lambda p, data: desk_state.atomic(p, json.dumps(data))))
    calls = []
    left = {"n": 401}

    def lookup(street, *a):
        calls.append(street)
        left["n"] -= 1
        return {"audit": {"listing": {"status": "Active"}}}
    monkeypatch.setattr(fls, "listing_lookup", lookup)
    monkeypatch.setattr(fls, "provider_day_left", lambda now=None: left["n"])
    monkeypatch.setattr(brain, "PRUNE_PROVIDER_FLOOR", 400)
    out = brain.prune(now, limit=10)
    assert calls == ["2 Example St"] and out["checked"] == 1                  # item 1 still fresh, item 3 left to the refill's calls


# -- v7.0b: free syntax + DNS precheck before a paid verifier ------------------------------------------------------------------------
def test_a_dead_domain_or_bad_syntax_is_invalid_without_spending_a_credit(tmp_path, monkeypatch):
    from engine import cold_guard, email_verifier as ev
    calls = []
    monkeypatch.setattr(ev, "providers", lambda: [("emailable", "EMAILABLE_KEY", lambda e, k: calls.append(e) or ev.Answer(ev.SAFE, "deliverable"))])
    monkeypatch.setenv("EMAILABLE_KEY", "k")
    monkeypatch.setattr(ev, "zero_balance", lambda *a: False)
    monkeypatch.setattr(ev, "ALLOWANCE", {})
    monkeypatch.setattr(cold_guard, "dead_domain", lambda a: "the domain doesn't exist" if a.endswith("@nowhere-example.com") else None)
    db = tmp_path / "v.db"
    bad = ev.verify("pat@nowhere-example.com", db)
    assert bad["verdict"] == ev.INVALID and bad["provider"] == "precheck" and calls == []
    assert ev.verify("pat@nowhere-example.com", db)["cached"] is True and calls == []          # cached: never asked again
    assert ev.verify("pat..x@ok-example.com", db)["provider"] == "precheck" and calls == []   # bad syntax
    good = ev.verify("pat@ok-example.com", db)
    assert good["verdict"] == ev.SAFE and calls == ["pat@ok-example.com"]
    monkeypatch.setattr(cold_guard, "dead_domain", lambda a: (_ for _ in ()).throw(OSError("dns down")))
    assert ev.verify("quinn@ok2-example.com", db)["verdict"] == ev.SAFE                       # DNS trouble: the providers decide
    monkeypatch.setattr(ev, "PRECHECK", False)
    monkeypatch.setattr(cold_guard, "dead_domain", lambda a: "dead")
    assert ev.verify("lee@nowhere2-example.com", db)["provider"] == "emailable"


# -- v7.0b: free roster read on the office's own site before any paid search ---------------------------------------------------------
def test_the_agents_address_on_the_office_roster_is_found_without_a_paid_search(monkeypatch):
    from engine import contact_enrichment as ce, public_data_enricher as pde, free_lead_sourcing as fls
    store: dict = {}
    monkeypatch.setattr(fls, "_cached", lambda k, now: store.get(k))
    monkeypatch.setattr(fls, "_store", lambda k, v, now: store.__setitem__(k, v))
    monkeypatch.setattr(pde, "_robots_decision", lambda url: (True, "", False))
    monkeypatch.setattr(pde, "_pace", lambda host, source: None)
    fetched = []

    class R:
        status_code = 200

        def __init__(self, text):
            self.text = text

    def transport(method, url, **kw):
        fetched.append(url)
        if url.endswith("/agents"):
            return R("Our team: Quinn Sample quinn.sample@samplecrest-realty.com | office info@samplecrest-realty.com "
                     "Lee Other lee@samplecrest-realty.com")
        return R("")
    monkeypatch.setattr(pde, "TRANSPORT", transport)
    paid = []
    monkeypatch.setattr(ce, "_hunter", lambda *a, **k: paid.append("hunter"))
    monkeypatch.setattr(ce, "_serper", lambda *a, **k: paid.append("serper"))
    monkeypatch.setattr(ce, "_tavily", lambda *a, **k: paid.append("tavily"))
    monkeypatch.setattr(ce, "_verifier_down", lambda: False)
    monkeypatch.setattr(ce, "_verify", lambda e: "SAFE_TO_EMAIL")
    got = ce.find_agent_email("Quinn Sample", brokerage="Samplecrest Realty", office_domain="samplecrest-realty.com", city="Toledo",
                              state="OH", phone="4195550100", want_phone=False)
    assert got["email"] == "quinn.sample@samplecrest-realty.com" and got["source"] == "roster", got
    assert paid == [] and fetched[0] == "https://samplecrest-realty.com/agents"
    monkeypatch.setattr(ce, "ROSTER_FREE", False)
    store.clear(); fetched.clear()
    ce.find_agent_email("Quinn Sample", brokerage="Samplecrest Realty", office_domain="samplecrest-realty.com", phone="4195550100",
                        want_phone=False)
    assert fetched == [] and "hunter" in paid


# -- v7.0b: the shortlist keeps only buyers whose buy box fits ----------------------------------------------------------------------
def test_the_shortlist_drops_buyers_the_dispatcher_would_skip_as_buy_box_mismatch():
    from datetime import datetime, timezone
    from engine import buyer_shortlist as bs
    now = datetime(2026, 12, 11, 15, tzinfo=timezone.utc)
    deal = {"state": "OH", "city": "Dayton", "zip": "45405", "market": "Dayton", "stage": "OFFER_SENT", "facts": {"price_floor": 140000},
            "buyers": {"capped@buyer-example.com": {"max_price": 90000}}}
    base = {"state": "OH", "market": "Dayton", "city": "Dayton", "zips": ["45405"], "box": "Dayton 45405 SFR flips", "replied_before": True,
            "deeds_365": 4}
    buyers = [{**base, "id": f"b{i}@buyer-example.com", "email": f"b{i}@buyer-example.com", "name": f"Buyer {i}"} for i in range(3)]
    buyers += [{**base, "id": "capped@buyer-example.com", "email": "capped@buyer-example.com", "name": "Capped"},
               {**base, "id": "signed@buyer-example.com", "email": "signed@buyer-example.com", "name": "Signed", "signed_deals_only": True}]
    ids = [r["id"] for r in bs.rank(deal, buyers, now)]
    assert "capped@buyer-example.com" not in ids and "signed@buyer-example.com" not in ids
    bs.FIT_FILTER = False
    try:
        both = [r["id"] for r in bs.rank(deal, buyers, now)]
    finally:
        bs.FIT_FILTER = True
    assert ids and set(ids) < set(both)


# -- v7.0b: verified routine buyers reach the buyer registry -------------------------------------------------------------------------
def test_routine_buyers_with_a_safe_address_join_the_registry(tmp_path, monkeypatch):
    import json
    from datetime import datetime, timezone
    from engine import routine_ingest as ri
    monkeypatch.setenv("CEO_STATE_DIR", str(tmp_path))
    now = datetime(2026, 12, 11, 16, tzinfo=timezone.utc)
    assert ri.market_label("[ROUTINE-BUYERS] Dayton") == "Dayton" and ri.market_label("hello") == ""
    targets = [{"email": "quinn@samplecrest-homes.com", "name": "Quinn Sample", "org": "Samplecrest Homes LLC", "source": "https://x.example/about",
                "data": {"state": "OH", "county": "Montgomery", "counties": ["Montgomery", "Greene"], "price_band": "$40K-$150K"}},
               {"email": "lee@maybe-example.com", "name": "Lee Other", "data": {"state": "OH", "county": "Montgomery"}}]
    verdicts = {"quinn@samplecrest-homes.com": "SAFE_TO_EMAIL", "lee@maybe-example.com": "CATCH_ALL"}
    assert ri.register_buyers(targets, "Dayton", now, verify=lambda e: {"verdict": verdicts[e]}) == 1
    rows = json.loads((tmp_path / "verified_buyers.json").read_text())["buyers"]
    assert [r["email"] for r in rows] == ["quinn@samplecrest-homes.com"]
    assert rows[0]["market"] == "Dayton" and "Montgomery County" in rows[0]["box"] and rows[0]["email_verdict"] == "SAFE_TO_EMAIL"
    assert ri.register_buyers(targets, "Dayton", now, verify=lambda e: {"verdict": verdicts[e]}) == 0     # same buyer: no duplicate
    monkeypatch.setattr(ri, "TO_REGISTRY", False)
    assert ri.register_buyers(targets, "Dayton", now, verify=lambda e: {"verdict": "SAFE_TO_EMAIL"}) == 0
