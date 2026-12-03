"""engine/free_lead_sourcing.py: the Dec 2026 sprint's queue refill, Touch-1 copy, contact discovery, Apify guard and mailbox pacing.

Everything is offline: no Gmail, no DNS, no HTTP (the module's one request seam `_http` and the provider fetches are replaced), every
file lives under tmp_path, and every street, name, phone and address below is invented.
"""
from __future__ import annotations

import fcntl
import importlib
import json
import math
import os
import re
import stat
import sys
import time
import warnings
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from core.config import settings

ROOT = Path(__file__).resolve().parent.parent
ET = ZoneInfo("America/New_York")
NOON = datetime(2026, 12, 2, 12, 0, tzinfo=ET)          # a Wednesday, inside every state's morning start
EVENING = datetime(2026, 12, 2, 20, 0, tzinfo=ET)
POSTAL = "100 Test St, Testville, OH 45999"
TODAY = NOON.date()
LAT0, LON0 = 39.1000, -84.5000                           # an invented map point; every sold comp below sits due north of it
MI_PER_DEG = 3958.7613 * math.pi / 180                   # miles per degree of latitude on core.geo's sphere


@pytest.fixture()
def env(tmp_path, monkeypatch):
    drops = tmp_path / "drops"
    drops.mkdir()
    monkeypatch.setenv("NATIONAL_AUTOPILOT_DROPS", str(drops))
    monkeypatch.setenv("NATIONAL_AUTOPILOT_STATE_DIR", str(tmp_path / "nastate"))
    monkeypatch.setenv("LEAD_SOURCING_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("LEAD_SOURCING_DB", str(tmp_path / "state" / "ledger.db"))
    monkeypatch.setenv("EMAIL_VERIFY_CACHE", str(tmp_path / "verify.db"))
    for key in list(os.environ):
        if key.startswith("POOL_SMTP_"):
            monkeypatch.delenv(key)
    for key in ("HUNTER_API_KEY", "SERPER_API_KEY", "APIFY_API_TOKEN", "MEV_API_KEY", "EMAILABLE_API_KEY", "CAMPAIGNKIT_API_KEY"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("SMTP_USER", "operator@example.com")
    monkeypatch.setenv("SMTP_APP_PASSWORD", "abcdabcdabcdabcd")
    for n in (1, 2, 3, 4):
        monkeypatch.setenv(f"POOL_SMTP_{n}_USER", f"pool{n}box@example.com")
        monkeypatch.setenv(f"POOL_SMTP_{n}_PASS", "abcdabcdabcdabcd")
    sys.modules.pop("scripts.national_autopilot", None)
    sys.path.insert(0, str(ROOT / "scripts"))
    try:
        na = importlib.reload(importlib.import_module("national_autopilot"))
    finally:
        sys.path.remove(str(ROOT / "scripts"))
    from engine import mi_deal_counter
    monkeypatch.setattr(mi_deal_counter, "COUNTER_PATH", tmp_path / "mi_principal_deals.json")
    monkeypatch.setattr(na, "read_sent_index", lambda days=45, now=None, account=None: na.SentIndex())
    monkeypatch.setattr(na, "imap_connect", lambda account=None: (_ for _ in ()).throw(OSError("no IMAP in tests")))
    monkeypatch.setattr(na.cold_guard, "dead_domain", lambda addr: None)
    monkeypatch.setattr(na, "disk_ok", lambda path=None: True)
    monkeypatch.setitem(settings(), "operator", {"name": "Test Operator", "company_name": "", "phone": "", "email": "",
                                                 "mailing_address": POSTAL})
    from engine import free_lead_sourcing as fls
    fls.reset_run_state()
    monkeypatch.setattr(fls, "policy", lambda: fls.normalize_policy({}))         # independent of config/pilot_policy.yaml
    monkeypatch.setattr(fls, "_http", lambda *a, **k: (_ for _ in ()).throw(AssertionError("no HTTP in tests")))
    monkeypatch.setattr(fls, "_realtor_robots", lambda: (True, "allowed"))     # no robots.txt request from a test
    unstubbed: list = []
    real_fetch_sold = fls._fetch_sold

    def no_sold_pull(*a, **k):                                                  # the comps code swallows a failed pull, so record it too
        unstubbed.append(a)
        raise AssertionError("a sold pull the test did not stub")
    monkeypatch.setattr(fls, "_fetch_sold", no_sold_pull)
    yield SimpleNamespace(fls=fls, na=na, tmp=tmp_path, drops=drops, state=tmp_path / "state", real_fetch_sold=real_fetch_sold)
    fls.reset_run_state()
    assert not unstubbed, "a test reached the sold-comps provider without stubbing it"


def _sg():
    from engine import send_state_gate as sg
    return sg


def _hc():
    from engine import human_copy as hc
    return hc


def _legal(env) -> str:
    return env.na.state_rules().required["IN"].legal_name


class Resp:
    def __init__(self, status: int = 200, data=None):
        self.status_code = status
        self._data = data

    def json(self):
        return self._data


def _calls(env, monkeypatch, handler):
    """Replace the module's request seam; every call is recorded (method, url, kwargs)."""
    calls = []

    def fake(method, url, **kw):
        calls.append((method, url, kw))
        return handler(method, url, kw)
    monkeypatch.setattr(env.fls, "_http", fake)
    return calls


def _mode(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


# =============================================================================================================================
# Touch-1 copy
# =============================================================================================================================
@pytest.mark.parametrize("state,zip_", [("OH", "43205"), ("IN", "46201"), ("TX", "75001"), ("MI", "48201"), ("TN", "37201"), ("AL", "35204"),
                                        ("WI", "53204")])
def test_the_listing_opener_passes_the_copy_rules_the_linter_and_the_state_gate(env, state, zip_):
    na, sg, hc = env.na, _sg(), _hc()
    body = env.fls.touch1_listing_body({"agent_name": "Test Agent", "street": "123 Example St", "city": "Testville", "state": state, "zip": zip_})
    final = na.clean_footer(body)
    assert na.copy_problems(final) == []
    assert hc.lint(body) == []
    assert sg.blocked_reason(state, sg.LISTING_INQUIRY, final, na.state_rules(), zip=zip_, city="Testville") is None
    assert na.state_block({"state": state, "zip": zip_, "city": "Testville", "body": body}) is None
    low = body.lower()
    assert "$" not in body and "earnest" not in low and "deposit" not in low and "assign" not in low and "offer of" not in low
    numbered = [ln for ln in body.splitlines() if re.match(r"^\s*\(?\d+[.)]", ln)]
    assert len(numbered) == 4 and all(ln.startswith("(") for ln in numbered)
    above, below = hc.split_signature(body)
    assert below.startswith("Thanks,") and hc.word_count(above) < 110
    assert body.splitlines()[0 if state != "IN" else 3] == "Hi Test,"
    assert POSTAL in body and 'reply "no more"' in body


def test_indiana_opens_with_the_exact_statutory_sentence_and_the_legal_name(env):
    body = env.fls.touch1_listing_body({"agent_name": "Test Agent", "street": "123 Example St", "city": "Indianapolis", "state": "IN", "zip": "46201"})
    sentence = env.na.state_rules().required["IN"].sentence
    assert body.startswith(sentence + "\n")
    assert _legal(env) in body[len(sentence):len(sentence) + 400]
    assert body.count(sentence) == 1
    lines = body.splitlines()
    assert lines[2] == "" and lines[3] == "Hi Test,"


def test_ohio_carries_the_pre_contract_note_above_the_sign_off(env):
    fls = env.fls
    body = fls.touch1_listing_body({"agent_name": "Test Agent", "street": "123 Example St", "city": "Columbus", "state": "OH", "zip": "43205"})
    assert fls.OHIO_NOTE in body and "R.C. 5301.95" in body
    assert body.index(fls.OHIO_NOTE) < body.index("\nThanks,")
    other = fls.touch1_listing_body({"agent_name": "Test Agent", "street": "123 Example St", "city": "Nashville", "state": "TN", "zip": "37201"})
    assert "R.C. 5301.95" not in other


def test_a_team_or_office_name_is_greeted_hi_there(env):
    fls = env.fls
    for name in ("The Example Group", "Example Realty Team", "Front Office", "", None, "J."):
        assert fls.greeting_name(name) == "there", name
    assert fls.greeting_name("TEST AGENT") == "Test"
    body = fls.touch1_listing_body({"agent_name": "The Example Group", "street": "123 Example St", "city": "Columbus", "state": "OH", "zip": "43205"})
    assert body.startswith("Hi there,")


def test_a_lot_gets_lot_questions_and_still_passes(env):
    na = env.na
    body = env.fls.touch1_listing_body({"agent_name": "Test Agent", "street": "123 Example St", "city": "Columbus", "state": "OH", "zip": "43205",
                                        "property_class": "land"})
    assert "furnace" not in body and "survey" in body
    assert na.copy_problems(na.clean_footer(body)) == [] and _hc().lint(body) == []


def test_the_sign_off_never_copies_another_states_disclosure_lines(env):
    """The sniper's sign_off copies the first queue item's tail; an Indiana item's tail carries the statutory lines, which never reach Ohio."""
    na, fls = env.na, env.fls
    sentence = na.state_rules().required["IN"].sentence
    indiana_tail = (f"Hi Sam,\n\nIs it still available?\n\nThanks,\nTest\n\n{sentence}\nSolicitor: {_legal(env)}. Expected purchaser of any house offered "
                    f"to me: {_legal(env)}.\nTest Operator, {POSTAL}\nIf you'd rather not hear from me, reply \"no more\".")
    na.atomic_write_json(na.QUEUE_PATH, {"items": [{"id": "W9-1", "to": "x@agentnine.example.com", "street": "900 Fir Ln", "body": indiana_tail}]})
    body = fls.touch1_listing_body({"agent_name": "Test Agent", "street": "123 Example St", "city": "Columbus", "state": "OH", "zip": "43205"})
    assert sentence not in body and "Solicitor:" not in body
    assert body.rstrip().endswith('reply "no more".') and POSTAL in body


def test_the_partner_note_passes_the_partner_rules_and_the_gate_and_omits_the_band_in_michigan(env):
    na, sg, fls = env.na, _sg(), env.fls
    for state in ("OH", "IN", "MI", "TN", "AL"):
        body = fls.touch1_partner_body({"contact_name": "Test Buyer", "market": "Testville", "state": state})
        final = na.clean_footer(body)
        assert na.partner_copy_problems(final, "") == [], state
        assert _hc().lint(body) == [], state
        assert sg.blocked_reason(state, sg.BUYER_MARKETING, final, na.state_rules()) is None, state
        assert "assign" not in body.lower() and "123 Example" not in body
        assert ("$60K-$230K" in body) is (state in ("OH", "IN", "TN")), state      # AL and MI: no property marketing, so no band
    for state in ("TX", "WI"):                                                  # listing inquiries only: buyer notes never go there
        body = fls.touch1_partner_body({"contact_name": "Test Buyer", "market": "Testville", "state": state})
        assert sg.blocked_reason(state, sg.BUYER_MARKETING, na.clean_footer(body), na.state_rules()) is not None, state
    assert "$60K-$230K" in fls.touch1_partner_body({"contact_name": "Test Buyer", "market": "Columbus", "state": "OH"})
    mi = fls.touch1_partner_body({"company": "Test Holdings LLC", "market": "Detroit", "state": "MI"})
    assert "$" not in mi and mi.startswith("Hi there,")
    ind = fls.touch1_partner_body({"contact_name": "Test Buyer", "market": "Indianapolis", "state": "IN"})
    assert ind.startswith(na.state_rules().required["IN"].sentence)


def test_the_buyer_text_leads_with_indiana_lines_and_carries_the_stop_line(env):
    fls = env.fls
    ind = fls.sms_buyer_text({"contact_name": "Test Buyer", "market": "Indianapolis", "state": "IN"})
    assert ind.startswith(env.na.state_rules().required["IN"].sentence)
    assert "Hi Test, I'm sourcing as-is houses in Indianapolis ($60K-$230K)." in ind
    assert ind.rstrip().endswith("Reply STOP to opt out.") and _legal(env) in ind
    oh = fls.sms_buyer_text({"company": "Test Holdings LLC", "market": "Columbus", "state": "OH"})
    assert oh.startswith("Hi there,") and "$60K-$230K" in oh
    assert "$" not in fls.sms_buyer_text({"contact_name": "Test Buyer", "market": "Detroit", "state": "MI"})
    listing = fls.sms_listing_text({"agent_name": "Test Agent", "street": "123 Example St", "city": "Columbus", "state": "OH", "zip": "43205"})
    assert "123 Example St in Columbus" in listing and "Reply STOP" in listing


# =============================================================================================================================
# queue items and the sender's own gate
# =============================================================================================================================
def _cand(**over):
    c = {"street": "123 Example St", "city": "Cincinnati", "state": "OH", "zip": "45205", "county_fips": "39061", "county": "Hamilton",
         "ask": 100_000, "dom": 60, "price_cut": False, "beds": 3, "baths": 1, "sqft": 1200, "year_built": 1950, "units": 1,
         "property_type": "single_family", "agent_name": "Test Agent", "agent_email": "Agent@Example-Realty.com", "agent_phone": "(513) 555-0101",
         "office": {"name": "Example Realty", "email": "office@example-realty.com"}, "broker": {"name": "Example Realty"},
         "raw": {"details": [{"category": "Interior", "text": ["Bedrooms: 3"]}], "tags": ["basement"], "flags": {"is_pending": None},
                 "description": {"text": "Sold as-is, needs TLC."}},
         "listing_id": "L1", "url": "https://example.com/l1", "estimated_value": 160_000, "description": "Sold as-is, needs TLC.",
         "distress": ["as-is"], "market": "cincinnati", "market_label": "Cincinnati", "lat": LAT0, "lon": LON0}
    c.update(over)
    return c


def test_a_deal_item_follows_the_sender_schema_and_passes_refusal(env):
    na, fls = env.na, env.fls
    na.GATE_REQUIRE_VERIFIED = True
    item = fls.build_deal_item({**_cand(), "email_verdict": fls.SAFE}, source="test", id_prefix="FLS", now=NOON,
                               public_data={"parcel": {"owner_kind": "individual"}}, underwriting={"viable": True, "buyer_max": 90_000})
    assert item["id"] == "FLS-20261202-OH-45205-123-example-st"
    assert item["to"] == "agent@example-realty.com" and item["street"] == item["subject"] == "123 Example St"
    assert item["kind"] == "cold_opener" and item["timezone"] == "America/New_York" and item["email_verdict"] == "SAFE_TO_EMAIL"
    assert isinstance(item["ask"], int) and item["county_fips"] == "39061" and item["market"] == "Cincinnati"
    assert set(item["audit"]) == {"office", "broker", "raw"} and "brokerage_check" not in item["audit"] and "reo_check" not in item["audit"]
    assert item["street_key"] == "123 example st" and "public_data" in item and "underwriting" in item
    st = na.load_state()
    ctx = na.Context.build(st, na.SentIndex(), check_dns=False)
    assert na.refusal({**item, "held": False}, ctx, NOON) is None


def test_no_evidence_means_no_invented_verdict_and_the_gate_refuses(env):
    na, fls = env.na, env.fls
    na.GATE_REQUIRE_VERIFIED = True
    item = fls.build_deal_item(_cand(office=None, broker=None, raw=None), source="test", id_prefix="FLS", now=NOON)
    assert "audit" not in item and "email_verdict" not in item
    why = na.refusal({**item, "held": False}, na.Context.build(na.load_state(), na.SentIndex(), check_dns=False), NOON)
    assert why is not None


def test_a_non_safe_verdict_rides_along_so_the_sender_holds_the_item(env):
    na, fls = env.na, env.fls
    item = fls.build_deal_item({**_cand(), "email_verdict": fls.CATCH_ALL}, source="t", id_prefix="FLS", now=NOON)
    assert item["email_verdict"] == fls.CATCH_ALL
    why = na.refusal({**item, "held": False}, na.Context.build(na.load_state(), na.SentIndex(), check_dns=False), NOON)
    assert why is not None and why[0] == "hold" and "not verified safe" in why[1] and not fls.eligible_refusal(why)


def test_indiana_central_time_cities_wait_for_central_time(env):
    item = env.fls.build_deal_item(_cand(state="IN", city="Gary", zip="46402"), source="test", id_prefix="FLS", now=NOON)
    assert item["timezone"] == "America/Chicago"
    assert env.fls.build_deal_item(_cand(state="IN", city="Indianapolis", zip="46201"), source="t", id_prefix="FLS", now=NOON)["timezone"] == "America/New_York"


def test_a_partner_item_has_a_numeric_priority_and_passes_check_items(env):
    fls = env.fls
    item = fls.build_partner_item({"to": "Test@Example.com", "contact_name": "Test Buyer", "company": "Test Holdings LLC", "market": "Columbus",
                                   "state": "OH", "email_verdict": "SAFE_TO_EMAIL"}, source="test", now=NOON)
    assert item["id"] == "P-test-example-com" and item["to"] == "test@example.com" and item["subject"] == "Your buy box in Columbus?"
    assert item["kind"] == "cash_buyer" and item["track"] == "partner" and isinstance(item["priority"], (int, float))
    [(shaped, why)] = fls.check_items([item], track="partner", live=False)
    assert shaped["street_key"] == "partner-p-test-example-com" and fls.eligible_refusal(why)


def test_check_items_shapes_holds_and_skips_like_the_loader(env):
    na, fls = env.na, env.fls
    a = fls.build_deal_item({**_cand(), "email_verdict": fls.SAFE}, source="t", id_prefix="FLS", now=NOON)
    b = fls.build_deal_item({**_cand(street="456 Sample Ave", agent_email="two@example-realty.com"), "email_verdict": fls.SAFE}, source="t", id_prefix="FLS", now=NOON)
    na.atomic_write_json(na.QUEUE_PATH, {"items": [], "hold": [a["id"]], "skip": ["456 sample"]})
    res = dict((it["id"], why) for it, why in fls.check_items([a, b], track="deals", live=False))
    assert res[a["id"]][0] == "hold" and "held by the operator" in res[a["id"]][1]
    assert res[b["id"]] == ("permanent", "on the queue's skip list (the loader drops it)")
    assert fls.eligible_refusal(None) and fls.eligible_refusal(("hold", "OH recipients wait until 8:30 AM ET"))
    assert fls.eligible_refusal(("hold", "pre-send gate [mx_unavailable]: DNS lookup unavailable")) and not fls.eligible_refusal(("hold", "held by the operator"))
    assert not fls.eligible_refusal(("hold", "hand-only, the operator sends it: OH recipients wait until 8:30 AM ET"))   # only the sender's own wording
    assert not fls.eligible_refusal(("permanent", "pre-send gate [mx_unavailable]: DNS lookup unavailable"))


def test_append_items_dedupes_and_keeps_the_object_form(env):
    na, fls = env.na, env.fls
    old = fls.build_deal_item({**_cand(), "email_verdict": fls.SAFE}, source="t", id_prefix="FLS", now=NOON)
    na.atomic_write_json(na.QUEUE_PATH, {"generated_at": "x", "items": [old], "hold": ["H1"], "skip": [], "merges": [{"at": "y", "added": 1}]})
    same_id = {**old, "to": "other@example-realty.com", "street": "1 Other St"}
    same_to = {**old, "id": "FLS-2", "street": "2 Other St"}
    same_street = {**old, "id": "FLS-3", "to": "third@example-realty.com", "street": "123 EXAMPLE STREET"}
    fresh = fls.build_deal_item({**_cand(street="456 Sample Ave", agent_email="fresh@example-realty.com"), "email_verdict": fls.SAFE}, source="t", id_prefix="FLS", now=NOON)
    twin = {**fresh, "id": "FLS-4"}
    res = fls.append_items([same_id, same_to, same_street, fresh, twin], queue="deals")
    assert (res["added"], res["skipped_dupes"]) == (1, 4) and res["added_ids"] == [fresh["id"]]
    doc = json.loads(na.QUEUE_PATH.read_text())
    assert isinstance(doc, dict) and doc["generated_at"] == "x" and doc["merges"] == [{"at": "y", "added": 1}] and doc["hold"] == ["H1"]
    assert [i["id"] for i in doc["items"]] == [old["id"], fresh["id"]] and "held" not in doc["items"][1]
    held = fls.build_deal_item({**_cand(street="789 Test Rd", agent_email="held@example-realty.com"), "email_verdict": fls.SAFE}, source="t", id_prefix="FLS", now=NOON)
    assert fls.append_items([held], queue="deals", hold=True)["added"] == 1
    assert json.loads(na.QUEUE_PATH.read_text())["hold"] == ["H1", held["id"]]
    assert {i["id"]: i["held"] for i in na.load_queue()}[held["id"]] is True


def test_a_bare_list_deal_queue_is_never_written(env):
    na, fls = env.na, env.fls
    na.atomic_write_json(na.QUEUE_PATH, [{"id": "X"}])
    before = na.QUEUE_PATH.read_text()
    item = fls.build_deal_item({**_cand(), "email_verdict": fls.SAFE}, source="t", id_prefix="FLS", now=NOON)
    with pytest.raises(fls.QueueShapeError):
        fls.append_items([item], queue="deals")
    assert na.QUEUE_PATH.read_text() == before
    with pytest.raises(ValueError):
        fls.append_items([{"id": "Z", "to": "z@example.com"}], queue="deals")           # a deal needs street / subject / body / state


def test_partner_append_turns_a_bare_list_into_the_object_form_and_dedupes_company(env):
    na, fls = env.na, env.fls
    na.atomic_write_json(na.PARTNER_QUEUE_PATH, [{"id": "P-1", "to": "a@test-holdings.example.com", "company": "Test Holdings LLC"}])
    one = fls.build_partner_item({"to": "b@test-holdings.example.com", "company": "Test Holdings, LLC", "market": "Columbus", "state": "OH"}, source="t", now=NOON)
    two = fls.build_partner_item({"to": "c@sample-capital.example.com", "company": "Sample Capital", "market": "Columbus", "state": "OH"}, source="t", now=NOON)
    res = fls.append_items([one, two], queue="partners", hold=True)
    assert (res["added"], res["skipped_dupes"]) == (1, 1)
    doc = json.loads(na.PARTNER_QUEUE_PATH.read_text())
    assert isinstance(doc, dict) and [i["id"] for i in doc["items"]] == ["P-1", two["id"]] and doc["hold"] == [two["id"]]


@pytest.mark.parametrize("shape", [{"items": {"P-x": {"to": "x@example.com"}}, "hold": ["H"], "note": "keep"}, "a string, not a queue"])
def test_a_damaged_partner_queue_is_never_overwritten(env, shape):
    """na.partner_file() reads a non-list "items" as [], so the raw file is judged first: a wrong shape writes nothing, not even the
    checksummed backup, and the old items survive for the operator to repair."""
    na, fls = env.na, env.fls
    na.atomic_write_json(na.PARTNER_QUEUE_PATH, shape)
    files = {p.name: p.read_bytes() for p in na.PARTNER_QUEUE_PATH.parent.iterdir() if p.is_file() and p.name != ".queue.lock"}
    item = fls.build_partner_item({"to": "test@example.com", "company": "Test Holdings LLC", "market": "Columbus", "state": "OH"}, source="t", now=NOON)
    with pytest.raises(fls.QueueShapeError):
        fls.append_items([item], queue="partners")
    assert {p.name: p.read_bytes() for p in na.PARTNER_QUEUE_PATH.parent.iterdir() if p.is_file() and p.name != ".queue.lock"} == files


# =============================================================================================================================
# contacts
# =============================================================================================================================
def test_hunter_found_on_a_page_is_accepted_and_a_pattern_guess_never(env):
    fls = env.fls
    assert fls.hunter_acceptable({"email": "a@x.example.com", "provenance": "found", "sources": [{"uri": "https://x.example.com/team"}], "score": 85})
    assert not fls.hunter_acceptable({"email": "a@x.example.com", "provenance": "inferred", "sources": [{"uri": "u"}], "score": 99})
    assert not fls.hunter_acceptable({"email": "a@x.example.com", "provenance": "found", "sources": [], "score": 99})
    assert not fls.hunter_acceptable({"email": "a@x.example.com", "provenance": "found", "sources": [{"uri": "u"}], "score": 60})
    assert not fls.hunter_acceptable({"value": "a@x.example.com", "provenance": "previously_found", "sources": [{"uri": "u"}], "confidence": 90})


def test_discover_rejects_inferred_and_uses_found(env, monkeypatch):
    fls = env.fls
    monkeypatch.setenv("HUNTER_API_KEY", "test-key")
    checked = []
    monkeypatch.setattr(fls, "verify_email", lambda e: checked.append(e) or fls.SAFE)
    inferred = {"data": {"email": "test.agent@example-realty.com", "score": 95, "provenance": "inferred", "sources": []}}
    domain_guess = {"data": {"emails": [{"value": "tagent@example-realty.com", "first_name": "Test", "last_name": "Agent", "type": "personal",
                                         "provenance": "inferred", "confidence": 92, "sources": []}]}}
    calls = _calls(env, monkeypatch, lambda m, url, kw: Resp(200, inferred if url.endswith("email-finder") else domain_guess))
    out = fls.discover_email("Test Agent", brokerage="Example Realty", domain="example-realty.com")
    assert out["email"] is None and checked == [] and len(calls) == 2
    assert all(kw["headers"]["X-API-KEY"] == "test-key" and "@" not in kw["headers"]["User-Agent"] for _m, _u, kw in calls)
    fls.reset_run_state()
    found = {"data": {"email": "tagent@sample-homes.com", "score": 88, "provenance": "found",
                      "sources": [{"domain": "sample-homes.com", "uri": "https://sample-homes.com/agents"}]}}
    calls = _calls(env, monkeypatch, lambda m, url, kw: Resp(200, found))
    out = fls.discover_email("Test Agent", brokerage="Sample Homes", domain="sample-homes.com")
    assert out == {"email": "tagent@sample-homes.com", "verdict": fls.SAFE, "provenance": "found", "source": "hunter", "checked": 1}
    assert len(calls) == 1 and calls[0][2]["params"]["domain"] == "sample-homes.com"
    again = fls.discover_email("Test Agent", brokerage="Sample Homes", domain="sample-homes.com")          # cached 30 days: no second request
    assert again["email"] == "tagent@sample-homes.com" and len(calls) == 1 and fls.used("hunter") == 3     # 2 above + this one


def test_serper_snippets_yield_only_this_agents_address(env):
    data = {"organic": [
        {"title": "Test Agent - Example Realty", "snippet": "Reach Test Agent at tagent@example-realty.com or info@example-realty.com."},
        {"title": "Office", "snippet": "frontdesk@other-example.com handles all inquiries."},
        {"title": "Team page", "snippet": "listings@example-realty.com, agent@example.net. Phone 555-0101."},
        "not a dict"]}
    got = env.fls.extract_serper_emails(data, first="test", last="agent", domain="example-realty.com", brokerage="Example Realty")
    assert got == ["tagent@example-realty.com"]              # "agent@" is a surname alone and "listings@" a shared inbox: neither is hers
    assert env.fls.extract_serper_emails({"organic": []}, first="test", last="agent") == []
    no_domain = {"organic": [{"title": "x", "snippet": "listings@examplerealty.com and frontdesk@other-example.com and desk@kw.com"}]}
    assert env.fls.extract_serper_emails(no_domain, first="sam", last="tester", brokerage="Example Realty") == []
    assert env.fls.extract_serper_emails(no_domain, first="sam", last="tester", brokerage="Keller Williams Metro") == []


def test_serper_never_takes_a_colleagues_or_a_strangers_address_for_the_agents(env, monkeypatch):
    """Only the agent's FULL name in the local part, on free webmail or the listing office's own domain: never a domain-only match, a
    franchise-wide brand domain, a shared inbox, or a first name / surname alone (the opener would greet the agent in someone else's
    mailbox)."""
    fls = env.fls
    ex = fls.extract_serper_emails
    page = {"organic": [{"title": "Agents", "snippet": "sam.tester@gmail.com, stester@example-realty.com, tester.sam@kw.com, pat.tester@example-realty.com, "
                                                       "samtester2@yahoo.com, sam.tester.team@gmail.com, desk@example-realty.com, sam@example-realty.com"}]}
    assert ex(page, first="sam", last="tester", domain="example-realty.com") == ["sam.tester@gmail.com", "stester@example-realty.com", "samtester2@yahoo.com"]
    assert ex(page, first="sam", last="tester") == ["sam.tester@gmail.com", "samtester2@yahoo.com"]          # no office domain: webmail only
    assert ex({"organic": [{"snippet": "reach zack.sample@gmail.com"}]}, first="pat", last="sample") == []    # the surname alone
    assert ex({"organic": [{"snippet": "joanne.q@yahoo.com"}]}, first="ann", last="sample") == []              # a first name inside a longer one
    assert [fls.name_local_match(x, "Sam", "Tester") for x in ("sam.tester", "s.tester", "tester.sam", "sam_tester", "samtester", "stester")] == [True] * 6
    assert not any(fls.name_local_match(x, "Sam", "Tester") for x in ("sam", "tester", "pat.tester", "listings", "desk", "frontdesk", "team.sam.tester"))
    assert not fls.office_domain_match("kw.com", "") and not fls.office_domain_match("gmail.com", "gmail.com")
    monkeypatch.setenv("SERPER_API_KEY", "serper-key")
    checked = []
    monkeypatch.setattr(fls, "verify_email", lambda e: checked.append(e) or fls.SAFE)
    _calls(env, monkeypatch, lambda m, url, kw: Resp(200, {"organic": [{"title": "Office", "snippet": "Contact pat.other@kw.com or front desk desk@kw.com"}]}))
    out = fls.discover_email("Sam Tester", brokerage="Keller Williams Metro")
    assert out["email"] is None and checked == []                                     # nothing verified, nothing returned
    assert fls.route_contact(out["email"], out["verdict"], "(513) 555-0101") == "sms" and fls.route_contact(out["email"], out["verdict"], None) == "skip"


def test_discover_falls_back_to_one_serper_search(env, monkeypatch):
    fls = env.fls
    monkeypatch.setenv("SERPER_API_KEY", "serper-key")
    monkeypatch.setattr(fls, "verify_email", lambda e: fls.SAFE if e == "tagent@example-realty.com" else fls.CATCH_ALL)
    calls = _calls(env, monkeypatch, lambda m, url, kw: Resp(200, {"organic": [{"title": "Test Agent", "snippet": "tagent@example-realty.com"}]}))
    out = fls.discover_email("Test Agent", brokerage="Example Realty", domain="example-realty.com")
    assert out["email"] == "tagent@example-realty.com" and out["source"] == "serper" and out["provenance"] == "found"
    [(method, url, kw)] = calls
    assert method == "POST" and url == fls.SERPER_URL and json.loads(kw["data"]) == {"q": '"Test Agent" Example Realty email'}
    assert fls.discover_email("Test", brokerage="Example Realty")["email"] is None             # a first name alone: nothing is guessed


def test_budgets_stop_spending(env, monkeypatch):
    fls = env.fls
    assert fls.claim("serper", 2) and fls.claim("serper", 2) and not fls.claim("serper", 2) and fls.used("serper") == 2
    monkeypatch.setenv("HUNTER_API_KEY", "test-key")
    monkeypatch.setenv("SERPER_API_KEY", "serper-key")
    monkeypatch.setattr(fls, "HUNTER_MONTHLY_CAP", 1)
    monkeypatch.setattr(fls, "SERPER_MONTHLY_CAP", 0)
    monkeypatch.setattr(fls, "verify_email", lambda e: fls.SAFE)
    calls = _calls(env, monkeypatch, lambda m, url, kw: Resp(200, {"data": {"email": None}}))
    fls.discover_email("Test Agent", brokerage="Example Realty", domain="example-realty.com")
    fls.discover_email("Other Agent", brokerage="Example Realty", domain="example-realty.com")
    assert len(calls) == 1 and fls.used("hunter") == 1 and fls.used("serper") == 2       # the cap held: no domain search, no Serper call
    assert _mode(fls.ledger_path()) == 0o600
    assert fls.budget_status()["hunter"] == {"used": 1, "cap": 1}


def test_a_refusing_provider_is_not_asked_again_this_run(env, monkeypatch):
    fls = env.fls
    monkeypatch.setenv("HUNTER_API_KEY", "test-key")
    calls = _calls(env, monkeypatch, lambda m, url, kw: Resp(429, {}))
    fls.discover_email("Test Agent", domain="example-realty.com")
    fls.discover_email("Other Agent", domain="example-realty.com")
    assert len(calls) == 1 and fls._STOPPED.get("hunter") == "http_429"


def test_routing_safe_to_queue_catch_all_to_texts_invalid_to_quarantine(env):
    fls = env.fls
    assert fls.route_contact("a@x.example.com", fls.SAFE, "(513) 555-0101") == "queue"
    assert fls.route_contact("a@x.example.com", fls.CATCH_ALL, "(513) 555-0101") == "sms"
    assert fls.route_contact("a@x.example.com", fls.CATCH_ALL, None) == "skip"
    assert fls.route_contact("a@x.example.com", fls.FAIL_CLOSED, "(513) 555-0101") == "sms"
    assert fls.route_contact("a@x.example.com", fls.INVALID, "(513) 555-0101") == "quarantine"
    assert fls.route_contact(None, None, "(513) 555-0101") == "sms" and fls.route_contact(None, None, None) == "skip"


def test_the_sms_queue_skips_stopped_phones_and_dedupes(env):
    na, fls = env.na, env.fls
    st = na.load_state()
    st["do_not_contact_phones"] = ["5135550199"]
    st["do_not_contact"] = ["stopped@example-realty.com"]
    na.atomic_write_json(na.STATE_PATH, st)
    rows = [{"phone": "(513) 555-0199", "street": "123 Example St", "text": "t"},
            {"phone": "(513) 555-0101", "street": "456 Sample Ave", "text": "t"},
            {"phone": "(513) 555-0102", "street": "789 Test Rd", "email": "stopped@example-realty.com", "text": "t"},
            {"phone": "not a phone", "street": "1 Other St"}]
    assert fls.sms_queue_add(rows) == {"added": 1, "skipped_stop": 2, "skipped_dupes": 0, "skipped_invalid": 1}
    assert fls.sms_queue_add([{"phone": "513.555.0101", "street": "456 SAMPLE AVENUE"}])["skipped_dupes"] == 1
    doc = json.loads(fls.sms_queue_path().read_text())
    assert [r["phone10"] for r in doc["rows"]] == ["5135550101"] and _mode(fls.sms_queue_path()) == 0o600
    assert fls.quarantine_add([{"to": "bad@example-group.com", "street": "789 Test Rd", "reason": "invalid_email"}])["added"] == 1
    assert fls.quarantine_add([{"to": "BAD@example-group.com", "street": "789 test road", "reason": "again"}])["skipped_dupes"] == 1
    assert _mode(fls.quarantine_path()) == 0o600


# =============================================================================================================================
# Apify
# =============================================================================================================================
def test_allowed_actors_ships_empty():
    from engine import free_lead_sourcing as fls
    assert fls.ALLOWED_ACTORS == frozenset()


def test_apify_refuses_actors_off_the_list_and_runs_over_the_ceiling(env, monkeypatch):
    fls = env.fls
    calls = _calls(env, monkeypatch, lambda m, url, kw: Resp(200, {"data": {"current": {"monthlyUsageUsd": 4.40}}}))
    assert fls.apify_run("someone/zillow-scraper", {}, max_charge_usd=0.10, timeout_s=60, memory_mb=256)["reason"] == "actor_not_allowed"
    assert calls == []
    monkeypatch.setattr(fls, "ALLOWED_ACTORS", frozenset({"tester/test-actor"}))
    monkeypatch.setenv("APIFY_API_TOKEN", "apify-token")
    assert fls.apify_run("tester/test-actor", {}, max_charge_usd=0.10, timeout_s=60, memory_mb=300)["reason"] == "bad_memory"
    res = fls.apify_run("tester/test-actor", {}, max_charge_usd=0.20, timeout_s=60, memory_mb=256)
    assert res["ok"] is False and res["reason"] == "over_budget"
    assert [c[0] for c in calls] == ["GET"]                                             # the limits were read; no run was started


def test_apify_passes_the_caps_and_books_the_usage(env, monkeypatch):
    fls = env.fls
    monkeypatch.setattr(fls, "ALLOWED_ACTORS", frozenset({"tester/test-actor"}))
    monkeypatch.setenv("APIFY_API_TOKEN", "apify-token")

    def handler(method, url, kw):
        if method == "GET":
            return Resp(200, {"data": {"current": {"monthlyUsageUsd": 1.0}}})
        return Resp(201, {"data": {"id": "run1", "status": "SUCCEEDED", "defaultDatasetId": "ds1", "usageTotalUsd": 0.12}})
    calls = _calls(env, monkeypatch, handler)
    res = fls.apify_run("tester/test-actor", {"q": 1}, max_charge_usd=0.5, timeout_s=120, memory_mb=512)
    assert res["ok"] is True and res["run"]["usageTotalUsd"] == 0.12
    method, url, kw = calls[1]
    assert url.endswith("/acts/tester~test-actor/runs") and kw["params"]["maxTotalChargeUsd"] == 0.5
    assert kw["params"]["timeout"] == 120 and kw["params"]["memory"] == 512 and kw["params"]["waitForFinish"] == 60
    assert fls.budget_status()["apify_usd"]["booked"] == 0.12


# =============================================================================================================================
# listings
# =============================================================================================================================
def hrow(street="123 Example St", *, zip_="45205", state="OH", price=120_000, dom=60, ptype="single_family", status="for_sale", desc="Sold as-is.",
         office="Example Realty", email="agent@example-realty.com", **over):
    raw = {"advertisers": [{"type": "seller", "name": "Test Agent", "email": email, "phones": [{"number": "5135550101", "primary": True}],
                            "office": {"name": office, "email": "office@example-realty.com"}, "broker": {"name": office},
                            "photo": {"href": "https://ap.rdcpix.com/a.jpg"}}],
           "photos": ["https://ap.rdcpix.com/x.jpg"], "details": [{"category": "Interior", "text": ["Bedrooms: 3"]}], "tags": [], "flags": {},
           "location": {"county": {"name": "Hamilton", "fips_code": "39061"}}}
    row = {"address": street, "city": "Cincinnati", "state": state, "zip": zip_, "property_type": ptype, "list_price": price, "days_on_market": dom,
           "status": status, "mls_status": "Active", "description": desc, "raw": raw, "price_reduced": None, "original_list_price": None, "year_built": 1950,
           "sqft": 1200, "beds": 3, "baths": 1.0, "property_id": f"P-{street}", "url": "https://example.com/x", "estimated_value": 170_000,
           "distress_keywords": ["as-is"], "last_sale_price": None, "last_sale_date": None}
    row.update(over)
    return row


def test_pull_listings_keeps_only_pilot_candidates_best_first(env, monkeypatch):
    fls = env.fls
    new_build = hrow("13 New Ct")
    new_build["raw"]["flags"] = {"is_new_construction": True}
    rows = [hrow("10 Good St"),
            hrow("11 Pending St", status="pending"),
            hrow("12 Condo St", ptype="condos"),
            hrow("14 Bank St", desc="Bank owned property, sold as-is."),
            hrow("15 Fresh St", dom=10),
            hrow("16 Cut St", dom=10, price_reduced=True),
            hrow("17 Ibuyer St", office="Opendoor Brokerage LLC"),
            hrow("18 Six St", ptype="multi_family", desc="6 units, all rented."),
            hrow("19 Pricey St", price=300_000),
            hrow("20 Border St", state="KY", zip_="41011"),
            new_build,
            hrow("21 Duplex St", ptype="multi_family", desc="Up and down duplex, needs work.", lat=LAT0, lon=LON0)]
    monkeypatch.setattr(fls, "_realtor_robots", lambda: (True, "allowed"))
    asked = []
    monkeypatch.setattr(fls, "_fetch_for_sale", lambda z, lo, hi, limit: asked.append((z, lo, hi)) or (rows if z == "45205" else []))
    got = fls.pull_listings("cincinnati", limit=10)
    assert [c["street"] for c in got] == ["16 Cut St", "10 Good St", "21 Duplex St"]
    assert asked[0][1:] == (60_000, 230_000) and len(asked) == len(fls.FALLBACK_MARKETS["cincinnati"]["zips"])
    dup = got[2]
    assert dup["units"] == 2 and dup["county_fips"] == "39061" and dup["agent_email"] == "agent@example-realty.com"
    assert (dup["lat"], dup["lon"], dup["property_id"]) == (LAT0, LON0, "P-21 Duplex St")        # the map point the comps are held to
    assert set(dup["raw"]) == {"details", "tags", "flags", "description"} and "rdcpix" not in json.dumps(got)
    assert json.loads(fls.run_state_path().read_text())["zip_cursor"]["cincinnati"] == 0      # a full lap of the ZIP list
    assert fls.units_of({"property_type": "single_family", "description": "Two family rooms and a 1950 family kitchen."}) == 1


def test_a_provider_refusal_stops_every_later_pull(env, monkeypatch):
    fls = env.fls
    from engine import homeharvest_provider as hh
    monkeypatch.setattr(fls, "_realtor_robots", lambda: (True, "allowed"))
    asked = []

    def refuse(z, lo, hi, limit):
        asked.append(z)
        raise hh.ProviderBlocked("403 refused")
    monkeypatch.setattr(fls, "_fetch_for_sale", refuse)
    assert fls.pull_listings("cincinnati") == [] and len(asked) == 1 and fls.provider_blocked()
    assert fls.pull_listings("columbus") == [] and len(asked) == 1


def test_a_refusal_is_remembered_so_the_next_process_asks_nothing_until_the_pause_ends(env, monkeypatch):
    """The refill hook and the research-pack importer each run in a fresh process: a refusal is written to the run state for
    homeharvest_provider.pause_hours(), and the next process asks Realtor.com nothing (pulls, address lookups, sold flips) until it ends."""
    fls = env.fls
    from engine import homeharvest_provider as hh
    monkeypatch.setattr(hh, "_block", {"until": 0.0, "reason": None})          # this test's own copy of the provider's in-process pause
    monkeypatch.setattr(fls, "_realtor_robots", lambda: (True, "allowed"))
    asked = []

    def refuse(*a, **k):
        asked.append(a)
        raise hh.ProviderBlocked("403 refused")
    for name in ("_fetch_for_sale", "_fetch_sold", "_fetch_address"):
        monkeypatch.setattr(fls, name, refuse)
    assert fls.pull_listings("cincinnati") == [] and len(asked) == 1
    rec = json.loads(fls.run_state_path().read_text())["provider_block"]
    until = datetime.fromisoformat(rec["until"].replace("Z", "+00:00"))
    assert rec["reason"] == "refused:ProviderBlocked" and _mode(fls.run_state_path()) == 0o600
    assert abs((until - datetime.now(timezone.utc)) - timedelta(hours=hh.pause_hours())) < timedelta(minutes=5)
    fls.reset_run_state()                                                       # the next process: only the state file remembers
    assert fls.provider_blocked().startswith("provider refused earlier") and hh.blocked()
    assert fls.pull_listings("columbus") == [] and fls.listing_audit("123 Example St", "Cincinnati", "OH", "45205") is None
    assert fls.pull_recent_flips("cincinnati") == {"flips": 0, "agents": 0} and len(asked) == 1     # nothing asked inside the pause
    monkeypatch.setattr(hh, "pause_hours", lambda: 1.0)
    fls._remember_refusal("refused:ProviderBlocked")                            # a shorter pause never shortens the one in force
    assert json.loads(fls.run_state_path().read_text())["provider_block"]["until"] == rec["until"]
    monkeypatch.setattr(hh, "_block", {"until": 0.0, "reason": None})
    fls._update_run_state(lambda doc: doc.update(provider_block={"until": "2026-01-01T00:00:00Z", "reason": "refused:ProviderBlocked"}))
    fls.reset_run_state()                                                       # an expired pause is no refusal
    assert fls.provider_blocked() is None


def test_robots_refusal_means_no_request(env, monkeypatch):
    fls = env.fls
    monkeypatch.setattr(fls, "_realtor_robots", lambda: (False, "robots.txt does not allow the search path"))
    monkeypatch.setattr(fls, "_fetch_for_sale", lambda *a: (_ for _ in ()).throw(AssertionError("no request after a robots refusal")))
    assert fls.pull_listings("cincinnati") == [] and fls.provider_blocked().startswith("robots")


def test_listing_audit_returns_the_sniper_shaped_evidence(env, monkeypatch):
    fls = env.fls
    monkeypatch.setattr(fls, "_realtor_robots", lambda: (True, "allowed"))
    monkeypatch.setattr(fls, "_fetch_address", lambda loc: [hrow("1 Other St"), hrow("123 EXAMPLE STREET")])
    got = fls.listing_audit("123 Example St", "Cincinnati", "OH", "45205")
    assert got["office"] == {"name": "Example Realty", "email": "office@example-realty.com"} and got["broker"] == {"name": "Example Realty"}
    assert set(got["raw"]) == {"details", "tags", "flags", "description"} and "advertisers" not in json.dumps(got["raw"])
    assert fls.listing_audit("999 Missing St", "Cincinnati", "OH", "45205") is None


def test_recent_flips_build_the_agent_registry_and_queue_nothing(env, monkeypatch):
    fls, na = env.fls, env.na
    monkeypatch.setattr(fls, "_realtor_robots", lambda: (True, "allowed"))
    flip = hrow("30 Flip St", desc="Fully renovated with a new kitchen.", sold_price=180_000, sold_date="2026-10-01")
    plain = hrow("31 Plain St", desc="Original condition.", sold_price=90_000, sold_date="2026-10-02")
    monkeypatch.setattr(fls, "_fetch_sold", lambda z, days, limit: [flip, plain] if z == "45205" else [])
    res = fls.pull_recent_flips("cincinnati", days=180)
    assert res == {"flips": 1, "agents": 1}
    doc = json.loads(fls.flip_agents_path().read_text())
    [entry] = doc["agents"].values()
    assert entry["count"] == 1 and entry["email"] == "agent@example-realty.com" and _mode(fls.flip_agents_path()) == 0o600
    assert not na.QUEUE_PATH.exists()


def test_rehab_reads_the_condition_words_with_a_medium_floor(env):
    fls = env.fls
    assert fls.estimate_rehab(1200, "Sold as-is, needs TLC.")["scope"] == "medium"
    assert fls.estimate_rehab(1200, "Fire damage, gutted shell.")["scope"] == "gut"
    assert fls.estimate_rehab(1200, "Charming brick home.")["scope"] == "medium"
    assert fls.estimate_rehab(1200, "Newly renovated kitchen.")["scope"] == "medium"
    none = fls.estimate_rehab(None, "", units=2)
    assert none["sqft_assumed"] and none["sqft_used"] == 2 * fls.DEFAULT_SQFT_PER_UNIT and none["rehab"] >= 8_000


# =============================================================================================================================
# policy
# =============================================================================================================================
def test_the_policy_normalizes_any_shape_and_falls_back(env):
    fls = env.fls
    base = fls.normalize_policy({})
    assert (base["price_min"], base["price_max"], base["min_dom"]) == (60_000, 230_000, 45)
    assert set(base["markets"]) == {"cincinnati", "columbus", "indianapolis"} and base["markets"]["indianapolis"]["county_fips"] == "18097"
    pol = fls.normalize_policy({"listing_price_band": {"min": 70_000, "max": 210_000}, "min_days_on_market": 30,
                                "markets": [{"city": "Columbus", "state": "OH", "zips": ["43205"]}], "budgets": {"hunter": 100, "serper": 50}})
    assert (pol["price_min"], pol["price_max"], pol["min_dom"]) == (70_000, 210_000, 30)
    assert pol["markets"] == {"columbus": {"key": "columbus", "label": "Columbus", "state": "OH", "county": "Franklin", "county_fips": "39049", "zips": ["43205"]}}
    assert pol["budgets"]["hunter"] == 45 and pol["budgets"]["serper"] == 50
    assert fls.normalize_policy({"price_band": [500, 400]})["price_min"] == 60_000


def test_the_policy_reads_the_pilot_policy_yaml_shape(env):
    """config/pilot_policy.yaml's own keys: listing.price / min_dom / units, markets with fips, budgets *_month, queue, pacing."""
    fls = env.fls
    yaml_like = {"name": "dec_2026_funded_sprint",
                 "listing": {"price": {"min": 70_000, "max": 200_000}, "min_dom": 30, "units": {"min": 1, "max": 2}},
                 "markets": {"columbus": {"state": "OH", "county": "Franklin", "fips": "39049", "zips": ["43205", "43206"]}},
                 "budgets": {"apify_usd_month": 2.0, "hunter_searches_month": 20, "serper_queries_month": 100, "rentcast_calls_month": 45},
                 "queue": {"target_depth": 30, "max_new_per_refill": 10},
                 "pacing": {"primary": "reserved", "pool1": 15, "pool4": "not a number",
                            "pool2": {"reply_only_until_bounce_below": 0.03, "then": 10, "ramp_to": 16},
                            "pool3": {"reply_only_until_bounce_below": 0.02, "then": 12, "ramp_to": 18},
                            "pool5_plus_ramp": [2, 4, 8], "pool5_plus_ramp_days": 6}}
    pol = fls.normalize_policy(yaml_like)
    assert (pol["price_min"], pol["price_max"], pol["min_dom"], pol["units_min"], pol["units_max"]) == (70_000, 200_000, 30, 1, 2)
    assert pol["markets"]["columbus"]["county_fips"] == "39049" and pol["markets"]["columbus"]["zips"] == ["43205", "43206"]
    assert pol["budgets"] == {"hunter": 20, "serper": 100, "apify_usd": 2.0}
    assert pol["queue"] == {"target_depth": 30, "max_new": 10}
    plan = pol["pacing"]
    assert plan["reserved"] == ["primary"] and plan["steady"] == {"pool1": 15, "pool4": 18}     # an unreadable entry keeps its built-in rule
    assert plan["recovery"]["pool2"] == {"rate": 0.03, "then": 10, "ramp_to": 16} and plan["warmup"] == [2, 4, 8] and plan["warmup_days"] == 6
    bad = fls.normalize_policy({"listing": {"units": {"min": 2, "max": 9}}, "queue": {"target_depth": -1, "max_new_per_refill": 10_000},
                                "budgets": {"hunter_searches_month": 500, "apify_usd_month": 40}})
    assert (bad["units_min"], bad["units_max"]) == (1, 4) and bad["queue"] == {"target_depth": 40, "max_new": 15}
    assert bad["budgets"]["hunter"] == 45 and bad["budgets"]["apify_usd"] == 4.50                 # never above the module's hard caps
    assert fls.normalize_policy({})["pacing"] == fls.FALLBACK_PACING


def test_the_fallbacks_are_the_sprint_policy_numbers():
    from engine import free_lead_sourcing as fls
    base = fls.normalize_policy({})
    assert (base["price_min"], base["price_max"], base["min_dom"], base["units_min"], base["units_max"]) == (60_000, 230_000, 45, 1, 4)
    assert base["budgets"] == {"hunter": 45, "serper": 300, "apify_usd": 4.50} and base["queue"] == {"target_depth": 40, "max_new": 15}
    assert {k: m["county_fips"] for k, m in base["markets"].items()} == {"cincinnati": "39061", "columbus": "39049", "indianapolis": "18097"}
    plan = base["pacing"]
    assert plan["reserved"] == ["primary"] and plan["steady"] == {"pool1": 18, "pool4": 18}
    assert plan["recovery"] == {a: {"rate": 0.02, "then": 12, "ramp_to": 18} for a in ("pool2", "pool3")}
    assert plan["warmup"] == [3, 5, 10, 15, 20, 30] and plan["warmup_days"] == 14


def test_the_live_pilot_policy_file_is_read_by_its_own_keys():
    """When config/pilot_policy.yaml is active, every number the sourcing reads comes from it (whatever the numbers are)."""
    from engine import free_lead_sourcing as fls
    from engine import quant_pricing as qp
    raw = qp.pilot_policy()
    if not raw:
        pytest.skip("the pilot policy is off (config/pilot_policy.yaml missing, unnamed or invalid)")
    pol = fls.normalize_policy(raw)
    listing = raw["listing"]
    assert (pol["price_min"], pol["price_max"]) == (listing["price"]["min"], listing["price"]["max"]) and pol["min_dom"] == listing["min_dom"]
    assert (pol["units_min"], pol["units_max"]) == (listing["units"]["min"], listing["units"]["max"])
    assert set(pol["markets"]) == set(raw["markets"])
    assert all(pol["markets"][k]["zips"] == m["zips"] and pol["markets"][k]["county_fips"] == m["fips"] for k, m in raw["markets"].items())
    assert pol["queue"] == {"target_depth": raw["queue"]["target_depth"], "max_new": raw["queue"]["max_new_per_refill"]}
    assert pol["budgets"]["hunter"] == min(raw["budgets"]["hunter_searches_month"], fls.HUNTER_MONTHLY_CAP)
    assert pol["budgets"]["serper"] == min(raw["budgets"]["serper_queries_month"], fls.SERPER_MONTHLY_CAP)
    assert pol["pacing"]["reserved"] == [k for k, v in raw["pacing"].items() if v == "reserved"]


# =============================================================================================================================
# pacing
# =============================================================================================================================
def _seed_sends(na, now):
    st = na.load_state()
    t = lambda h: (now - timedelta(hours=h)).astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")     # noqa: E731
    st["sends"] = ([{"to": f"p2-{i}@example-realty.com", "timestamp": t(10 + i), "status": "sent", "account": "pool2", "subject": f"{i} Test St"} for i in range(20)]
                   + [{"to": f"p3-{i}@example-realty.com", "timestamp": t(10 + i), "status": "sent", "account": "pool3", "subject": f"{i} Sample St"} for i in range(10)])
    st["bounce_events"] = [{"email": "p2-0@example-realty.com", "kind": "hard", "ts": t(5), "code": "550", "account": "pool2"}]
    st["accounts"] = {a: {"first_send": "2026-11-22"} for a in ("pool1", "pool2", "pool3", "pool4")}
    na.atomic_write_json(na.STATE_PATH, st)


def test_apply_pacing_holds_pool2_frees_its_own_pool3_hold_and_reserves_the_primary(env):
    na, fls = env.na, env.fls
    _seed_sends(na, EVENING)
    na.atomic_write_json(na.MAILBOX_HOLDS_PATH, {"pool3": "auto-pacing reply-only: earlier", "pool1": "operator hold: vacation"})
    res = fls.apply_pacing(EVENING)
    assert res["holds_added"] == ["pool2"] and res["holds_removed"] == ["pool3"]
    holds = json.loads(na.MAILBOX_HOLDS_PATH.read_text())
    assert holds["pool1"] == "operator hold: vacation" and "pool3" not in holds
    assert holds["pool2"].startswith("auto-pacing") and "hard bounce" in holds["pool2"]
    assert "hard bounce" in na.pause_active(na.load_state(), EVENING, "pool2")["why"]      # the reply engine still answers known threads
    reserve = json.loads(na.PRIMARY_RESERVE_PATH.read_text())
    assert reserve["slots"] == na.DAILY_CAP and set(reserve) == {"slots", "until", "set"}
    assert abs(na.parse_when(reserve["until"]) - (EVENING + timedelta(days=7))) < timedelta(minutes=1)
    assert na.account_cap(na.load_accounts()[0], na.load_state(), EVENING) == 0
    again = fls.apply_pacing(EVENING + timedelta(hours=4))
    assert again["holds_added"] == [] and again["reserve"] is None and again["reserve_kept"] == "fresh"


def test_an_operator_hold_and_a_longer_operator_reserve_are_never_touched(env):
    na, fls = env.na, env.fls
    _seed_sends(na, EVENING)
    na.atomic_write_json(na.MAILBOX_HOLDS_PATH, {"pool2": "operator: hand replies only"})
    longer = {"slots": 5, "until": (EVENING + timedelta(days=10)).isoformat(), "set": "2026-12-01T00:00:00Z"}
    na.atomic_write_json(na.PRIMARY_RESERVE_PATH, longer)
    res = fls.apply_pacing(EVENING)
    assert res["holds_added"] == [] and res["reserve"] is None and res["reserve_kept"]
    assert json.loads(na.MAILBOX_HOLDS_PATH.read_text()) == {"pool2": "operator: hand replies only"}
    assert json.loads(na.PRIMARY_RESERVE_PATH.read_text()) == longer


def test_a_dry_pacing_run_writes_nothing(env):
    na, fls = env.na, env.fls
    _seed_sends(na, EVENING)
    res = fls.apply_pacing(EVENING, dry=True)
    assert res["holds_added"] == ["pool2"] and res["reserve"]["slots"] == na.DAILY_CAP
    assert not na.MAILBOX_HOLDS_PATH.exists() and not na.PRIMARY_RESERVE_PATH.exists() and not fls.run_state_path().exists()


def test_pacing_status_reports_every_mailbox_by_local_part_with_the_enforcement_gap(env):
    na, fls = env.na, env.fls
    _seed_sends(na, EVENING)
    rows = {r["account"]: r for r in fls.pacing_status(EVENING)}
    assert set(rows) == {"primary", "pool1", "pool2", "pool3", "pool4"}
    assert all("@" not in str(r["mailbox"]) for r in rows.values())
    assert rows["pool2"]["mode"] == "reply_only" and rows["pool2"]["hard_bounces_7d"] == 1 and rows["pool2"]["hard_bounce_rate_7d"] == 0.05
    assert rows["pool2"]["enforced"] is False
    assert rows["pool4"]["desired_cap"] == 18 and rows["pool4"]["sender_cap"] == 20 and rows["pool4"]["enforced"] is False
    assert "na.account_cap" in rows["pool4"]["note"]
    assert rows["pool3"]["mode"] == "cold" and rows["pool3"]["desired_cap"] == 12
    assert rows["primary"]["mode"] == "reserved" and rows["primary"]["enforced"] is False
    fls.apply_pacing(EVENING)
    after = {r["account"]: r for r in fls.pacing_status(EVENING)}
    assert after["primary"]["enforced"] is True and after["pool2"]["enforced"] is True
    assert fls.desired_policy("pool5", rate=0.0, life_day=1, clean_day=None)["daily"] == 3
    assert fls.desired_policy("pool5", rate=0.0, life_day=14, clean_day=None)["daily"] == 30
    assert fls.desired_policy("pool3", rate=0.0, life_day=30, clean_day=7)["daily"] == 18


def test_the_ramps_and_the_plan_drive_the_desired_caps(env):
    fls = env.fls
    assert [fls.recovery_cap(d, 12, 18) for d in range(1, 9)] == [12, 12, 12, 15, 15, 15, 18, 18]
    assert [fls.warmup_cap(d, [3, 5, 10, 15, 20, 30], 14) for d in range(1, 16)] == [3, 3, 3, 5, 5, 10, 10, 15, 15, 15, 20, 20, 30, 30, 30]
    plan = fls.normalize_policy({"pacing": {"primary": 25, "pool1": "reserved", "pool2": {"reply_only_until_bounce_below": 0.05, "then": 6, "ramp_to": 10},
                                            "pool5_plus_ramp": [1, 2], "pool5_plus_ramp_days": 4}})["pacing"]
    want = {aid: fls.desired_policy(aid, rate=0.04, life_day=3, clean_day=1, plan=plan) for aid in ("primary", "pool1", "pool2", "pool3", "pool7")}
    assert want["primary"]["mode"] == "cold" and want["primary"]["daily"] == 25
    assert want["pool1"]["mode"] == "reserved" and want["pool1"]["daily"] == 0
    assert want["pool2"]["mode"] == "cold" and want["pool2"]["daily"] == 6                      # 4% is under this plan's 5% line
    assert fls.desired_policy("pool2", rate=0.05, life_day=3, clean_day=None, plan=plan)["mode"] == "reply_only"
    assert want["pool3"]["daily"] is None                                                       # a mailbox the plan does not name: no rule
    assert want["pool7"]["daily"] == 2


def test_a_dry_pacing_run_takes_no_lock(env):
    na, fls = env.na, env.fls
    _seed_sends(na, EVENING)
    before = sorted(p.name for p in env.drops.iterdir())
    fls.apply_pacing(EVENING, dry=True)
    assert sorted(p.name for p in env.drops.iterdir()) == before and not fls.state_dir().exists()


def test_apply_pacing_lifts_only_its_own_hold_when_the_plan_no_longer_makes_a_mailbox_reply_only(env, monkeypatch):
    na, fls = env.na, env.fls
    _seed_sends(na, EVENING)
    plan_policy = fls.normalize_policy({"pacing": {"pool1": 18, "pool2": 12, "pool3": 12, "pool4": 18}})          # the primary not reserved
    monkeypatch.setattr(fls, "policy", lambda: plan_policy)
    na.atomic_write_json(na.MAILBOX_HOLDS_PATH, {"pool2": "auto-pacing reply-only: earlier", "pool3": "operator: hand replies only"})
    res = fls.apply_pacing(EVENING)
    assert res["holds_removed"] == ["pool2"] and res["holds_added"] == []
    assert json.loads(na.MAILBOX_HOLDS_PATH.read_text()) == {"pool3": "operator: hand replies only"}
    assert res["reserve"] is None and "does not reserve" in res["reserve_kept"] and not na.PRIMARY_RESERVE_PATH.exists()


# =============================================================================================================================
# after-repair value from sold comps
# =============================================================================================================================
RENO = "Fully renovated with a new kitchen and baths."
PLAIN = "Three bedroom brick home with a detached garage."


def sold_row(n, ppsf=150.0, *, sqft=1200, miles=0.2, desc=RENO, sold=None, ptype="single_family", mls="TESTMLS", zip_="45205",
             state="OH", year=1950, price=None, **over):
    """A normalized homeharvest sold row on an invented street, `miles` due north of LAT0 / LON0, sold `n` days after Oct 1 (one price
    and date on two addresses is a package deed, so every row gets its own date)."""
    day = sold or (TODAY.replace(month=10, day=1) + timedelta(days=n)).isoformat()
    row = {"address": f"{n} Comp Ave", "city": "Cincinnati", "state": state, "zip": zip_, "lat": LAT0 + miles / MI_PER_DEG, "lon": LON0,
           "property_type": ptype, "sqft": sqft, "year_built": year, "sold_price": price if price is not None else round(ppsf * (sqft or 1)),
           "sold_date": day, "description": desc, "mls": mls, "property_id": f"S-{n}", "raw": {}}
    row.update(over)
    return row


def reno3(ppsf=150.0, *, start=1, **kw):
    """Three renovated resales at `ppsf` (1,200 sq ft each by default: $180,000 at $150)."""
    return [sold_row(start + i, ppsf, **kw) for i in range(3)]


def subject(**over):
    s = {"sqft": 1200, "units": 1, "lat": LAT0, "lon": LON0, "ask": 100_000, "street": "123 Example St", "zip": "45205", "state": "OH",
         "year_built": 1950, "property_id": "P-123"}
    s.update(over)
    return s


def _sold_stub(monkeypatch, fls, by_zip, calls):
    """Replace the sold pull: each call is recorded (zip, days, limit) and answered from `by_zip`."""
    def fetch(z, days, limit):
        calls.append((z, days, limit))
        return [dict(r) for r in by_zip.get(z, [])]
    monkeypatch.setattr(fls, "_fetch_sold", fetch)


class FakeSold:
    """Stands in for SoldComps in _underwrite: value() is comps_arv over fixed rows, and every call is recorded."""

    def __init__(self, rows):
        self.rows, self.calls = rows, []

    def value(self, subj, market, *, today):
        from engine import free_lead_sourcing as fls
        self.calls.append(dict(subj))
        return fls.comps_arv(subj, self.rows, today=today)


def _markets(fls):
    return fls.normalize_policy({})["markets"]


def test_finished_wording_reads_only_work_already_done(env):
    fls = env.fls
    assert fls.finished_wording("Fully renovated with a new kitchen.") == "renovation words"
    assert fls.finished_wording("Move-in ready three bedroom.") == "retail wording"
    for text in ("Ready for a total renovation.",                       # work still to do
                 "This home is not move-in ready.",                     # negated
                 "It hasn't been fully updated in years.",
                 "Could be move-in ready with some paint.",             # hypothetical
                 "Almost turnkey.",
                 "Fully renovated kitchen. Sold as-is.",                # a distress word anywhere cancels it
                 "Fully renovated, perfect for investors.",
                 "Recently updated after fire damage.",
                 "Fully renovated after a fire.", "Smoke-damaged; recently updated.",
                 "", None):
        assert fls.finished_wording(text) is None, text
    assert fls.finished_wording("Fully renovated, with a fire pit out back.") == "renovation words"            # a bare "fire" is no damage
    assert fls.finished_wording("Not only is it fully renovated, it has a garage.") == "renovation words"
    assert fls.finished_wording("Needs nothing, fully renovated top to bottom.") == "renovation words"           # never read across a break
    assert fls.finished_wording("Must be seen to be believed. Move-in ready!") == "retail wording"


def test_renovated_evidence_needs_finished_work_and_no_distress_word(env):
    fls = env.fls
    assert fls.renovated_evidence({"description": RENO}) == "renovation words"
    assert fls.renovated_evidence({"description": "Needs a full rehab."}) is None
    assert fls.renovated_evidence({"description": "Fully renovated, sold as-is."}) is None
    assert fls.renovated_evidence({"description": PLAIN}) is None
    flip = {"description": "", "sold_price": 200_000, "sold_date": "2026-10-01",
            "raw": {"property_history": [{"event_name": "Sold", "date": "2026-04-01", "price": 120_000}]}}
    assert fls.renovated_evidence(flip) == "prior sale within 18 months at 80% or less"
    assert fls.renovated_evidence({**flip, "description": "Handyman special."}) is None        # a distress word beats the history


def test_a_listing_reads_retail_only_when_finished_and_free_of_distress_words(env):
    fls = env.fls
    assert fls.subject_reads_retail("Move-in ready, new roof and furnace.")
    assert fls.subject_reads_retail("Beautifully renovated three bedroom.")
    for text in ("This house is not move-in ready.", "Could be turnkey with paint and carpet.", "Fully renovated kitchen, sold as-is.",
                 "Charming brick home.", "", None):
        assert not fls.subject_reads_retail(text), text


def test_screen_comps_keeps_only_clean_nearby_sales_of_the_same_kind(env):
    fls = env.fls
    subj = subject(sqft=2000)
    kw = {"sqft": 2000}
    rows = [sold_row(1, **kw), sold_row(2, miles=0.7, **kw),                                    # the two that stay
            sold_row(3, ptype="condos", **kw),
            sold_row(4, ptype="multi_family", desc="Renovated duplex.", **kw),                 # 2 units: another class
            sold_row(5, state="KY", zip_="41011", **kw),
            sold_row(6, address="123 Example Street", **kw),                                   # the subject's own address, spelled out
            sold_row(7, property_id="P-123", **kw),                                            # the subject's own record
            sold_row(8, price=35_000, **kw), sold_row(9, price=2_600_000, **kw),               # outside $40K-$2.5M
            sold_row(10, sold="2026-05-01", **kw), sold_row(11, sold="2026-12-20", **kw),      # 215 days ago; a future date
            sold_row(12, sqft=None, price=300_000), sold_row(13, sqft=350),                    # no living area / not a house's
            sold_row(14, 900.0, **kw), sold_row(15, 20.0, sqft=2400),                          # over $850 / under $25 per sq ft
            sold_row(16, sqft=2600),                                                            # outside 25% of 2,000 sq ft
            sold_row(17, price=301_000, sold="2026-09-15", **kw),                               # one bulk deed's price on two parcels,
            sold_row(18, price=301_000, sold="2026-09-15", miles=1.5, **kw),                    # one of them outside the mile
            sold_row(19, desc="Vacant lot, the old house was removed.", **kw), sold_row(20, desc="Tear down, value is in the land.", **kw),
            sold_row(21, desc="New construction, never lived in.", **kw), sold_row(22, raw={"flags": {"is_new_construction": True}}, **kw),
            sold_row(23, year=2012, **kw),                                                     # a 2012 build for a 1950 house
            sold_row(24, lat=None, **kw), sold_row(25, miles=1.2, **kw),
            {**sold_row(1, **kw), "property_id": "S-1-dup"}]                                    # the same sale listed twice
    kept, drops = fls.screen_comps(subj, rows, today=TODAY)
    assert [c["address"] for c in kept] == ["1 Comp Ave", "2 Comp Ave"]
    assert drops == {"type": 1, "unit_class": 1, "state": 1, "subject": 2, "price": 2, "sold_date": 2, "no_sqft": 2, "ppsf": 2,
                     "sqft_band": 1, "package_deed": 2, "lot": 2, "new_construction": 3, "no_location": 1, "radius": 1, "duplicate": 1}
    assert kept[0]["renovated"] is True and abs(kept[1]["distance_mi"] - 0.7) < 0.01 and kept[0]["ppsf"] == 150.0


def test_comps_keep_the_unit_class_and_never_value_a_house_off_itself(env):
    fls = env.fls
    singles = [sold_row(1, 140), sold_row(2, 150), sold_row(3, 160)]
    duplexes = [sold_row(10 + i, 300, ptype="multi_family", desc="Fully renovated duplex.") for i in range(4)]
    assert fls.comps_arv(subject(), singles + duplexes, today=TODAY)["arv"] == 180_000.0
    two = fls.comps_arv(subject(units=2, ask=200_000), singles + duplexes, today=TODAY)
    assert two["arv"] == 360_000.0 and two["method"] == "renovated_comps"                        # a 2-unit house: 2-4 unit comps only
    own = [sold_row(4, 170, address="123 Example Street"), sold_row(5, 175, property_id="P-123")]
    assert fls.comps_arv(subject(), singles + own, today=TODAY)["arv"] == 180_000.0               # neither of its own sales counts


def test_renovated_resales_set_the_arv_at_their_median_half_a_mile_first(env):
    fls = env.fls
    near = [sold_row(1, 140, miles=0.2), sold_row(2, 150, miles=0.3), sold_row(3, 160, miles=0.4)]
    far = [sold_row(4, 155, miles=0.8), sold_row(5, 300, miles=0.9), sold_row(6, 310, miles=0.95)]
    plain = [sold_row(20 + i, 100, desc=PLAIN) for i in range(6)]
    res = fls.comps_arv(subject(), near + far + plain, today=TODAY)
    assert (res["arv"], res["method"], res["radius"], res["caps"], res["rate"]) == (180_000.0, "renovated_comps", 0.5, [], 150.0)
    assert [c["address"] for c in res["comps_used"]] == ["1 Comp Ave", "2 Comp Ave", "3 Comp Ave"]
    assert set(res["comps_used"][0]) >= set(fls.NEAREST_COMP_KEYS)
    wide = fls.comps_arv(subject(), near[:2] + far[:1], today=TODAY)                              # two within half a mile: the mile answers
    assert (wide["arv"], wide["radius"]) == (180_000.0, 1.0)
    out = fls.comps_arv(subject(), [sold_row(i + 1, 150, miles=1.2) for i in range(6)], today=TODAY)
    assert out["arv"] is None and out["notes"][0].startswith("no comps value")                   # nothing beyond a mile


def test_needs_work_or_distressed_resales_are_not_renovated_comps(env):
    fls = env.fls
    good = reno3(150)                                                   # the others sell at $120: inside the trim band, so any of them
    not_done = [sold_row(10 + i, 120, desc=d) for i, d in enumerate(("Ready for a total renovation.", "Not move-in ready.",   # taken for
                                                                     "Could be move-in ready with work."))]                  # renovated
    distressed = [sold_row(20 + i, 120, desc="Fully renovated, sold as-is.") for i in range(3)]                             # would move
    investor = [sold_row(30 + i, 120, desc="Fully renovated, great for investors.") for i in range(3)]                      # the median
    for extra in (not_done, distressed, investor):
        res = fls.comps_arv(subject(), good + extra, today=TODAY)
        assert (res["method"], res["arv"]) == ("renovated_comps", 180_000.0), extra[0]["description"]


def test_without_three_renovated_resales_the_70th_percentile_of_five_sales_answers(env):
    fls = env.fls
    rows = [sold_row(i + 1, p, desc=PLAIN) for i, p in enumerate((100, 110, 120, 130, 140))] + [sold_row(8, 150), sold_row(9, 150)]
    res = fls.comps_arv(subject(), rows, today=TODAY)
    assert (res["method"], res["arv"], res["radius"]) == ("sold_comps_p70", 170_000.0, 0.5)       # 142 per sq ft x 1,200, to the $500
    mls5 = [sold_row(i + 1, p, desc=PLAIN) for i, p in enumerate((100, 105, 110, 115, 120))]
    records = [sold_row(i + 10, p, desc=None, mls=None) for i, p in enumerate((130, 135, 140))]
    assert fls.comps_arv(subject(), mls5 + records, today=TODAY)["arv"] == 136_500.0               # five MLS closings: those alone
    assert fls.comps_arv(subject(), mls5[:4] + records, today=TODAY)["arv"] == 157_000.0           # four: every valid sale


def test_too_few_comps_or_no_living_area_is_no_value(env):
    fls = env.fls
    thin = fls.comps_arv(subject(), reno3()[:2] + [sold_row(10, 120, desc=PLAIN), sold_row(11, 125, desc=PLAIN)], today=TODAY)
    assert thin["arv"] is None and thin["method"] is None and "need 3" in thin["notes"][0] and "need 5" in thin["notes"][0]
    for over, why in (({"sqft": None}, "no living area"), ({"sqft": 350}, "under 400 sq ft"), ({"lat": None}, "no map point"),
                      ({"ask": None}, "no ask"), ({"units": 7}, "not a 1-4 unit house")):
        res = fls.comps_arv(subject(**over), reno3(), today=TODAY)
        assert res["arv"] is None and res["notes"][0].startswith("no comps value") and why in res["notes"][0], over


def test_an_outlier_comp_is_trimmed_before_the_median(env):
    fls = env.fls
    rows = [sold_row(1, 150), sold_row(2, 155), sold_row(3, 160), sold_row(4, 400)]
    res = fls.comps_arv(subject(ask=200_000), rows, today=TODAY)
    assert res["arv"] == 186_000.0 and len(res["comps_used"]) == 3                                # $155 x 1,200; the $400 sale is out


def test_the_arv_is_held_to_the_comps_living_area_the_highest_comp_and_two_and_a_half_asks(env):
    fls = env.fls
    big = subject(sqft=1500, ask=200_000)
    area = fls.comps_arv(big, [sold_row(i + 1, 150, sqft=s) for i, s in enumerate((1200, 1210, 1480))], today=TODAY)
    assert area["arv"] == 217_500.0 and area["caps"] == ["living_area"]                            # $150 x 1.2 x 1,210 sq ft, to the $500
    top = fls.comps_arv(big, [sold_row(i + 1, 150, sqft=s) for i, s in enumerate((1200, 1210, 1250))], today=TODAY)
    assert top["arv"] == 187_500.0 and top["caps"] == ["living_area", "highest_comp_price"]
    ask = fls.comps_arv(subject(ask=60_000), reno3(), today=TODAY)
    assert ask["arv"] == 150_000.0 and ask["caps"] == ["ask_multiple"]


def test_a_retail_listing_is_not_viable_retail_and_nothing_is_pulled_for_it(env):
    fls = env.fls
    sold = FakeSold(reno3())
    verdict, uw = fls._underwrite(_cand(description="Move-in ready! New roof, kitchen and baths."), None, sold=sold, today=TODAY)
    assert verdict == "not_viable" and uw["reason"] == "retail" and uw["viable"] is False and uw["arv"] is None
    assert uw["avm_as_is"] == 160_000 and sold.calls == []


def test_a_two_to_four_unit_house_needs_comps_and_nothing_is_pulled_for_it(env):
    fls = env.fls
    sold = FakeSold(reno3(ptype="multi_family", desc="Fully renovated duplex."))
    assert fls._underwrite(_cand(units=2, property_type="multi_family"), None, sold=sold, today=TODAY) == ("needs_comps", None)
    assert sold.calls == []


def test_no_comps_value_needs_comps_even_when_the_listing_estimate_looks_like_a_deal(env):
    fls = env.fls
    sold = FakeSold([])
    assert fls._underwrite(_cand(estimated_value=400_000), {"parcel": {"market_value": 400_000}}, sold=sold, today=TODAY) == ("needs_comps", None)
    assert len(sold.calls) == 1
    for over in ({"sqft": None}, {"sqft": 350}, {"lat": None, "lon": None}):       # no living area / no house's area / no map point: nothing asked
        sold = FakeSold(reno3())
        assert fls._underwrite(_cand(**over), {"parcel": {}}, sold=sold, today=TODAY) == ("needs_comps", None) and sold.calls == []
    assert fls._underwrite(_cand(), None, sold=None, today=TODAY) == ("needs_comps", None)


def test_a_fixer_the_estimate_calls_dead_is_viable_on_its_renovated_comps(env):
    fls = env.fls
    from engine import offer_math as om
    c = _cand(ask=100_000, estimated_value=150_000)
    rows = [sold_row(1, 183.0), sold_row(2, 190.0), sold_row(3, 200.0)]                           # $190 x 1,200 sq ft = $228,000
    rehab = fls.estimate_rehab(1200, c["description"])["rehab"]
    assert om.dec2026_dual_exit(arv=150_000.0, rehab=float(rehab), ask=100_000.0, state="OH", county="Hamilton", units=1,
                                beds=3)["viable"] is False                                         # the old as-is basis: no deal
    verdict, uw = fls._underwrite(c, {"parcel": {}, "flood": {"status": "clear"}}, sold=FakeSold(rows), today=TODAY)
    assert verdict == "ok" and uw["viable"] is True and uw["arv"] == 228_000.0 and uw["arv_source"] == "renovated_comps"
    assert uw["avm_as_is"] == 150_000 and uw["arv_comps_count"] == 3 and uw["arv_radius_mi"] == 0.5 and uw["rehab"] == rehab
    assert [tuple(x) for x in uw["arv_nearest_comps"]] == [fls.NEAREST_COMP_KEYS] * 3
    assert [x["address"] for x in uw["arv_nearest_comps"]] == ["1 Comp Ave", "2 Comp Ave", "3 Comp Ave"]


def test_the_county_record_and_the_census_point_stand_in_for_what_the_listing_lacks(env):
    fls = env.fls
    sold = FakeSold(reno3())
    pdata = {"parcel": {"sqft": 1200}, "geo": {"lat": LAT0, "lon": LON0}, "flood": {"status": "clear"}}
    verdict, uw = fls._underwrite(_cand(lat=None, lon=None, sqft=None), pdata, sold=sold, today=TODAY)
    assert verdict in ("ok", "not_viable") and uw["arv"] == 180_000.0 and uw["arv_source"] == "renovated_comps"
    assert (sold.calls[0]["lat"], sold.calls[0]["lon"], sold.calls[0]["sqft"]) == (LAT0, LON0, 1200)


def test_one_sold_pull_per_zip_serves_every_house_there_and_the_cache_spares_the_next_runs(env, monkeypatch):
    fls = env.fls
    calls: list = []
    _sold_stub(monkeypatch, fls, {"45205": reno3()}, calls)
    run1 = fls.SoldComps(NOON, markets=_markets(fls))
    a = run1.value(subject(), "cincinnati", today=TODAY)
    b = run1.value(subject(street="456 Sample Ave", property_id="P-456"), "cincinnati", today=TODAY)
    assert a["arv"] == b["arv"] == 180_000.0 and calls == [("45205", 180, fls.SOLD_PULL_LIMIT)] and run1.pulls == 1
    assert fls.SOLD_PULL_LIMIT > fls.PER_ZIP_LIMIT                                              # sold pulls are no longer cut at 200 rows
    run2 = fls.SoldComps(NOON + timedelta(days=2), markets=_markets(fls))
    assert run2.value(subject(), "cincinnati", today=TODAY)["arv"] == 180_000.0
    assert (len(calls), run2.pulls, run2.cache_hits) == (1, 0, 1)
    run3 = fls.SoldComps(NOON + timedelta(days=3, hours=1), markets=_markets(fls))
    run3.value(subject(), "cincinnati", today=TODAY)
    assert (len(calls), run3.pulls) == (2, 1)                                                   # past the 3-day window: pulled again
    cached = fls._cached(fls.SOLD_CACHE_KEY + "45205", NOON + timedelta(days=4))
    assert len(cached) == 3 and all({"evidence", "lot", "new_build"} <= set(r) for r in cached)
    assert "description" not in json.dumps(cached) and RENO not in json.dumps(cached) and _mode(fls.ledger_path()) == 0o600


def test_a_failed_sold_pull_is_not_asked_again_in_the_same_run(env, monkeypatch):
    fls = env.fls
    asked = []

    def down(z, days, limit):
        asked.append(z)
        raise RuntimeError("network down")
    monkeypatch.setattr(fls, "_fetch_sold", down)
    sc = fls.SoldComps(NOON, markets=_markets(fls))
    assert sc.value(subject(), "cincinnati", today=TODAY)["arv"] is None
    assert sc.value(subject(street="456 Sample Ave", property_id="P-456"), "cincinnati", today=TODAY)["arv"] is None
    assert asked == ["45205"] and sc.pulls == 1 and not fls.provider_blocked()


def test_a_neighbouring_zip_is_pulled_only_for_a_thin_house_nearest_first_and_never_past_the_caps(env, monkeypatch):
    fls = env.fls
    nb = {"45211": [sold_row(20 + i, 150, zip_="45211", miles=0.6) for i in range(3)],      # three renovated sales 0.6 mi off
          "45214": [sold_row(30, 150, zip_="45214", miles=0.5)], "45216": [sold_row(31, 150, zip_="45216", miles=0.5)],
          "45217": [sold_row(32, 150, zip_="45217", miles=0.5)], "45223": reno3(zip_="45223", miles=0.4)}

    def points(sc, *pairs):
        sc.note_points([{"zip": z, "lat": LAT0 + mi / MI_PER_DEG, "lon": LON0} for z, mi in pairs])

    calls: list = []
    _sold_stub(monkeypatch, fls, {"45205": reno3(), **nb}, calls)
    sc = fls.SoldComps(NOON, dry=True, markets=_markets(fls))
    points(sc, ("45211", 0.8))
    assert sc.value(subject(), "cincinnati", today=TODAY)["arv"] == 180_000.0
    assert [c[0] for c in calls] == ["45205"] and sc.neighbor_pulls == 0                         # its own ZIP answered: no neighbour

    calls.clear()
    _sold_stub(monkeypatch, fls, {"45205": [], **nb}, calls)
    sc = fls.SoldComps(NOON, dry=True, markets=_markets(fls))
    points(sc, ("45211", 0.8), ("45223", 5.0))
    res = sc.value(subject(), "cincinnati", today=TODAY)
    assert res["arv"] == 180_000.0 and res["radius"] == 1.0 and [c[0] for c in calls] == ["45205", "45211"]
    assert (sc.pulls, sc.neighbor_pulls) == (2, 1) and "45211" in res["notes"][-1]

    calls.clear()                                                                               # the only other listing is 5 mi off: that
    sc = fls.SoldComps(NOON, dry=True, markets=_markets(fls))                                    # ZIP holds no comp within the mile
    points(sc, ("45223", 5.0))
    assert sc.value(subject(), "cincinnati", today=TODAY)["arv"] is None and [c[0] for c in calls] == ["45205"]

    calls.clear()                                                                               # thin everywhere near: 2 neighbours a house,
    sc = fls.SoldComps(NOON, dry=True, markets=_markets(fls))                                    # nearest first; 5 mi off: never
    points(sc, ("45214", 0.9), ("45216", 0.7), ("45217", 1.1), ("45223", 5.0))
    assert sc.value(subject(), "cincinnati", today=TODAY)["arv"] is None
    assert [c[0] for c in calls] == ["45205", "45216", "45214"] and sc.neighbor_pulls == 2

    calls.clear()
    monkeypatch.setattr(fls, "NEIGHBOR_PULLS_PER_RUN", 1)
    sc = fls.SoldComps(NOON, dry=True, markets=_markets(fls))
    points(sc, ("45214", 0.9), ("45216", 0.7))
    sc.value(subject(), "cincinnati", today=TODAY)
    assert [c[0] for c in calls] == ["45205", "45216"] and sc.skipped == {"neighbor_cap": 1}

    calls.clear()
    monkeypatch.setattr(fls, "SOLD_PULLS_PER_RUN", 1)
    sc = fls.SoldComps(NOON, dry=True, markets=_markets(fls))
    sc.value(subject(), "cincinnati", today=TODAY)
    assert sc.value(subject(zip="45211", street="456 Sample Ave"), "cincinnati", today=TODAY)["arv"] is None
    assert [c[0] for c in calls] == ["45205"] and sc.skipped == {"cap": 1}


def test_robots_a_paused_provider_and_the_deadline_mean_no_sold_pull(env, monkeypatch):
    fls = env.fls
    from engine import homeharvest_provider as hh
    monkeypatch.setattr(hh, "_block", {"until": 0.0, "reason": None})
    calls: list = []
    _sold_stub(monkeypatch, fls, {"45205": reno3()}, calls)
    late = fls.SoldComps(NOON, dry=True, deadline=time.monotonic() - 1, markets=_markets(fls))
    assert late.value(subject(), "cincinnati", today=TODAY)["arv"] is None and late.skipped == {"deadline": 1}
    fls._update_run_state(lambda doc: doc.update(provider_block={"until": "2099-01-01T00:00:00Z", "reason": "refused:ProviderBlocked"}))
    paused = fls.SoldComps(NOON, dry=True, markets=_markets(fls))
    assert paused.value(subject(), "cincinnati", today=TODAY)["arv"] is None and paused.skipped == {"provider": 1}
    fls._update_run_state(lambda doc: doc.pop("provider_block"))
    monkeypatch.setattr(hh, "_block", {"until": 0.0, "reason": None})
    fls.reset_run_state()
    monkeypatch.setattr(fls, "_realtor_robots", lambda: (False, "robots.txt does not allow the search path"))
    sc = fls.SoldComps(NOON, dry=True, markets=_markets(fls))
    assert sc.value(subject(), "cincinnati", today=TODAY)["arv"] is None and sc.skipped == {"robots": 1}
    assert calls == [] and fls.provider_blocked().startswith("robots")


def test_a_refusal_on_a_sold_pull_is_remembered_and_stops_every_later_pull(env, monkeypatch):
    fls = env.fls
    from engine import homeharvest_provider as hh
    monkeypatch.setattr(hh, "_block", {"until": 0.0, "reason": None})
    asked = []

    def refuse(z, days, limit):
        asked.append(z)
        raise hh.ProviderBlocked("403 refused")
    monkeypatch.setattr(fls, "_fetch_sold", refuse)
    sc = fls.SoldComps(NOON, dry=True, markets=_markets(fls))
    assert sc.value(subject(), "cincinnati", today=TODAY)["arv"] is None
    assert sc.value(subject(zip="45211", street="456 Sample Ave"), "cincinnati", today=TODAY)["arv"] is None
    assert asked == ["45205"] and fls.provider_blocked() and sc.skipped == {"provider": 1}
    assert json.loads(fls.run_state_path().read_text())["provider_block"]["reason"] == "refused:ProviderBlocked"   # even in a dry run


def test_a_dry_run_reads_the_sold_cache_but_never_writes_it(env, monkeypatch):
    fls = env.fls
    calls: list = []
    _sold_stub(monkeypatch, fls, {"45205": reno3()}, calls)
    dry = fls.SoldComps(NOON, dry=True, markets=_markets(fls))
    assert dry.value(subject(), "cincinnati", today=TODAY)["arv"] == 180_000.0 and dry.pulls == 1 and not fls.ledger_path().exists()
    fls.SoldComps(NOON, markets=_markets(fls)).value(subject(), "cincinnati", today=TODAY)       # a live run keeps its pull
    again = fls.SoldComps(NOON, dry=True, markets=_markets(fls))
    assert again.value(subject(), "cincinnati", today=TODAY)["arv"] == 180_000.0
    assert (len(calls), again.pulls, again.cache_hits) == (2, 0, 1)


def _hh_raw(n, price=180_000, sqft=1200):
    """A raw Realtor.com sold result, only the fields homeharvest_provider._normalize reads, on an invented street."""
    return {"property_id": f"R-{n}", "location": {"address": {"line": f"{n} Comp Ave", "city": "Cincinnati", "state_code": "OH",
                                                              "postal_code": "45205", "coordinate": {"lat": LAT0, "lon": LON0}}},
            "description": {"type": "single_family", "sqft": sqft, "beds": 3, "baths_full": 1, "year_built": 1950, "text": RENO},
            "last_sold_price": price, "last_sold_date": "2026-10-01", "source": {"id": "TESTMLS"}, "flags": {}}


def test_a_refusal_inside_a_page_warning_is_a_refusal_and_a_cut_short_pull_is_never_cached(env, monkeypatch):
    """homeharvest keeps the pages it has and only warns when a later page fails (a 403 included): the sold pull reads those warnings."""
    fls = env.fls
    from engine import homeharvest_provider as hh
    monkeypatch.setattr(hh, "_block", {"until": 0.0, "reason": None})
    monkeypatch.setattr(fls, "_fetch_sold", env.real_fetch_sold)              # the real pull, over a fake homeharvest
    err: dict = {"kind": "AuthenticationError"}
    asked: list = []

    def scrape(**kw):
        asked.append(kw)
        if err["kind"]:
            warnings.warn(f"HomeHarvest stopped early: 1 of 2 result pages could not be fetched ({err['kind']}: boom). "
                          "Returning the 1 properties fetched so far.")
        return [_hh_raw(1), _hh_raw(2, price=186_000), _hh_raw(3, price=192_000)]
    monkeypatch.setattr(hh, "_scrape", scrape)
    with pytest.raises(hh.ProviderBlocked):
        fls._fetch_sold("45205", 180, fls.SOLD_PULL_LIMIT)
    assert hh.blocked() and asked[0]["listing_type"] == "sold" and asked[0]["past_days"] == 180
    assert asked[0]["limit"] == fls.SOLD_PAGE and "offset" not in asked[0]          # the first page: the call this module always made
    monkeypatch.setattr(hh, "_block", {"until": 0.0, "reason": None})
    err["kind"] = "NetworkError"
    with pytest.raises(fls.SoldPullIncomplete) as cut:
        fls._fetch_sold("45205", 180, fls.SOLD_PULL_LIMIT)
    assert [r["address"] for r in cut.value.rows] == ["1 Comp Ave", "2 Comp Ave", "3 Comp Ave"] and not hh.blocked()
    assert (cut.value.kind, cut.value.rate_limited) == ("StoppedEarly", False)
    sc = fls.SoldComps(NOON, markets=_markets(fls))
    assert sc.value(subject(), "cincinnati", today=TODAY)["arv"] == 186_000.0 and sc.incomplete == 1    # used this run ...
    assert fls._cached(fls.SOLD_CACHE_KEY + "45205", NOON) is None                                  # ... never kept as the ZIP's pull
    err["kind"] = None
    whole = fls.SoldComps(NOON, markets=_markets(fls))
    assert whole.value(subject(), "cincinnati", today=TODAY)["arv"] == 186_000.0
    assert len(fls._cached(fls.SOLD_CACHE_KEY + "45205", NOON)) == 3 and not fls.provider_blocked()
    err["kind"] = "RateLimitError"                      # a 429 named in the warning: the rows serve this run, then nothing more is asked
    with pytest.raises(fls.SoldPullIncomplete) as limited:
        fls._fetch_sold("45205", 180, fls.SOLD_PULL_LIMIT)
    assert (limited.value.kind, limited.value.rate_limited) == ("RateLimitError", True) and not hh.blocked()
    late = fls.SoldComps(NOON + timedelta(days=4), markets=_markets(fls))                          # past the 3-day cache: pulled again
    assert late.value(subject(), "cincinnati", today=TODAY)["arv"] == 186_000.0 and late.incomplete_kinds == {"RateLimitError": 1}
    assert fls.provider_stop_code(fls.provider_blocked()) == "rate_limited" and "provider_block" not in fls._run_state()


def test_a_sold_pull_asks_one_throttled_page_per_call_up_to_the_lifted_limit(env, monkeypatch):
    """One 200-row page per homeharvest_provider._scrape call (its throttle and 403 check on every request), never past the limit."""
    fls = env.fls
    from engine import homeharvest_provider as hh
    monkeypatch.setattr(hh, "_block", {"until": 0.0, "reason": None})
    monkeypatch.setattr(fls, "_fetch_sold", env.real_fetch_sold)
    asked: list = []
    total = {"n": 250}

    def scrape(**kw):
        start = kw.get("offset", 0)
        asked.append((kw.get("offset"), kw["limit"]))
        return [_hh_raw(i, price=100_000 + i) for i in range(start, min(start + kw["limit"], total["n"]))]
    monkeypatch.setattr(hh, "_scrape", scrape)
    assert len(fls._fetch_sold("45205", 180, fls.SOLD_PULL_LIMIT)) == 250 and asked == [(None, 200), (200, 200)]   # a short page ends it
    asked.clear()
    total["n"] = 1000
    assert len(fls._fetch_sold("45205", 180, fls.SOLD_PULL_LIMIT)) == 600 and asked == [(None, 200), (200, 200), (400, 200)]
    asked.clear()
    assert len(fls._fetch_sold("45205", 180, fls.PER_ZIP_LIMIT)) == 200 and asked == [(None, 200)]     # the flips registry: one page

    def later(exc):
        def fail(**kw):
            if kw.get("offset") == 200:
                raise exc
            return scrape(**kw)
        return fail
    monkeypatch.setattr(hh, "_scrape", later(hh.ProviderError("NetworkError: connection reset")))
    with pytest.raises(fls.SoldPullIncomplete) as cut:                                                  # what arrived, never cached
        fls._fetch_sold("45205", 180, fls.SOLD_PULL_LIMIT)
    assert len(cut.value.rows) == 200
    monkeypatch.setattr(hh, "_scrape", later(hh.ProviderBlocked("403 refused")))
    with pytest.raises(hh.ProviderBlocked):                                                             # a refusal on any page
        fls._fetch_sold("45205", 180, fls.SOLD_PULL_LIMIT)
    monkeypatch.setattr(hh, "_scrape", lambda **kw: (_ for _ in ()).throw(hh.ProviderError("NetworkError: down")))
    with pytest.raises(hh.ProviderError):                                                               # nothing arrived: a failed pull
        fls._fetch_sold("45205", 180, fls.SOLD_PULL_LIMIT)


def test_a_refill_prices_from_renovated_comps_appends_the_fixer_and_spends_nothing_on_a_retail_house(env, monkeypatch):
    na, fls = env.na, env.fls
    na.GATE_REQUIRE_VERIFIED = True
    fixer = _cand(ask=100_000, estimated_value=150_000)                                            # the estimate alone: no deal
    retail = _cand(street="456 Sample Ave", agent_email="two@example-realty.com", listing_id="L2", description="Move-in ready, new everything.")
    duplex = _cand(street="789 Test Rd", agent_email="three@example-realty.com", listing_id="L3", units=2, property_type="multi_family",
                   description="Up and down duplex, needs work.")
    monkeypatch.setattr(fls, "pull_listings", lambda key, **kw: [dict(c) for c in (fixer, retail, duplex)] if key == "cincinnati" else [])
    enriched: list = []
    monkeypatch.setattr(fls, "_enrich", lambda record, budget: enriched.append(record["street"]) or {
        "parcel": {"owner_kind": "individual"}, "block_reason": None, "flood": {"status": "clear"}})
    monkeypatch.setattr(fls, "_pilot_block", lambda **kw: None)
    monkeypatch.setattr(fls, "verify_email", lambda e: fls.SAFE)
    calls: list = []
    _sold_stub(monkeypatch, fls, {"45205": [sold_row(1, 183.0), sold_row(2, 190.0), sold_row(3, 200.0)]}, calls)
    counts = fls.refill(NOON, live=False)
    assert (counts["appended"], counts["retail"], counts["needs_comps"], counts["not_viable"], counts["arv_comps"]) == (1, 1, 1, 0, 1), counts
    assert (counts["sold_pulls"], counts["sold_neighbor_pulls"], counts["sold_cache_hits"]) == (1, 0, 0) and len(calls) == 1
    assert enriched == ["123 Example St", "789 Test Rd"]                                         # the retail house cost no lookup
    [item] = na.load_queue()
    assert item["street"] == "123 Example St" and not {"arv_verified", "comps", "operator_verified", "arv"} & set(item)
    uw = item["underwriting"]
    assert uw["arv_source"] == "renovated_comps" and uw["arv"] == 228_000.0 and uw["avm_as_is"] == 150_000 and len(uw["arv_nearest_comps"]) == 3
    assert na.refusal(item, na.Context.build(na.load_state(), na.SentIndex(), check_dns=False), NOON) is None
    line = fls._flat(counts, None)
    assert "retail=1" in line and "sold_pulls=1" in line and "arv_comps=1" in line and "@" not in line


def test_the_refill_tells_the_comps_where_its_listings_sit(env, monkeypatch):
    """A house its own ZIP leaves thin borrows a neighbouring ZIP only because the refill reported where its listings sit."""
    fls = env.fls
    thin = _cand()                                                                                 # 45205: no sold rows at all
    other = _cand(street="456 Sample Ave", agent_email="two@example-realty.com", listing_id="L2", zip="45211", lat=LAT0 + 0.8 / MI_PER_DEG)
    _mock_sources(env, monkeypatch, [thin, other])
    calls: list = []
    _sold_stub(monkeypatch, fls, {"45205": [], "45211": [sold_row(20 + i, 150, zip_="45211", miles=0.6) for i in range(3)]}, calls)
    counts = fls.refill(NOON, live=False, dry=True)
    assert (counts["needs_comps"], counts["arv_comps"], counts["sold_neighbor_pulls"], counts["sold_pulls"]) == (0, 2, 1, 2), counts
    assert [c[0] for c in calls] == ["45205", "45211"]


# the 2026-12-02 review of the comps ARV: each test below failed on the code it was written against
MULTI_WORDS = ["Side-by-side double, each side 2 bed 1 bath, both sides rented.", "Multi-family up/down, each unit has its own furnace. Sold as-is.",
               "Up and down units with separate entrances, needs work.", "Two separate living units, live in one and rent the other, needs TLC.",
               "2 flat, upper unit vacant, sold as-is.", "Great double near campus, both sides leased."]
ONE_UNIT_WORDS = ["Three bedroom brick home with a double garage and two family rooms.", "New AC unit and both AC units serviced.",
                  "Double vanity in the primary bath, double oven.", "Storage unit in the basement.", "Half double in a quiet block, 2 bed 1 bath.",
                  "Double-hung windows, a double corner lot and a double-sized yard.", "Hardwoods up and down, original trim.",
                  "A single-family home on a lot zoned multi-family.", "Side-by-side refrigerator; two flat screen TVs convey."]


def test_a_double_or_a_two_flat_typed_single_family_is_two_units_and_never_priced_off_houses(env):
    fls = env.fls
    for text in MULTI_WORDS:
        assert fls.units_of({"property_type": "single_family", "description": text}) == 2, text
    for text in ONE_UNIT_WORDS:
        assert fls.units_of({"property_type": "single_family", "description": text}) == 1, text
    houses = [sold_row(i + 1, 150, sqft=2400) for i in range(3)]                                  # three 2,400 sq ft houses: $360,000
    for text in MULTI_WORDS:
        sold = FakeSold(houses)
        c = _cand(description=text, units=fls.units_of({"property_type": "single_family", "description": text}), sqft=2400, ask=200_000)
        assert fls._underwrite(c, {"parcel": {}, "flood": {"status": "clear"}}, sold=sold, today=TODAY) == ("needs_comps", None), text
        assert fls._underwrite({**c, "units": 1}, {"parcel": {}}, sold=sold, today=TODAY) == ("needs_comps", None), text   # the words win
        assert sold.calls == [], text
    for parcel in ({"class_code": "520"}, {"class_code": "530"}, {"class_code": 521}, {"class_code": "401"},
                   {"land_use": "TWO-FAMILY DWLG"}, {"land_use": "Res 2 fam dwelling platted lot"}):           # the county's own record
        sold = FakeSold(houses)
        assert fls._underwrite(_cand(sqft=2400, ask=200_000), {"parcel": parcel}, sold=sold, today=TODAY) == ("needs_comps", None), parcel
        assert sold.calls == []
    verdict, uw = fls._underwrite(_cand(sqft=2400, ask=200_000), {"parcel": {"class_code": "510", "land_use": "ONE-FAMILY DWLG"},
                                                                  "flood": {"status": "clear"}}, sold=FakeSold(houses), today=TODAY)
    assert verdict in ("ok", "not_viable") and uw["arv"] == 360_000.0                           # a one-family record is priced as before
    double = sold_row(9, 150, sqft=2400, desc="Side-by-side double, both sides rented, fully renovated.")
    assert fls._slim_sold(double)["units"] == 2                                                  # nor is a double sale a house's comp
    kept, drops = fls.screen_comps(subject(sqft=2400), houses + [double], today=TODAY)
    assert len(kept) == 3 and drops == {"unit_class": 1}


def test_a_mislabelled_duplex_in_a_refill_needs_comps_and_is_never_appended(env, monkeypatch):
    na, fls = env.na, env.fls
    na.GATE_REQUIRE_VERIFIED = True
    desc = "Up and down units with separate entrances and separate furnaces, sold as-is, needs work."
    duplex = _cand(street="789 Test Rd", listing_id="L3", sqft=2400, ask=120_000, description=desc,
                   units=fls.units_of({"property_type": "single_family", "description": desc}))
    monkeypatch.setattr(fls, "pull_listings", lambda key, **kw: [dict(duplex)] if key == "cincinnati" else [])
    monkeypatch.setattr(fls, "_enrich", lambda record, budget: {"parcel": {"owner_kind": "individual"}, "block_reason": None,
                                                                "flood": {"status": "clear"}})
    monkeypatch.setattr(fls, "_pilot_block", lambda **kw: None)
    monkeypatch.setattr(fls, "verify_email", lambda e: fls.SAFE)
    calls: list = []
    _sold_stub(monkeypatch, fls, {"45205": [sold_row(i + 1, 150.0, sqft=2400) for i in range(3)]}, calls)
    counts = fls.refill(NOON, live=False)
    assert (counts["appended"], counts["needs_comps"], counts["arv_comps"]) == (0, 1, 0) and calls == [] and na.load_queue() == []


def test_rows_cached_under_the_old_reading_are_never_reused(env, monkeypatch):
    """The cache key carries the reader's version: rows a pre-review run cached (a double read as one house, a fixer read as renovated) are
    never served to a later run, which pulls the ZIP again."""
    fls = env.fls
    stale = [dict(fls._slim_sold(sold_row(i + 1, 300, desc="Side-by-side double, both sides rented, fully renovated.")), units=1)
             for i in range(3)]
    fls._store("sold:v2:45205", stale, NOON)
    calls: list = []
    _sold_stub(monkeypatch, fls, {"45205": reno3()}, calls)
    sc = fls.SoldComps(NOON, markets=_markets(fls))
    assert sc.value(subject(), "cincinnati", today=TODAY)["arv"] == 180_000.0 and (len(calls), sc.cache_hits) == (1, 0)


def test_renovated_resales_a_mile_off_never_value_a_pocket_that_sold_lower(env):
    fls = env.fls
    day = lambda i: (TODAY - timedelta(days=10 + i)).isoformat()                                 # noqa: E731
    local = [sold_row(i + 1, p, desc=PLAIN, miles=0.1 + 0.015 * i, sold=day(i)) for i, p in enumerate(range(50, 100, 2))]   # 25 sales,
    far = [sold_row(100 + i, 220, miles=0.9, sold=day(40 + i)) for i in range(3)]               # $50-98; 3 renovated at $220, 0.9 mi off
    res = fls.comps_arv(subject(ask=70_000), local + far, today=TODAY)
    assert (res["method"], res["radius"], res["arv"], res["caps"]) == ("renovated_comps", 1.0, 117_500.0, ["local_market"])
    verdict, uw = fls._underwrite(_cand(ask=70_000), {"parcel": {}, "flood": {"status": "clear"}}, sold=FakeSold(local + far), today=TODAY)
    assert verdict == "not_viable" and uw["arv"] == 117_500.0 and uw["arv_caps"] == ["local_market"]      # it was "ok" at $175,000
    pocket = [sold_row(200 + i, p, desc=PLAIN, miles=0.3, sold=day(60 + i)) for i, p in enumerate((60, 62, 64, 66, 68, 70))]
    reno_near = [sold_row(210, 150, miles=0.3, sold=day(70)), sold_row(211, 150, miles=0.35, sold=day(71))]
    held = fls.comps_arv(subject(), pocket + reno_near + [sold_row(212, 155, miles=0.8, sold=day(72))], today=TODAY)
    assert (held["radius"], held["arv"], held["caps"]) == (1.0, 180_000.0, [])     # never under the pocket's own renovated resales
    assert fls.comps_arv(subject(), reno3()[:2] + [sold_row(4, 155, miles=0.8)], today=TODAY)["arv"] == 180_000.0   # few local sales: no cap


def test_a_value_the_comps_put_at_two_and_a_half_asks_is_left_to_the_operator(env):
    fls = env.fls
    assert fls.comps_arv(subject(ask=60_000), reno3(), today=TODAY)["caps"] == ["ask_multiple"]      # $180,000 of comps, a $60,000 ask
    sold = FakeSold(reno3())
    assert fls._underwrite(_cand(ask=60_000), {"parcel": {}, "flood": {"status": "clear"}}, sold=sold, today=TODAY) == ("needs_comps", None)
    assert len(sold.calls) == 1


def test_new_builds_stay_out_of_the_renovated_pool_when_a_year_is_missing(env):
    fls = env.fls
    brand_new = "Brand new home! Open floor plan, quartz counters, 2 car garage."
    builds = [sold_row(i + 1, 230, desc=brand_new, year=2025) for i in range(3)]
    olds = [sold_row(10 + i, 150, year=1925) for i in range(3)]
    for subj, rows in ((subject(year_built=1950), builds + olds), (subject(year_built=None), builds + olds),
                       (subject(year_built=1950), [dict(r, year_built=None) for r in builds] + olds)):
        res = fls.comps_arv(subj, rows, today=TODAY)
        assert (res["arv"], res["drops"].get("new_construction")) == (180_000.0, 3), (subj["year_built"], rows[0]["year_built"])
    unworded = [sold_row(20 + i, 230, year=2024) for i in range(3)]                             # no new-build words: the year alone tells
    res = fls.comps_arv(subject(year_built=None), unworded + olds, today=TODAY)
    assert (res["arv"], res["drops"]["new_construction"]) == (180_000.0, 3)
    assert not fls._slim_sold(sold_row(30, desc="Fully renovated, brand new home warranty included."))["new_build"]


def test_failed_cut_short_and_skipped_sold_pulls_are_counted_never_read_as_a_thin_market(env, monkeypatch):
    fls = env.fls
    from engine import homeharvest_provider as hh
    _mock_sources(env, monkeypatch, CANDS)
    monkeypatch.setattr(fls, "_fetch_sold", lambda z, days, limit: (_ for _ in ()).throw(TypeError("'NoneType' object is not subscriptable")))
    counts = fls.refill(NOON, live=False, dry=True)
    assert (counts["needs_comps"], counts["sold_pulls"], counts["sold_failed"], counts["sold_fail_kinds"]) == (3, 1, 1, "TypeError"), counts
    line = fls._flat(counts, None)
    assert "sold_failed=1" in line and "sold_fail_kinds=TypeError" in line and "subscriptable" not in line and "@" not in line
    fls.reset_run_state()
    sc = fls.SoldComps(NOON, dry=True, markets=_markets(fls))
    monkeypatch.setattr(fls, "_fetch_sold", lambda z, days, limit: (_ for _ in ()).throw(
        hh.ProviderError("HTTPStatusError: HTTP 503 from https://www.realtor.com/frontdoor/graphql")))
    assert sc.rows("45205") == [] and sc.failed == {"HTTPStatusError": 1}                         # the kind homeharvest_provider wrapped

    def cut(z, days, limit):
        raise fls.SoldPullIncomplete([dict(r) for r in reno3()], "page 2 of the sold search failed (NetworkError)", kind="NetworkError")
    monkeypatch.setattr(fls, "_fetch_sold", cut)
    assert len(sc.rows("45211")) == 3 and (sc.incomplete, sc.incomplete_kinds) == (1, {"NetworkError": 1})
    fls.reset_run_state()                                       # a homeharvest without `offset`: every page 2 fails before it is asked
    monkeypatch.setattr(hh, "_block", {"until": 0.0, "reason": None})
    monkeypatch.setattr(fls, "_fetch_sold", env.real_fetch_sold)

    def no_offset(**kw):
        if "offset" in kw:
            raise hh.ProviderError("TypeError: scrape_property() got an unexpected keyword argument 'offset'")
        return [_hh_raw(i, price=150_000 + i) for i in range(kw["limit"])]
    monkeypatch.setattr(hh, "_scrape", no_offset)
    sc = fls.SoldComps(NOON, dry=True, markets=_markets(fls))
    assert [len(sc.rows(z)) for z in ("45205", "45211", "45214")] == [200, 200, 200]           # page 1 serves each run, visibly cut
    assert (sc.pulls, sc.incomplete, sc.incomplete_kinds) == (3, 3, {"TypeError": 3}) and not fls.provider_blocked()   # never a stop
    fls.reset_run_state()
    monkeypatch.setattr(fls, "SOLD_PULLS_PER_RUN", 1)
    _sold_stub(monkeypatch, fls, {"45205": reno3()}, [])
    far_zip = [_cand(), _cand(street="456 Sample Ave", zip="45211", agent_email="two@example-realty.com", listing_id="L2")]
    monkeypatch.setattr(fls, "pull_listings", lambda key, **kw: [dict(c) for c in far_zip] if key == "cincinnati" else [])
    counts = fls.refill(NOON, live=False, dry=True)
    assert (counts["sold_pulls"], counts["sold_skipped"], counts["sold_skip_kinds"], counts["sold_failed"]) == (1, 1, "cap", 0), counts
    assert "sold_fail_kinds" not in counts


NOT_DONE = ["Far from move-in ready, but the brick and the roof are solid.", "Nowhere near turnkey. Three bedrooms, full basement.",
            "Anything but move-in ready; priced accordingly.", "This one won't be move-in ready without a new furnace.",
            "It doesn't qualify as turnkey, but the bones are good.", "Could easily be move-in ready with paint and carpet.",
            "This house must be fully renovated.", "Has to be completely remodeled.", "Should be fully updated by the next owner.",
            "Calls for a full renovation.", "Will be move-in ready once the furnace is replaced.",
            "Move-in ready once the new furnace goes in.", "Will be fully renovated by the seller before closing.",
            "Recently updated roof and furnace. The interior is original.", "The roof is new and the furnace was recently updated.",
            "Not move-in ready, but the kitchen was fully renovated in 2010.",
            "Needs paint, carpet and a furnace to be move-in ready.", "Full rehab.", "Full rehab needed.", "Full rehab opportunity!",
            "With a full remodel you could double the value."]
DONE = ["Full rehab completed! New kitchen, baths, roof and furnace.", "Gorgeous full rehab, move-in ready!",
        "Total rehab 2026: new everything, move-in ready.", "Complete rehab with new everything.", "Gut renovated three bedroom, turnkey.",
        "Charming bungalow with a fully renovated kitchen and new baths.", "Spacious colonial with a completely remodeled interior.",
        "Brick home after a full renovation in 2025.", "Don't miss this fully renovated home!", "You will be impressed by this fully renovated home.",
        "This is sure to be your favorite fully renovated home.", "This must be the most move-in ready home on the block.",
        "Won't last long! Fully renovated.", "Needs nothing - fully renovated top to bottom.",      # a dash ends the clause
        "Anything but ordinary - fully renovated top to bottom."]


def test_needs_work_wording_never_reads_finished_and_finished_flip_wording_always_does(env):
    fls = env.fls
    for text in NOT_DONE:
        assert fls.finished_wording(text) is None and not fls.subject_reads_retail(text), text
    for text in DONE:
        assert fls.finished_wording(text) is not None and fls.subject_reads_retail(text), text
    must = [sold_row(10 + i, 90, desc="This house must be fully renovated.") for i in range(4)]
    assert fls.comps_arv(subject(), reno3(175) + must, today=TODAY)["arv"] == 210_000.0          # the fixers no longer drag it to $108,000
    flips = [sold_row(i + 1, 175, desc="Full rehab completed! New kitchen, baths, roof, move-in ready.") for i in range(3)]
    plain = [sold_row(10 + i, p, desc=PLAIN) for i, p in enumerate((60, 70, 80, 90, 100))]
    assert (fls.comps_arv(subject(), flips + plain, today=TODAY)["method"], fls.comps_arv(subject(), flips + plain, today=TODAY)["arv"]) \
        == ("renovated_comps", 210_000.0)                                                          # it was the 70th percentile, $105,500
    resold = {"sold_price": 200_000, "sold_date": "2026-10-01",
              "raw": {"property_history": [{"event_name": "Sold", "date": "2026-04-01", "price": 120_000}]}}
    assert fls.renovated_evidence({**resold, "description": "Needs a full rehab."}) is None     # a wholesale resale's history is no flip
    assert fls.renovated_evidence({**resold, "description": "Ready for a total renovation."}) is None
    assert fls.renovated_evidence({**resold, "description": "Full rehab completed in 2026."}) == "renovation words"


def test_the_mls_closings_alone_answer_only_when_five_survive_the_trim(env):
    fls = env.fls
    day = lambda i: (TODAY - timedelta(days=5 + i)).isoformat()                                  # noqa: E731
    mls = [sold_row(i + 1, p, desc=PLAIN, sold=day(i)) for i, p in enumerate((100, 105, 110, 115, 400))]
    public = [sold_row(20 + i, p, desc=None, mls=None, sold=day(20 + i)) for i, p in enumerate((100, 104, 108, 112, 116, 120))]
    four = fls.comps_arv(subject(), mls[:4] + public, today=TODAY)
    five = fls.comps_arv(subject(), mls + public, today=TODAY)                                     # one more closing, an outlier: it was None
    assert (five["method"], five["arv"], len(five["comps_used"])) == ("sold_comps_p70", 135_000.0, 10) and five["arv"] == four["arv"]


def test_one_houses_round_price_on_the_same_day_miles_away_is_no_package_deed(env):
    fls = env.fls
    day = (TODAY - timedelta(days=20)).isoformat()
    reno = [sold_row(1, 150, sold=(TODAY - timedelta(days=30)).isoformat()), sold_row(2, 155, sold=(TODAY - timedelta(days=31)).isoformat()),
            sold_row(3, price=180_000, sold=day)]
    elsewhere = sold_row(50, price=180_000, sold=day, miles=6.0, zip_="45211", desc=PLAIN)     # an MLS closing 6 mi off: same price, same day
    res = fls.comps_arv(subject(), reno + [elsewhere], today=TODAY)
    assert res["arv"] == 180_000.0 and "package_deed" not in res["drops"]                         # it was None: both read as one deed
    other_day = (TODAY - timedelta(days=21)).isoformat()                                         # a public-record deed's total on two parcels
    deed = [sold_row(60, price=120_000, sold=other_day, mls=None, desc=PLAIN), sold_row(61, price=120_000, sold=other_day, miles=6.0,
                                                                                      zip_="45211", mls=None, desc=PLAIN)]
    assert fls.comps_arv(subject(), reno + deed, today=TODAY)["drops"]["package_deed"] == 2       # is marked wherever its parcels sit


def test_a_429_stops_every_later_request_and_two_failures_in_a_row_stop_them_too(env, monkeypatch):
    fls = env.fls
    from engine import homeharvest_provider as hh
    monkeypatch.setattr(hh, "_block", {"until": 0.0, "reason": None})
    houses = [("45205", "1 Test A St"), ("45211", "1 Test B St"), ("45214", "1 Test C St"), ("45216", "1 Test D St")]
    asked: list = []

    def failing(message):
        def fetch(z, days, limit):
            asked.append(z)
            raise hh.ProviderError(message)
        return fetch
    monkeypatch.setattr(fls, "_fetch_sold", failing("RateLimitError: Rate limited (429 Too Many Requests) after 5 retries."))
    sc = fls.SoldComps(NOON, dry=True, markets=_markets(fls))
    for z, street in houses:
        assert sc.value(subject(zip=z, street=street), "cincinnati", today=TODAY)["arv"] is None
    assert asked == ["45205"] and sc.failed == {"RateLimitError": 1} and sc.skipped == {"provider": 3}
    assert fls.provider_stop_code(fls.provider_blocked()) == "rate_limited" and not hh.blocked() and "provider_block" not in fls._run_state()
    monkeypatch.setattr(fls, "_fetch_for_sale", lambda *a: (_ for _ in ()).throw(AssertionError("no listing pull after a 429")))
    assert fls.pull_listings("columbus") == []
    fls.reset_run_state()                                                                       # 5xx after homeharvest's retries: two, then stop
    asked.clear()
    monkeypatch.setattr(fls, "_fetch_sold", failing("HTTPStatusError: HTTP 503 from https://www.realtor.com/frontdoor/graphql"))
    sc = fls.SoldComps(NOON, dry=True, markets=_markets(fls))
    for z, street in houses:
        sc.value(subject(zip=z, street=street), "cincinnati", today=TODAY)
    assert asked == ["45205", "45211"] and sc.failed == {"HTTPStatusError": 2} and fls.provider_stop_code(fls.provider_blocked()) == "failing"
    fls.reset_run_state()                                                                       # an answer in between starts the count over
    answers = iter([RuntimeError("reset"), [], RuntimeError("reset"), []])

    def flaky(z, days, limit):
        got = next(answers)
        if isinstance(got, Exception):
            raise got
        return got
    monkeypatch.setattr(fls, "_fetch_sold", flaky)
    sc = fls.SoldComps(NOON, dry=True, markets=_markets(fls))
    for z, _street in houses:
        sc.rows(z)
    assert sc.pulls == 4 and not fls.provider_blocked()
    fls.reset_run_state()                                                                       # a 429 on page 2: page 1 serves this run only
    monkeypatch.setattr(fls, "_fetch_sold", env.real_fetch_sold)
    pages: list = []

    def scrape(**kw):
        pages.append((kw["location"], kw.get("offset")))
        if kw.get("offset") == 200:
            raise hh.ProviderError("RateLimitError: Rate limited (429 Too Many Requests) after 5 retries.")
        return [_hh_raw(i, price=180_000 + i) for i in range(kw["limit"])]
    monkeypatch.setattr(hh, "_scrape", scrape)
    sc = fls.SoldComps(NOON, markets=_markets(fls))
    assert len(sc.rows("45205")) == 200 and sc.rows("45211") == [] and pages == [("45205", None), ("45205", 200)]
    assert sc.incomplete_kinds == {"RateLimitError": 1} and fls.provider_stop_code(fls.provider_blocked()) == "rate_limited"
    assert fls._cached(fls.SOLD_CACHE_KEY + "45205", NOON) is None
    fls.reset_run_state()                                                                       # a 429 on a listing pull stops every later market
    listed: list = []
    monkeypatch.setattr(fls, "_fetch_for_sale", lambda z, lo, hi, limit: listed.append(z) or (_ for _ in ()).throw(
        hh.ProviderError("RateLimitError: Rate limited (429 Too Many Requests) after 5 retries.")))
    assert fls.pull_listings("cincinnati") == [] and fls.pull_listings("columbus") == [] and len(listed) == 1


def test_a_refill_against_a_failing_provider_stops_after_two_sold_pulls_and_says_so(env, monkeypatch):
    fls = env.fls
    from engine import homeharvest_provider as hh
    cands = [_cand(street=f"{i} Test St", zip=z, agent_email=f"agent{i}@example-realty.com", listing_id=f"L{i}")
             for i, z in enumerate(("45205", "45211", "45214", "45216"), start=1)]
    _mock_sources(env, monkeypatch, cands)
    asked: list = []
    monkeypatch.setattr(fls, "_fetch_sold", lambda z, days, limit: asked.append(z) or (_ for _ in ()).throw(
        hh.ProviderError("HTTPStatusError: HTTP 503 from https://www.realtor.com/frontdoor/graphql")))
    counts = fls.refill(NOON, live=False, dry=True)
    assert (counts["sold_pulls"], counts["sold_failed"], counts["sold_neighbor_pulls"], counts["provider"]) == (2, 2, 0, "failing"), counts
    assert (counts["sold_skipped"], counts["sold_skip_kinds"], counts["sold_fail_kinds"], counts["needs_comps"]) == (2, "provider", "HTTPStatusError", 4)
    assert asked == ["45205", "45211"] and "provider=failing" in fls._flat(counts, None)


def test_a_failed_own_zip_pull_asks_no_neighbour(env, monkeypatch):
    """A failed pull says nothing about the ZIP: the neighbours are pulled only for a house its own ZIP was READ for and left thin."""
    fls = env.fls
    asked: list = []

    def fetch(z, days, limit):
        asked.append(z)
        if z == "45205":
            raise RuntimeError("connection reset")
        return [sold_row(20 + i, 150, zip_="45211", miles=0.6) for i in range(3)]
    monkeypatch.setattr(fls, "_fetch_sold", fetch)
    sc = fls.SoldComps(NOON, dry=True, markets=_markets(fls))
    sc.note_points([{"zip": "45211", "lat": LAT0 + 0.8 / MI_PER_DEG, "lon": LON0}])
    assert sc.value(subject(), "cincinnati", today=TODAY)["arv"] is None and asked == ["45205"] and sc.neighbor_pulls == 0


def test_rows_already_on_hand_for_another_market_zip_are_used_without_a_pull(env, monkeypatch):
    """A house whose own ZIP sold nothing near it is valued from the market's other ZIPs already on hand (pulled this run for another
    house, or cached): no neighbour pull and no request at all for them."""
    fls = env.fls
    calls: list = []
    _sold_stub(monkeypatch, fls, {"45205": [], "45211": [sold_row(20 + i, 150, zip_="45211", miles=0.6) for i in range(3)]}, calls)
    sc = fls.SoldComps(NOON, dry=True, markets=_markets(fls))                       # no note_points: a neighbour pull is impossible
    first = sc.value(subject(zip="45211", street="456 Sample Ave", property_id="P-456", lat=LAT0 + 0.7 / MI_PER_DEG), "cincinnati",
                     today=TODAY)
    assert first["arv"] == 180_000.0 and [c[0] for c in calls] == ["45211"]
    res = sc.value(subject(), "cincinnati", today=TODAY)                              # its own ZIP: pulled, empty; 45211's rows are on hand
    assert res["arv"] == 180_000.0 and [c[0] for c in calls] == ["45211", "45205"] and sc.neighbor_pulls == 0


def test_an_empty_nearest_neighbour_does_not_end_the_search(env, monkeypatch):
    """The nearest neighbouring ZIP answering nothing is no reason to stop: the next one (still inside the per-house cap) is asked."""
    fls = env.fls
    calls: list = []
    _sold_stub(monkeypatch, fls, {"45205": [], "45216": [], "45214": [sold_row(30 + i, 150, zip_="45214", miles=0.6) for i in range(3)]},
               calls)
    sc = fls.SoldComps(NOON, dry=True, markets=_markets(fls))
    sc.note_points([{"zip": z, "lat": LAT0 + mi / MI_PER_DEG, "lon": LON0} for z, mi in (("45216", 0.7), ("45214", 0.9))])
    res = sc.value(subject(), "cincinnati", today=TODAY)
    assert res["arv"] == 180_000.0 and [c[0] for c in calls] == ["45205", "45216", "45214"] and sc.neighbor_pulls == 2


# =============================================================================================================================
# refill
# =============================================================================================================================
def _mock_sources(env, monkeypatch, cands):
    """Listings, enrichment, gate inputs and three renovated sold comps in 45205 ($150 per sq ft: a $180,000 ARV for 1,200 sq ft)."""
    fls = env.fls
    _sold_stub(monkeypatch, fls, {"45205": reno3()}, [])
    monkeypatch.setattr(fls, "pull_listings", lambda key, **kw: [dict(c) for c in cands] if key == "cincinnati" else [])
    monkeypatch.setattr(fls, "_enrich", lambda record, budget: {"parcel": {"owner_kind": "individual", "market_value": 150_000}, "block_reason": None,
                                                                "fmr": {"rents": {"3": 1500}}, "flood": {"status": "clear"}, "velocity": {"haircut_pct": 0.0}})
    monkeypatch.setattr(fls, "_pilot_block", lambda **kw: None)
    seen_uw = []
    monkeypatch.setattr(fls, "_underwriter_ready", lambda: True)
    monkeypatch.setattr(fls, "_dual_exit", lambda **kw: seen_uw.append(kw) or {"viable": True, "buyer_max": 120_000, "exit": "flip"})
    verdicts = {"agent@example-realty.com": fls.SAFE, "two@example-homes.com": fls.CATCH_ALL, "three@example-group.com": fls.INVALID}
    monkeypatch.setattr(fls, "verify_email", lambda e: verdicts.get(e, fls.FAIL_CLOSED))
    monkeypatch.setattr(fls, "listing_audit", lambda *a: (_ for _ in ()).throw(AssertionError("the listing already carries its evidence")))
    monkeypatch.setattr(fls, "discover_email", lambda *a, **k: (_ for _ in ()).throw(AssertionError("every candidate has a listing e-mail")))
    return seen_uw


CANDS = [_cand(agent_email="agent@example-realty.com"),
         _cand(street="456 Sample Ave", agent_email="two@example-homes.com", agent_phone="(513) 555-0102", listing_id="L2"),
         _cand(street="789 Test Rd", agent_email="three@example-group.com", agent_phone="(513) 555-0103", listing_id="L3")]


def test_a_dry_refill_counts_with_mocked_sources_and_writes_nothing(env, monkeypatch):
    na, fls = env.na, env.fls
    na.GATE_REQUIRE_VERIFIED = True
    seen_uw = _mock_sources(env, monkeypatch, CANDS)
    counts = fls.refill(NOON, target_depth=40, max_new=15, live=False, dry=True)
    for k, v in {"eligible_before": 0, "sourced": 3, "enriched": 3, "blocked": 0, "not_viable": 0, "needs_comps": 0, "appended": 1, "sms_only": 1,
                 "quarantined": 1, "eligible_after": 1}.items():
        assert counts[k] == v, (k, counts)
    assert set(counts["budget"]) == {"hunter", "serper", "apify_usd"}
    assert seen_uw[0]["arv"] == 180_000 and seen_uw[0]["ask"] == 100_000 and seen_uw[0]["state"] == "OH" and seen_uw[0]["county"] == "Hamilton"
    assert all(kw["arv"] == 180_000 for kw in seen_uw)                         # the comps' after-repair value, never the 160,000 estimate
    assert seen_uw[0]["rehab"] >= 8_000 and seen_uw[0]["fmr_rents"] == {"3": 1500}
    assert (counts["arv_comps"], counts["sold_pulls"], counts["sold_cache_hits"], counts["retail"]) == (3, 1, 0, 0)
    assert not na.QUEUE_PATH.exists() and not fls.sms_queue_path().exists() and not fls.quarantine_path().exists()
    assert not fls.ledger_path().exists()                                       # the sold pull was used, never cached, by a dry run


def test_a_refill_appends_unheld_routes_texts_and_quarantine_and_never_twice(env, monkeypatch):
    na, fls = env.na, env.fls
    na.GATE_REQUIRE_VERIFIED = True
    _mock_sources(env, monkeypatch, CANDS)
    counts = fls.refill(NOON, live=False)
    assert (counts["appended"], counts["sms_only"], counts["quarantined"], counts["eligible_after"]) == (1, 1, 1, 1)
    [item] = na.load_queue()
    assert item["street"] == "123 Example St" and item["held"] is False and item["email_verdict"] == "SAFE_TO_EMAIL"
    assert na.refusal(item, na.Context.build(na.load_state(), na.SentIndex(), check_dns=False), NOON) is None
    sms = json.loads(fls.sms_queue_path().read_text())["rows"]
    assert [r["street"] for r in sms] == ["456 Sample Ave"] and sms[0]["reason"] == "catch_all" and "456 Sample Ave" in sms[0]["text"]
    quarantine = json.loads(fls.quarantine_path().read_text())["rows"]
    assert [(r["to"], r["reason"]) for r in quarantine] == [("three@example-group.com", "invalid_email")]
    again = fls.refill(NOON, live=False)
    assert again["eligible_before"] == 1 and again["appended"] == 0 and again["duplicates"] == 3


EARLY = datetime(2026, 12, 2, 6, 0, tzinfo=ET)          # before the 8:30 AM window: refusal() stops at the time of day, before its gate


def _stale(**over):
    """A listing whose agent writes from a custom domain that matches neither the office's domain nor its name: the gate's stale brokerage."""
    return _cand(street="456 Sample Ave", agent_email="agent@example-agentsite.com", listing_id="L2",
                 office={"name": "Other Brokerage Group", "email": "office@example-other.com"}, broker={"name": "Other Brokerage Group"}, **over)


def test_before_the_window_the_refill_still_runs_the_pre_send_gate(env, monkeypatch):
    """refusal() returns the time-of-day hold BEFORE its pre-send gate, and the refill hook runs at night: a listing the gate refuses
    (stale brokerage) is never appended as eligible at 6 AM; a listing the gate passes still is (it waits for the window)."""
    na, fls = env.na, env.fls
    na.GATE_REQUIRE_VERIFIED = True
    _mock_sources(env, monkeypatch, [_cand(), _stale()])
    monkeypatch.setattr(fls, "verify_email", lambda e: fls.SAFE)
    ctx = na.Context.build(na.load_state(), na.SentIndex(), check_dns=False)
    stale_item = fls.build_deal_item({**_stale(), "email_verdict": fls.SAFE}, source="t", id_prefix="FLS", now=EARLY)
    shaped = fls.check_items([stale_item], track="deals")[0][0]
    assert na.refusal(shaped, ctx, EARLY)[1].startswith("OH recipients wait until")         # the hold the sender gives first
    assert fls.gated_refusal(shaped, ctx, EARLY)[0] == "permanent" and "[stale_brokerage]" in fls.gated_refusal(shaped, ctx, EARLY)[1]
    counts = fls.refill(EARLY, live=False)
    assert (counts["appended"], counts["quarantined"]) == (1, 1), counts
    assert [i["street"] for i in na.load_queue()] == ["123 Example St"]
    [row] = json.loads(fls.quarantine_path().read_text())["rows"]
    assert row["street"] == "456 Sample Ave" and "[stale_brokerage]" in row["reason"] and row["scope"] == "address"


def test_a_brokerage_site_that_could_not_be_read_is_retried_never_quarantined(env, monkeypatch):
    """presend_gate.verify_site answers "site unreadable (<error>)" when the agent's site can't be fetched: the stale-brokerage refusal that
    follows is a network blip, not a verdict about the address, so the refill holds the listing back (asked again next run) instead of
    closing the agent's address for good. A site that was read and names another brokerage is still an address quarantine."""
    na, fls = env.na, env.fls
    na.GATE_REQUIRE_VERIFIED = True
    from engine import presend_gate as pg
    monkeypatch.setattr(pg, "fetch_page", lambda dom, timeout=30: (_ for _ in ()).throw(TimeoutError("timed out")))
    _mock_sources(env, monkeypatch, [_stale()])
    monkeypatch.setattr(fls, "verify_email", lambda e: fls.SAFE)
    counts = fls.refill(NOON, live=True)
    assert (counts["held_back"], counts["quarantined"], counts["appended"]) == (1, 0, 0) and not fls.quarantine_path().exists()
    reason = "pre-send gate [stale_brokerage]: e-mail domain x doesn't match current brokerage 'y'; site unreadable (TimeoutError)"
    assert fls.site_unverified(reason) and fls.refusal_scope(reason) == "listing"
    assert fls.site_unverified(reason.replace("site unreadable (TimeoutError)", "site empty / unreadable"))
    assert fls.refusal_scope(reason.replace("site unreadable (TimeoutError)", "site doesn't name the current brokerage")) == "address"
    monkeypatch.setattr(pg, "fetch_page", lambda dom, timeout=30: "<p>" + "about our team " * 30 + "</p>")      # read, and no brokerage named
    counts = fls.refill(NOON, live=True)
    [row] = json.loads(fls.quarantine_path().read_text())["rows"]
    assert counts["quarantined"] == 1 and row["scope"] == "address" and "[stale_brokerage]" in row["reason"]


def test_before_the_window_a_queued_item_the_gate_refuses_is_not_counted_eligible(env, monkeypatch):
    na, fls = env.na, env.fls
    na.GATE_REQUIRE_VERIFIED = True
    good = fls.build_deal_item({**_cand(), "email_verdict": fls.SAFE}, source="t", id_prefix="FLS", now=EARLY)
    bad = fls.build_deal_item({**_stale(), "email_verdict": fls.SAFE}, source="t", id_prefix="FLS", now=EARLY)
    fls.append_items([good, bad], queue="deals")
    monkeypatch.setattr(fls, "pull_listings", lambda *a, **k: [])
    assert fls.refill(EARLY, target_depth=40, live=False, dry=True)["eligible_before"] == 1
    assert fls.refill(NOON, target_depth=40, live=False, dry=True)["eligible_before"] == 1     # the same count inside the window


def test_refill_skips_blocked_needs_comps_and_not_viable(env, monkeypatch):
    fls = env.fls
    _mock_sources(env, monkeypatch, [_cand(street="1 Blocked St", agent_email="b1@example-realty.com"),
                                     _cand(street="2 Nocomps St", agent_email="b2@example-realty.com", sqft=None, estimated_value=900_000),
                                     _cand(street="3 Thin St", agent_email="b3@example-realty.com", ask=999_000)])
    monkeypatch.setattr(fls, "_enrich", lambda record, budget: {"parcel": {}, "block_reason": "institutional owner" if record["street"].startswith("1 ") else None})
    monkeypatch.setattr(fls, "_dual_exit", lambda **kw: {"viable": kw["ask"] < 500_000})
    counts = fls.refill(NOON, live=False, dry=True)
    assert (counts["blocked"], counts["needs_comps"], counts["not_viable"], counts["appended"]) == (1, 1, 1, 0)


def test_a_role_inbox_on_the_listing_is_never_verified_and_the_agent_goes_to_texts(env, monkeypatch):
    fls = env.fls
    _mock_sources(env, monkeypatch, [_cand(agent_email="info@example-realty.com", agent_phone="(513) 555-0104")])
    asked = []
    monkeypatch.setattr(fls, "verify_email", lambda e: asked.append(e) or fls.SAFE)
    counts = fls.refill(NOON, live=False, dry=True)
    assert asked == [] and (counts["appended"], counts["sms_only"]) == (0, 1)


def test_no_listing_is_pulled_while_the_underwriter_is_missing(env, monkeypatch):
    fls = env.fls
    monkeypatch.setattr(fls, "_underwriter_ready", lambda: False)
    monkeypatch.setattr(fls, "pull_listings", lambda *a, **k: (_ for _ in ()).throw(AssertionError("nothing can be viable: no pull")))
    counts = fls.refill(NOON, live=False, dry=True)
    assert counts["error"] == "underwriter_unavailable" and counts["sourced"] == 0


def test_a_full_queue_sources_nothing(env, monkeypatch):
    fls = env.fls
    monkeypatch.setattr(fls, "pull_listings", lambda *a, **k: (_ for _ in ()).throw(AssertionError("nothing to source")))
    counts = fls.refill(NOON, target_depth=0, live=False, dry=True)
    assert counts["sourced"] == 0 and counts["appended"] == 0


def test_an_unreadable_sent_folder_appends_nothing(env, monkeypatch):
    na, fls = env.na, env.fls
    monkeypatch.setattr(na, "sent_index_for", lambda account, now: (_ for _ in ()).throw(OSError("Gmail down")))
    monkeypatch.setattr(fls, "pull_listings", lambda *a, **k: (_ for _ in ()).throw(AssertionError("no sourcing without Sent")))
    counts = fls.refill(NOON, live=True)
    assert counts["error"] == "sent_unreadable" and counts["appended"] == 0


def test_a_sign_off_without_the_postal_line_stops_the_refill_before_any_listing(env, monkeypatch):
    """Our own broken footer would fail the sender's copy rules for every candidate: nothing is pulled, nothing is quarantined."""
    fls = env.fls
    monkeypatch.setitem(settings(), "operator", {"name": "Test Operator", "company_name": "", "phone": "", "email": "", "mailing_address": ""})
    _mock_sources(env, monkeypatch, CANDS)
    monkeypatch.setattr(fls, "pull_listings", lambda *a, **k: (_ for _ in ()).throw(AssertionError("no listing for a broken footer")))
    counts = fls.refill(NOON, live=False)
    assert counts["error"] == "copy_check_failed:sign_off" and counts["sourced"] == 0 and not fls.quarantine_path().exists()


def test_a_market_the_state_gate_refuses_today_is_skipped_not_quarantined(env, monkeypatch):
    na, fls = env.na, env.fls
    _mock_sources(env, monkeypatch, CANDS)
    pulled = []
    monkeypatch.setattr(fls, "pull_listings", lambda key, **kw: pulled.append(key) or [])
    real = na.state_block
    monkeypatch.setattr(na, "state_block", lambda item, body=None: "state gate: test refusal" if item.get("state") == "IN" else real(item, body))
    counts = fls.refill(NOON, live=False, dry=True)
    assert counts["markets_gated"] == 1 and "indianapolis" not in pulled and set(pulled) == {"cincinnati", "columbus"}
    assert counts["quarantined"] == 0


def test_a_listing_already_written_about_is_skipped_before_any_lookup(env, monkeypatch):
    """Gmail Sent names the street (a reply thread): no enrichment, no verification, no paid search, no quarantine row."""
    na, fls = env.na, env.fls
    _mock_sources(env, monkeypatch, [_cand()])
    monkeypatch.setattr(na, "read_sent_index", lambda days=45, now=None, account=None: na.SentIndex(subjects=["re 123 example st is it still available"]))
    monkeypatch.setattr(fls, "_enrich", lambda *a: (_ for _ in ()).throw(AssertionError("no enrichment for a house already written about")))
    counts = fls.refill(NOON, live=True, dry=True)
    assert counts["duplicates"] == 1 and counts["enriched"] == 0 and counts["appended"] == 0 and counts["quarantined"] == 0


def test_a_listing_level_refusal_keeps_the_agents_other_listings_open(env):
    fls = env.fls
    assert fls.refusal_scope("already written to (address or street found in sent mail)") == "address"
    assert fls.refusal_scope("pre-send gate [dead_mx]: DNS: no mail server") == "address"
    assert fls.refusal_scope("pre-send gate [stale_brokerage]: the domain does not match") == "address"
    assert fls.refusal_scope("pre-send gate [unverified_brokerage]: no brokerage on record") == "listing"
    assert fls.refusal_scope("state gate: OH is not cleared") == "listing" and fls.refusal_scope("copy: a price") == "listing"
    fls.quarantine_add([{"to": "one@example-realty.com", "street": "123 Example St", "reason": "refusal: copy: x", "scope": "listing"},
                        {"to": "two@example-realty.com", "street": "456 Sample Ave", "reason": "invalid_email", "scope": "address"},
                        {"to": "three@example-realty.com", "street": "789 Test Rd", "reason": "from an older run"}])
    seen = fls._seen_sets(fls._context(False))
    assert {"123 example st", "456 sample ave", "789 test rd"} <= seen["streets"]
    assert "one@example-realty.com" not in seen["emails"] and {"two@example-realty.com", "three@example-realty.com"} <= seen["emails"]


def test_reads_never_write_and_a_rewrite_keeps_a_damaged_file(env):
    fls = env.fls
    assert fls.budget_status()["hunter"]["used"] == 0 and fls.used("serper") == 0 and not fls.ledger_path().exists()
    fls.state_dir().mkdir(parents=True, exist_ok=True)
    fls.sms_queue_path().write_text("{not json", encoding="utf-8")
    assert fls._read_private_json(fls.sms_queue_path(), {"rows": []}) == {"rows": []} and fls.sms_queue_path().exists()
    assert fls.sms_queue_add([{"phone": "(513) 555-0101", "street": "456 Sample Ave", "text": "t"}])["added"] == 1
    assert [p.name for p in fls.state_dir().iterdir() if ".corrupt-" in p.name]
    assert [r["phone10"] for r in json.loads(fls.sms_queue_path().read_text())["rows"]] == ["5135550101"]


def test_a_national_buyer_note_carries_no_price_band(env):
    na, sg, fls = env.na, _sg(), env.fls
    assert fls.band_allowed("US") is False and fls.band_allowed("OH") is True and fls.band_allowed("MI") is False
    body = fls.touch1_partner_body({"company": "Test Holdings LLC", "market": "the Midwest", "state": "US"})
    assert "$" not in body and body.startswith("Hi there,")
    assert na.partner_copy_problems(na.clean_footer(body), "") == [] and sg.blocked_reason("US", sg.BUYER_MARKETING, body, na.state_rules()) is None


# =============================================================================================================================
# the runner hook
# =============================================================================================================================
def test_the_hook_is_registered_and_the_sender_finds_it(env):
    fls, na = env.fls, env.na
    assert fls.RUNNER_HOOKS == {"queue_refill": fls.run_queue_refill_hook}
    assert "engine/free_lead_sourcing.py" in na.hook_modules()


def test_the_hook_prints_one_line_of_counts_and_holds_its_own_lock(env, monkeypatch, capsys):
    fls = env.fls
    monkeypatch.setattr(fls, "apply_pacing", lambda now: {"holds_added": ["pool2"], "holds_removed": [], "reserve": {"slots": 25}})
    got = {}
    monkeypatch.setattr(fls, "refill", lambda now, **kw: got.update(kw) or {"eligible_before": 3, "appended": 2, "budget": {"hunter": {"used": 1, "cap": 45}}})
    fls.run_queue_refill_hook(EVENING)
    out = capsys.readouterr().out.strip().splitlines()
    assert len(out) == 1 and out[0].startswith("queue_refill ") and "appended=2" in out[0] and "hunter=1/45" in out[0] and "@" not in out[0]
    assert got == {"live": True, "budget_seconds": fls.REFILL_BUDGET_SECONDS, "target_depth": 40, "max_new": 15}   # the policy's queue numbers
    fls.state_dir().mkdir(parents=True, exist_ok=True)
    with open(fls.state_dir() / ".queue_refill.lock", "a+") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        monkeypatch.setattr(fls, "refill", lambda *a, **k: (_ for _ in ()).throw(AssertionError("a second copy must not run")))
        fls.run_queue_refill_hook(EVENING)
    assert "skipped" in capsys.readouterr().out
    monkeypatch.setattr(fls, "apply_pacing", lambda now: (_ for _ in ()).throw(TimeoutError("a lock held by test@example.com")))
    monkeypatch.setattr(fls, "refill", lambda now, **kw: (_ for _ in ()).throw(RuntimeError("detail with agent@example-realty.com")))
    fls.run_queue_refill_hook(EVENING)
    [line] = capsys.readouterr().out.strip().splitlines()
    assert "error=RuntimeError" in line and "pacing_error=TimeoutError" in line and "@" not in line


def test_the_module_never_sends():
    text = (ROOT / "engine" / "free_lead_sourcing.py").read_text(encoding="utf-8")
    for word in ("smtplib", "send_smtp", "sendmail", "send_message", "send_item", "commit_sent", "tick_send", "save_state("):
        assert word not in text, word
