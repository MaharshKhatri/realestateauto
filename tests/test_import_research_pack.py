"""scripts/import_research_pack.py (verified research pack -> the live queues, the buyer registry, the SMS queue), the queue_ops `pacing`
subcommand and the sniper's shared Touch-1 copy. Everything is offline and synthetic: the queues, state and registry live in a scratch
folder, free_lead_sourcing / offer_math / the enricher / the e-mail verifier are fakes, and every street, name and address is invented."""
from __future__ import annotations

import importlib
import json
import os
import stat
import sys
import types
from datetime import datetime, timezone
from pathlib import Path

import pytest

from test_national_autopilot import IN_SENTENCE, SN_NOW, SN_Q, lrow, lsn, na  # noqa: F401  (the sender fixture and the sniper builders)

ROOT = Path(__file__).resolve().parent.parent
NOW = datetime(2026, 12, 2, 15, 0, tzinfo=timezone.utc)
SAFE, CATCH, INVALID = "SAFE_TO_EMAIL", "CATCH_ALL_OR_SMS_ONLY", "INVALID_BLOCKED"
TAIL = 'Thanks,\nTest\n\nTest Operator, 1 Test Rd, Testville, OH 43000\nIf you\'d rather not hear from me, reply "no more".'


# -- builders ---------------------------------------------------------------------------------------------------------------------------
def check(email, verdict):
    return {"email": email, "verdict": verdict, "provider": "test", "cached": True}


def listing(street, email, *, market="Cincinnati, OH", zip_="45211", ask="$120,000", dom="90", cuts="1 (cut)", verdict=SAFE, phone="(513) 555-0101",
            agent="Test Agent", signal="vacant, as-is"):
    return {"Market": market, "Address": street, "ZIP": zip_, "Beds/Baths": "3/1", "SqFt": "1,200", "YearBuilt": "1925", "AskingPrice": ask, "DOM": dom,
            "PriceCutCount": cuts, "SellerType_Signal": signal, "Estimated_Conservative_ARV": "$190,000-$210,000", "ListingAgent_Name": agent,
            "Brokerage": "Example Realty", "Agent_Verified_Email": email, "Agent_Phone": phone, "Source_URL": "https://example.com/listing",
            "compliance_flag": None, "email_verdict": verdict, "email_checks": [check(email, verdict)] if "@" in email else []}


def buyer(name, email, *, market="Cincinnati, OH", verdict=SAFE, phone="(513) 555-0104", outreach="STANDARD", box="45211 fixers"):
    return {"Market": market, "Contact_or_Company": name, "Role": "CashBuyer", "Target_ZIPs_or_Box": box, "Verified_Email": email, "Phone": phone,
            "Website_or_Evidence": "https://example.com/buyer", "email_verdict": verdict, "email_checks": [check(email, verdict)] if "@" in email else [],
            "outreach_class": outreach}


def pack_doc():
    return {
        "safe_listings": [
            listing("123 Example St", "agent@example-realty.com"),
            listing("456 Sample Ave", "second@example-realty.com", market="Columbus, OH", zip_="43205", agent="Second Agent", phone="(614) 555-0111"),
            listing("789 Test Rd", "third@example-realty.com", market="Indianapolis, IN", zip_="46201", agent="Third Agent", phone="(317) 555-0112"),
            listing("12 Cheap Ct", "fourth@example-realty.com", ask="$40,000", agent="Fourth Agent", phone="(513) 555-0113"),
        ],
        "sms_only_listings": [
            listing("321 Example Ave", "catchall@example-homes.com", verdict=CATCH, phone="(513) 555-0102", agent="Text Agent"),
            listing("654 Sample Rd", "other@example-homes.com", market="Columbus, OH", zip_="43205", verdict=CATCH, phone="(614) 555-0103", agent="Stop Agent"),
        ],
        "invalid_listings": [],
        "safe_buyers": [
            buyer("Test Buyer - Example Homes LLC", "buyer@example-buyers.com"),
            buyer("Signed Buyer Holdings", "signed@example-capital.com", outreach="SIGNED_DEALS_ONLY", phone="(513) 555-0106"),
        ],
        "sms_only_buyers": [
            buyer("Text Buyer", "UNVERIFIED", market="Columbus, OH", verdict=CATCH, phone="(614) 555-0105"),
            buyer("Another Signed LLC", "UNVERIFIED", verdict=CATCH, phone="(614) 555-0107", outreach="SIGNED_DEALS_ONLY"),
        ],
        "invalid_buyers": [buyer("Bad Buyer", "bad@example-dead.com", verdict=INVALID, phone="(513) 555-0108")],
        "title_rails": [],
        "meta": {"unique_emails": 9, "fail_closed": 0},
    }


def evidence_for(office="Example Realty"):
    return {"office": {"name": office, "email": "office@example-realty.com"}, "broker": {"name": office},
            "raw": {"details": [{"category": "Listing", "text": ["Special Listing Conditions: Standard"]}], "tags": ["fixer"], "flags": {},
                    "description": {"text": "Sold as-is, needs work."}, "photos": ["https://ap.rdcpix.com/p.jpg"]},
            "listing": {"listing_id": "L-1", "url": "https://example.com/listing", "status": "for_sale", "mls_status": "Active",
                        "agent_name": "Test Agent", "agent_email": "agent@example-realty.com"}}


def make_fls(na, *, audits=None, refusals=None):
    """A stand-in for engine/free_lead_sourcing.py with its contract's names and shapes; it writes the queues the way the real one does
    (the sender's queue lock and atomic writer), so a rerun sees what the first run appended."""
    calls = {"check": [], "append": [], "sms": [], "quarantine": [], "audit": [], "build": [], "rehab": []}
    fake = types.ModuleType("engine.free_lead_sourcing")
    fake.MAX_UNITS = 4
    fake.policy = lambda: {"price_min": 60_000, "price_max": 230_000, "min_dom": 45}

    def listing_audit(street, city, state, zip_code):
        calls["audit"].append(street)
        return (audits or {}).get(street)

    def body(c):
        return f"Hi {str(c.get('agent_name') or 'there').split()[0]},\n\nI'm an investor looking at {c['street']}. Is it still available?\n\n{TAIL}"

    def build_deal_item(c, *, source, id_prefix, now, public_data=None, underwriting=None):
        calls["build"].append({"c": dict(c), "source": source, "id_prefix": id_prefix, "underwriting": underwriting, "public_data": public_data})
        slug = c["street"].lower().replace(" ", "-")
        item = {"id": f"{id_prefix}-{now.astimezone(na.ET):%Y%m%d}-{c['state']}-{c['zip']}-{slug}", "to": c["agent_email"], "street": c["street"],
                "subject": c["street"], "body": body(c), "state": c["state"], "city": c["city"], "zip": c["zip"], "status": "queued", "kind": "cold_opener",
                "source": source, "agent_name": c.get("agent_name")}
        audit = {k: c[k] for k in ("office", "broker", "raw") if c.get(k)}
        if audit:
            item["audit"] = audit
        if underwriting:
            item["underwriting"] = underwriting
        if c.get("email_verdict") == SAFE:
            item["email_verdict"] = SAFE
        return na.finish_item(item)

    def build_partner_item(b, *, source, now):
        to = b["to"]
        return {"id": f"P-{na._slug(to)}", "to": to, "subject": f"Your buy box in {b['market']}?", "state": b["state"], "market": b["market"],
                "body": f"Hi there,\n\nWhat is your buy box in {b['market']}?\n\n{TAIL}", "company": b.get("company", ""),
                "contact_name": b.get("contact_name", ""), "kind": "cash_buyer", "track": "partner", "priority": 100, "status": "queued", "source": source}

    def check_items(items, *, track, live=False):
        calls["check"].append((track, live, [i["to"] for i in items]))
        return [(dict(i), (refusals or {}).get(i["to"])) for i in items]

    def append_items(items, *, queue, hold=False):
        calls["append"].append((queue, [i["id"] for i in items], hold))
        path = na.QUEUE_PATH if queue == "deals" else na.PARTNER_QUEUE_PATH
        with na.file_lock("queue"):
            doc = na.read_json(path, {}) or {}
            have = {i.get("to") for i in doc.get("items") or []} | {i.get("id") for i in doc.get("items") or []}
            new = [i for i in items if i["to"] not in have and i["id"] not in have]
            doc["items"] = list(doc.get("items") or []) + new
            doc.setdefault("hold", [])
            na.atomic_write_json(path, doc)
        return {"added": len(new), "skipped_dupes": len(items) - len(new)}

    def sms_queue_add(rows):
        calls["sms"].append([dict(r) for r in rows])
        return {"added": len(rows), "skipped_dupes": 0, "skipped_stop": 0}

    def quarantine_add(rows):
        calls["quarantine"].append([dict(r) for r in rows])
        return {"added": len(rows)}

    def estimate_rehab(sqft, text, *, units=1):
        calls["rehab"].append((sqft, units))
        return {"rehab": 40_000, "scope": "medium", "basis": "test words", "sqft_assumed": not sqft}

    fake.listing_audit = listing_audit
    fake.build_deal_item = build_deal_item
    fake.build_partner_item = build_partner_item
    fake.check_items = check_items
    fake.append_items = append_items
    fake.sms_queue_add = sms_queue_add
    fake.quarantine_add = quarantine_add
    fake.estimate_rehab = estimate_rehab
    fake.sms_listing_text = lambda c: f"Hi {c['agent_name'].split()[0]}, is {c['street']} in {c['city']} still available? Test Operator."
    fake.sms_buyer_text = lambda b: f"Hi there, what is your buy box in {b['market']}? Test Operator."
    fake.calls = calls
    return fake


def make_offer_math(calls):
    om = types.ModuleType("engine.offer_math")

    def dual(**kw):
        calls.append(kw)
        return {"buyer_max": kw["arv"] * 0.7 - kw["rehab"], "viable": True, "exit": "flip", "reach": 0.8}

    om.dec2026_dual_exit = dual
    om.pilot_block_reason = lambda **kw: None
    return om


@pytest.fixture()
def irp(na, tmp_path, monkeypatch):
    """The importer bound to this test's scratch folder, with fakes for every module another session writes."""
    monkeypatch.setenv("CEO_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("LEAD_SOURCING_STATE_DIR", str(tmp_path / "lead_sourcing"))
    sys.path.insert(0, str(ROOT / "scripts"))
    try:
        mod = importlib.import_module("import_research_pack")
    finally:
        sys.path.remove(str(ROOT / "scripts"))
    monkeypatch.setattr(mod.ev, "CACHE_PATH", tmp_path / "verify_cache.db")
    monkeypatch.setattr(mod.ev, "verify", lambda email, cache_path=None: (_ for _ in ()).throw(AssertionError("no verifier call in this test")))
    uw_calls: list = []
    monkeypatch.setitem(sys.modules, "engine.offer_math", make_offer_math(uw_calls))
    enricher = types.ModuleType("engine.public_data_enricher")
    enricher.enrich = lambda record, budget_seconds=60.0: {"public_data": {"geo": {"state_fips": "39", "county_fips": "061"}, "parcel": {"owner_kind": "individual"},
                                                                           "block_reason": None, "fmr": {"rents": {"3": 1400}}, "velocity": {"haircut_pct": 0.0}}}
    monkeypatch.setitem(sys.modules, "engine.public_data_enricher", enricher)
    mod.uw_calls = uw_calls
    return mod


def install(monkeypatch, fake):
    monkeypatch.setitem(sys.modules, "engine.free_lead_sourcing", fake)
    return fake


def write_pack(tmp_path, doc=None):
    path = tmp_path / "pack.json"
    path.write_text(json.dumps(doc if doc is not None else pack_doc()))
    return path


def run(irp, pack, **kw):
    return irp.run_import(irp.Options(packs=[pack], now=NOW, **kw))


def queue_items(na, path=None):
    return (na.read_json(path or na.QUEUE_PATH, {}) or {}).get("items") or []


# -- the deal queue -----------------------------------------------------------------------------------------------------------------------
def test_a_safe_listing_with_audit_evidence_is_appended_unheld_and_counted_eligible(irp, na, tmp_path, monkeypatch):
    fake = install(monkeypatch, make_fls(na, audits={"123 Example St": evidence_for()}))
    s = run(irp, write_pack(tmp_path))
    items = queue_items(na)
    assert [i["street"] for i in items] == ["123 Example St"] and s["eligible_now"]["deals"] == 1 and s["appended"]["deals"] == 1
    it = items[0]
    assert it["id"].startswith("RP-20261202-OH-45211-") and it["to"] == "agent@example-realty.com" and it["email_verdict"] == SAFE
    assert it["id"] not in (na.read_json(na.QUEUE_PATH, {}).get("hold") or []) and fake.calls["append"][0][2] is False        # UNHELD
    assert it["audit"]["office"]["name"] == "Example Realty" and it["audit"]["raw"]["tags"] == ["fixer"] and "rdcpix" not in json.dumps(it)
    c = fake.calls["build"][0]["c"]
    assert c["agent_email"] == "agent@example-realty.com" and c["office"]["email"] == "office@example-realty.com" and c["county"] == "Hamilton"
    assert c["price_cut"] is True and c["dom"] == 90 and c["distress"] and fake.calls["build"][0]["id_prefix"] == "RP"
    uw = fake.calls["build"][0]["underwriting"]
    assert uw["arv"] == 190_000 and uw["rehab"] == 40_000 and uw["arv_source"] == "research_pack_conservative_low"       # the pack's ARV low end
    assert irp.uw_calls[0]["county"] == "Hamilton" and irp.uw_calls[0]["fmr_rents"] == {"3": 1400} and irp.uw_calls[0]["ask"] == 120_000
    assert s["blocked"]["policy_price"] == 1                                                                              # the 40K ask is outside the band
    assert fake.calls["check"][0][:2] == ("deal", False)


def test_a_permanent_refusal_is_quarantined_with_its_reason_and_never_appended(irp, na, tmp_path, monkeypatch):
    refusals = {"second@example-realty.com": ("permanent", "pre-send gate [reo]: the listing reads bank-owned")}
    fake = install(monkeypatch, make_fls(na, audits={"123 Example St": evidence_for(), "456 Sample Ave": evidence_for()}, refusals=refusals))
    s = run(irp, write_pack(tmp_path))
    assert "456 Sample Ave" not in {i["street"] for i in queue_items(na)}
    rows = [r for batch in fake.calls["quarantine"] for r in batch]
    assert [r["street"] for r in rows] == ["456 Sample Ave"] and rows[0]["reason"].startswith("reo") and rows[0]["to"] == "second@example-realty.com"
    assert rows[0]["scope"] == "listing"                         # bank-owned is about this house: the agent's other listings stay open to the refill
    assert s["blocked"]["reo"] == 1 and s["quarantined"] == 1


def test_a_quarantine_about_the_address_is_scoped_to_the_address(irp, na, tmp_path, monkeypatch):
    """The refill (engine/free_lead_sourcing.py) reads "scope": an "address" row keeps that agent out of every later refill."""
    refusals = {"second@example-realty.com": ("permanent", "that address already bounced")}
    fake = install(monkeypatch, make_fls(na, audits={"123 Example St": evidence_for(), "456 Sample Ave": evidence_for()}, refusals=refusals))
    s = run(irp, write_pack(tmp_path))
    rows = [r for batch in fake.calls["quarantine"] for r in batch]
    assert [(r["street"], r["scope"]) for r in rows] == [("456 Sample Ave", "address")] and s["blocked"]["bounced"] == 1
    assert [irp.quarantine_scope(c) for c in ("stop_list", "role_inbox", "dead_mx", "stale_brokerage", "reo", "blocked_state", "public_data",
                                              "pilot_policy")] == ["address"] * 4 + ["listing"] * 4


def test_a_listing_the_lookup_cannot_confirm_needs_verification_and_is_never_appended_or_quarantined(irp, na, tmp_path, monkeypatch):
    fake = install(monkeypatch, make_fls(na, audits={"123 Example St": evidence_for()}))
    s = run(irp, write_pack(tmp_path))
    assert "789 Test Rd" in fake.calls["audit"] and s["needs_verification"]["no_listing_record"] == 2      # 456 Sample Ave has none either
    assert "789 Test Rd" not in {i["street"] for i in queue_items(na)} and not fake.calls["quarantine"]
    s2 = run(irp, write_pack(tmp_path), max_lookups=0)                                                     # retried, never cached as final
    assert s2["needs_verification"]["lookup_budget"] == 2


def test_a_time_of_day_hold_is_eligible_but_the_gate_still_runs(irp, na, tmp_path, monkeypatch):
    hold = ("hold", "OH recipients wait until 8:30 AM ET")
    fake = install(monkeypatch, make_fls(na, audits={"123 Example St": evidence_for()}, refusals={"agent@example-realty.com": hold}))
    s = run(irp, write_pack(tmp_path))
    assert s["eligible_now"]["deals"] == 1 and s["appended"]["deals"] == 1
    monkeypatch.setattr(na, "GATE_REQUIRE_VERIFIED", True)
    stale = evidence_for(office="Other Brokerage Group")
    stale["office"] = {**stale["office"], "email": "office@example-other.com"}     # the agent's domain matches neither the office's nor its name
    install(monkeypatch, make_fls(na, audits={"456 Sample Ave": stale}, refusals={"second@example-realty.com": hold}))
    doc = pack_doc()
    doc["safe_listings"] = [doc["safe_listings"][1]]
    s2 = run(irp, write_pack(tmp_path, doc))
    assert s2["eligible_now"]["deals"] == 0 and s2["needs_verification"]["stale_brokerage"] == 1       # offline: the site check waits for --live-check


def test_an_enricher_block_quarantines_the_listing(irp, na, tmp_path, monkeypatch):
    fake = install(monkeypatch, make_fls(na, audits={"123 Example St": evidence_for()}))
    blocked = types.ModuleType("engine.public_data_enricher")
    blocked.enrich = lambda record, budget_seconds=60.0: {"public_data": {"block_reason": "institutional_owner", "parcel": {}}}
    monkeypatch.setitem(sys.modules, "engine.public_data_enricher", blocked)
    s = run(irp, write_pack(tmp_path))
    assert s["blocked"]["public_data"] == 1 and not queue_items(na) and fake.calls["quarantine"][0][0]["reason"].startswith("public_data")


def test_a_failing_pilot_screen_holds_the_listing_back_and_never_quarantines_it(irp, na, tmp_path, monkeypatch):
    fake = install(monkeypatch, make_fls(na, audits={"123 Example St": evidence_for()}))
    om = sys.modules["engine.offer_math"]
    monkeypatch.setattr(om, "pilot_block_reason", lambda **kw: (_ for _ in ()).throw(RuntimeError("policy file unreadable")))
    s = run(irp, write_pack(tmp_path))
    assert s["blocked"]["pilot_check_failed"] == 1 and s["quarantined"] == 0 and not fake.calls["quarantine"] and not queue_items(na)
    monkeypatch.setattr(om, "pilot_block_reason", lambda **kw: None)                         # fixed: the next run takes it
    assert run(irp, write_pack(tmp_path))["appended"]["deals"] == 1 and [i["street"] for i in queue_items(na)] == ["123 Example St"]


def test_a_block_seen_while_the_never_pursue_list_is_unreadable_is_retried_never_quarantined(irp, na, tmp_path, monkeypatch):
    """An unreadable state/blocked_parcels.json makes the policy (and the enricher, which asks it) block EVERY parcel: such a block says
    nothing about the house, so the row is held back as pilot_check_failed; once the list reads again the next run quarantines as usual."""
    fake = install(monkeypatch, make_fls(na, audits={"123 Example St": evidence_for()}))
    om = sys.modules["engine.offer_math"]
    monkeypatch.setattr(om, "pilot_blocked_parcels_problem", lambda: "unreadable (JSONDecodeError)", raising=False)
    blocked = types.ModuleType("engine.public_data_enricher")
    blocked.enrich = lambda record, budget_seconds=60.0: {"public_data": {"block_reason": "the blocked-parcel list is unreadable", "parcel": {}}}
    monkeypatch.setitem(sys.modules, "engine.public_data_enricher", blocked)
    s = run(irp, write_pack(tmp_path))
    assert s["blocked"]["pilot_check_failed"] == 1 and s["quarantined"] == 0 and not fake.calls["quarantine"] and not queue_items(na)
    monkeypatch.setitem(sys.modules, "engine.public_data_enricher", types.ModuleType("engine.public_data_enricher"))   # no enricher: the policy screen alone
    monkeypatch.setattr(om, "pilot_block_reason", lambda **kw: "the blocked-parcel list is unreadable")
    s2 = run(irp, write_pack(tmp_path))
    assert s2["blocked"]["pilot_check_failed"] == 1 and s2["quarantined"] == 0 and not fake.calls["quarantine"]
    monkeypatch.setattr(om, "pilot_blocked_parcels_problem", lambda: None)                                   # the list reads again
    monkeypatch.setattr(om, "pilot_block_reason", lambda **kw: "the owner is a bank: not a pilot seller")
    s3 = run(irp, write_pack(tmp_path))
    assert s3["blocked"]["pilot_policy"] == 1 and s3["quarantined"] == 1 and fake.calls["quarantine"][0][0]["scope"] == "listing"


def test_a_provider_refusal_is_named_and_spends_no_lookup(irp, na, tmp_path, monkeypatch):
    fake = make_fls(na, audits={"123 Example St": evidence_for()})
    fake.provider_blocked = lambda: "provider refused (ProviderBlocked)"
    install(monkeypatch, fake)
    s = run(irp, write_pack(tmp_path))
    assert s["needs_verification"]["provider_blocked"] == 3 and not fake.calls["audit"] and "listing_lookups" not in s["work"]


def test_the_lookups_office_fields_survive_a_build_that_drops_them(irp, na, tmp_path, monkeypatch):
    found = evidence_for()
    found["office"] = {**found["office"], "href": "https://www.example-realty.com/office"}
    fake = make_fls(na, audits={"123 Example St": found})
    plain = fake.build_deal_item

    def build_deal_item(c, **kw):
        item = plain(c, **kw)
        item["audit"]["office"] = {k: v for k, v in item["audit"]["office"].items() if k != "href"}      # the real builder keeps name / email only
        return item
    fake.build_deal_item = build_deal_item
    install(monkeypatch, fake)
    run(irp, write_pack(tmp_path))
    office = queue_items(na)[0]["audit"]["office"]
    assert office == {"name": "Example Realty", "email": "office@example-realty.com", "href": "https://www.example-realty.com/office"}


def test_a_listing_now_pending_or_with_another_agent_is_not_appended(irp, na, tmp_path, monkeypatch):
    pending = evidence_for()
    pending["listing"] = {**pending["listing"], "status": "pending"}
    moved = evidence_for()
    moved["listing"] = {**moved["listing"], "agent_email": "someone@example-other.com", "agent_name": "Other Person"}
    install(monkeypatch, make_fls(na, audits={"123 Example St": pending, "456 Sample Ave": moved}))
    s = run(irp, write_pack(tmp_path))
    assert s["blocked"]["not_for_sale"] == 1 and s["needs_verification"]["listing_agent_changed"] == 1 and not queue_items(na)


# -- buyers: the partner queue and the registry --------------------------------------------------------------------------------------------
def test_signed_deals_only_buyers_never_reach_the_registry_or_the_partner_queue(irp, na, tmp_path, monkeypatch):
    fake = install(monkeypatch, make_fls(na, audits={}))
    s = run(irp, write_pack(tmp_path))
    partners = queue_items(na, na.PARTNER_QUEUE_PATH)
    assert [p["to"] for p in partners] == ["buyer@example-buyers.com"] and s["appended"]["partners"] == 1 and s["eligible_now"]["partners"] == 1
    reg = json.loads(irp.registry_path().read_text())["buyers"]
    names = {r["name"] for r in reg}
    assert "Signed Buyer Holdings" not in names and "Another Signed LLC" not in names and "Bad Buyer" not in names
    assert s["signed_deals_only_excluded"] == 2
    texted = [r for batch in fake.calls["sms"] for r in batch]
    assert all("Signed" not in str(r.get("name")) for r in texted)
    assert fake.calls["check"][-1][0] == "partner"


def loader_shaped_check(na):
    """check_items with the sender's real refusal(): each item shaped the way its loader hands it over, an offline context."""
    def check_items(items, *, track, live=False):
        ctx = na.Context.build(na.load_state(), na.SentIndex(), check_dns=False)
        out = []
        for raw in items:
            it = dict(raw)
            if track == "partner":
                it.update(track="partner", street=str(it.get("name") or it.get("company") or it["to"]), street_key=f"partner-{na._slug(it['id'])}",
                          clears_70_rule=False, fee_at_ask=None, held=False)
            else:
                it = {**na.finish_item(it), "held": False}
            out.append((it, na.refusal(it, ctx, na.now_et())))
        return out
    return check_items


def test_partner_items_follow_the_senders_partner_rules(irp, na, tmp_path, monkeypatch):
    st = na.load_state()
    st.setdefault("sends", []).append({"to": "someone@gmail.com", "company": "Example Homes LLC", "status": "sent", "track": "partner",
                                       "subject": "Your buy box in Cincinnati?", "timestamp": "2026-11-28T15:00:00Z"})
    na.save_state(st)                                                       # the same company, written to before from a free-mail address
    fake = make_fls(na, audits={})
    fake.check_items = loader_shaped_check(na)
    plain = fake.build_partner_item

    def build_partner_item(b, *, source, now):
        item = plain(b, source=source, now=now)
        if b["to"].startswith("pat@"):
            item["priority"] = "high"                                       # the loader runs float(priority): a string would drop the whole track
        if b["to"].startswith("lee@"):
            item["body"] = item["body"].replace("What is your buy box", "I may assign the contract; what is your buy box")
        return item
    fake.build_partner_item = build_partner_item
    install(monkeypatch, fake)
    doc = {**pack_doc(), "safe_listings": [], "sms_only_listings": [], "sms_only_buyers": [], "invalid_buyers": [],
           "safe_buyers": [buyer("Test Buyer - Example Homes LLC", "buyer@example-buyers.com"),
                           buyer("Pat Sample - Sample Rentals LLC", "pat@example-rentals.com", phone="(513) 555-0115"),
                           buyer("Lee Example - Example Ventures LLC", "lee@example-ventures.com", phone="(513) 555-0116")]}
    s = run(irp, write_pack(tmp_path, doc))
    stored = queue_items(na, na.PARTNER_QUEUE_PATH)
    assert [p["to"] for p in stored] == ["pat@example-rentals.com"] and s["appended"]["partners"] == 1 and "priority" not in stored[0]
    assert s["already_contacted"]["company_emailed"] == 1 and s["blocked"]["copy"] == 1                    # company_seen by name; the copy gate
    loaded = na.load_partner_queue()
    assert [p["to"] for p in loaded] == ["pat@example-rentals.com"] and loaded[0]["_order"][0] == 100.0 and loaded[0]["track"] == "partner"


def test_the_registry_is_written_600_in_the_shape_the_ceo_negotiator_loader_reads(irp, na, tmp_path, monkeypatch):
    install(monkeypatch, make_fls(na, audits={}))
    s = run(irp, write_pack(tmp_path))
    path = irp.registry_path()
    assert stat.S_IMODE(path.stat().st_mode) == 0o600 and path.parent == tmp_path / "state"
    reg = {r["name"]: r for r in json.loads(path.read_text())["buyers"]}
    email_row, sms_row = reg["Test Buyer - Example Homes LLC"], reg["Text Buyer"]
    assert email_row["email"] == "buyer@example-buyers.com" and email_row["channel"] == "email" and email_row["email_verdict"] == SAFE
    assert sms_row["email"] == "" and sms_row["phone"] == "(614) 555-0105" and sms_row["channel"] == "sms" and sms_row["email_verdict"] == CATCH
    for row in reg.values():
        assert {"name", "email", "market", "box", "outreach_class", "role", "phone", "channel", "email_verdict", "source", "added_at", "updated_at"} <= set(row)
    from engine import ceo_negotiator as ceo
    loaded = ceo.load_buyers()
    assert [b["email"] for b in loaded] == ["buyer@example-buyers.com"] and loaded[0]["box"] == "45211 fixers" and loaded[0]["market"] == "Cincinnati, OH"
    assert s["verified_buyers_loaded"] == 1 and s["registry"]["rows"] == 2


def test_add_buyer_upserts_a_live_reply_and_a_pack_never_overwrites_what_the_operator_typed(irp, na, tmp_path, monkeypatch, capsys):
    install(monkeypatch, make_fls(na, audits={}))
    pack = write_pack(tmp_path)
    reply = {"name": "Test Buyer - Example Homes LLC", "email": "buyer@example-buyers.com", "market": "Cincinnati, OH", "box": "45211 and 45238, 3 bed, any rehab"}
    newcomer = {"company": "Example Flips", "email": "flips@example-flips.com", "market": "Columbus, OH", "box": "43205 fixers"}
    assert irp.main(["--pack", str(pack), "--add-buyer", json.dumps(reply), "--add-buyer", json.dumps(newcomer), "--now", "2026-12-02T10:00:00"]) == 0
    reg = {r["email"] or r["phone"]: r for r in json.loads(irp.registry_path().read_text())["buyers"]}
    assert reg["buyer@example-buyers.com"]["box"] == "45211 and 45238, 3 bed, any rehab" and "box" in reg["buyer@example-buyers.com"]["operator_fields"]
    assert reg["flips@example-flips.com"]["email_verdict"] == "LIVE_REPLY" and reg["flips@example-flips.com"]["source"] == "operator"
    assert "flips@example-flips.com" not in {p["to"] for p in queue_items(na, na.PARTNER_QUEUE_PATH)}       # a reply is warm: never a cold note
    run(irp, pack)                                                                                           # the pack again: the typed box stays
    reg2 = {r["email"]: r for r in json.loads(irp.registry_path().read_text())["buyers"] if r["email"]}
    assert reg2["buyer@example-buyers.com"]["box"] == "45211 and 45238, 3 bed, any rehab"
    assert irp.main(["--pack", str(pack), "--add-buyer", "{not json"]) == 2
    assert irp.main(["--pack", str(pack), "--add-buyer", json.dumps({"name": "No Contact"})]) == 2
    assert irp.main(["--pack", str(pack), "--add-buyer", json.dumps({**newcomer, "outreach_class": "SIGNED_DEALS_ONLY", "email": "x@example-x.com"})]) == 0
    assert "x@example-x.com" not in {r["email"] for r in json.loads(irp.registry_path().read_text())["buyers"]}


def test_registry_merge_rules():
    sys.path.insert(0, str(ROOT / "scripts"))
    try:
        mod = importlib.import_module("import_research_pack")
    finally:
        sys.path.remove(str(ROOT / "scripts"))
    rows = [{"name": "A", "email": "a@example.com", "phone": "(513) 555-0100", "channel": "email", "box": "old", "email_verdict": SAFE}]
    sms_sighting = {"name": "A", "email": "", "phone": "(513) 555-0100", "channel": "sms", "box": "new box", "email_verdict": CATCH}
    assert mod.upsert(rows, [(sms_sighting, "pack")], "t") == {"updated": 1}
    assert rows[0]["email"] == "a@example.com" and rows[0]["channel"] == "email" and rows[0]["email_verdict"] == SAFE and rows[0]["box"] == "new box"
    upgrade = [{"name": "B", "email": "", "phone": "(513) 555-0120", "channel": "sms", "email_verdict": CATCH}]
    mod.upsert(upgrade, [({"name": "B", "email": "b@example.com", "phone": "(513) 555-0120", "channel": "email", "email_verdict": SAFE}, "pack")], "t")
    assert len(upgrade) == 1 and upgrade[0]["email"] == "b@example.com" and upgrade[0]["channel"] == "email"
    assert mod.upsert(upgrade, [({"name": "B", "email": "b@example.com", "phone": "(513) 555-0120", "channel": "email", "email_verdict": SAFE}, "pack")], "t") == {"unchanged": 1}


def test_a_bounce_drops_only_the_dead_address_and_never_deletes_a_buyer(irp, na, tmp_path, monkeypatch):
    """A hard bounce is not a stop request: the buyer, the phone and what the operator typed stay, and the dead address moves to
    email_bounced (so nothing pitches it). Only the true stop list (do-not-contact, an @domain, a stopped phone) removes a buyer."""
    install(monkeypatch, make_fls(na, audits={}))
    st = na.load_state()
    st["bounced"] = {a: "2026-12-01T10:00:00Z" for a in ("buyer@example-buyers.com", "mailonly@example-flips.com", "dead@example-dead2.com",
                                                          "gone@example-gone.com")}
    st["do_not_contact"] = ["@example-stopped.com"]
    na.save_state(st)
    typed = {"name": "Test Buyer", "email": "buyer@example-buyers.com", "market": "Cincinnati, OH", "box": "45211 fixers", "outreach_class": "STANDARD",
             "role": "CashBuyer", "phone": "(513) 555-0104", "channel": "email", "email_verdict": "LIVE_REPLY", "source": "operator", "added_at": "t",
             "updated_at": "t", "operator_fields": ["box", "email", "name", "phone"]}
    mail_only = {**typed, "name": "Mail Only", "email": "mailonly@example-flips.com", "phone": "", "operator_fields": ["email", "name"]}
    stopped = {**typed, "name": "Stopped Buyer", "email": "someone@example-stopped.com", "phone": "", "operator_fields": ["email", "name"]}
    irp.write_private_json(irp.registry_path(), {"buyers": [typed, mail_only, stopped]})
    doc = {**pack_doc(), "safe_listings": [], "sms_only_listings": [], "sms_only_buyers": [], "invalid_buyers": [],
           "safe_buyers": [buyer("Test Buyer - Example Homes LLC", "buyer@example-buyers.com"),        # the same dead address, the same phone
                           buyer("Dead Mail LLC", "dead@example-dead2.com", phone="")]}                   # a dead address and nothing else
    reply = {"name": "Gone Buyer", "email": "gone@example-gone.com", "market": "Columbus, OH", "box": "43205 duplexes"}
    pack = write_pack(tmp_path, doc)
    s = run(irp, pack, add_buyers=[reply])
    rows = {r["name"]: r for r in json.loads(irp.registry_path().read_text())["buyers"]}
    assert set(rows) == {"Test Buyer", "Mail Only", "Gone Buyer"} and s["registry"]["removed_stop_list"] == 1
    assert s["registry"]["email_bounced"] == 4 and s["registry"]["skipped_bounced"] == 1
    kept = rows["Test Buyer"]
    assert kept["email"] == "" and kept["email_bounced"] == "buyer@example-buyers.com" and kept["email_verdict"] == "BOUNCED" and kept["channel"] == "sms"
    assert kept["phone"] == "(513) 555-0104" and kept["box"] == "45211 fixers" and kept["operator_fields"] == ["box", "email", "name", "phone"]
    assert rows["Mail Only"]["email"] == "" and rows["Mail Only"]["channel"] == "none" and rows["Mail Only"]["email_bounced"] == "mailonly@example-flips.com"
    assert rows["Gone Buyer"]["email"] == "" and rows["Gone Buyer"]["box"] == "43205 duplexes" and rows["Gone Buyer"]["channel"] == "none"
    from engine import ceo_negotiator as ceo
    assert ceo.load_buyers() == [] and s["verified_buyers_loaded"] == 0                     # nothing pitches a dead address
    before = irp.registry_path().read_text()
    again = run(irp, pack, add_buyers=[reply])                                               # idempotent: no row added, nothing rewritten
    assert irp.registry_path().read_text() == before and again["registry"]["rows"] == 3 and "added" not in again["registry"]


def test_a_brokerage_site_that_could_not_be_read_waits_for_the_next_run_and_is_never_quarantined(irp, na, tmp_path, monkeypatch):
    """A live brokerage check whose site fetch failed (a time-out, an empty page) says nothing about the address: needs_verification,
    retried next run, never an address quarantine. A site that was read and names another brokerage is still quarantined."""
    unread = ("permanent", "pre-send gate [stale_brokerage]: e-mail domain example-realty.com doesn't match current brokerage 'Other Group'; "
                           "site unreadable (TimeoutError)")
    fake = install(monkeypatch, make_fls(na, audits={"123 Example St": evidence_for()}, refusals={"agent@example-realty.com": unread}))
    s = run(irp, write_pack(tmp_path), live_check=True)
    assert s["needs_verification"]["site_unverified"] == 1 and s["quarantined"] == 0 and not fake.calls["quarantine"] and not queue_items(na)
    s2 = run(irp, write_pack(tmp_path), live_check=True)                                    # not final: the next run asks again
    assert s2["needs_verification"]["site_unverified"] == 1 and fake.calls["audit"].count("123 Example St") == 2
    empty = ("permanent", unread[1].replace("site unreadable (TimeoutError)", "site empty / unreadable"))
    assert irp.refusal_code({}, empty) == "site_unverified" and irp.bucket_of("site_unverified", live=True) == "needs_verification"
    read = ("permanent", unread[1].replace("site unreadable (TimeoutError)", "site doesn't name the current brokerage"))
    fake2 = install(monkeypatch, make_fls(na, audits={"123 Example St": evidence_for()}, refusals={"agent@example-realty.com": read}))
    s3 = run(irp, write_pack(tmp_path), live_check=True)
    assert s3["blocked"]["stale_brokerage"] == 1 and fake2.calls["quarantine"][0][0]["scope"] == "address"


# -- texts ------------------------------------------------------------------------------------------------------------------------------
def test_catch_all_rows_go_to_the_sms_queue_and_a_stop_listed_phone_is_skipped(irp, na, tmp_path, monkeypatch):
    fake = install(monkeypatch, make_fls(na, audits={}))
    assert irp.main(["--pack", str(write_pack(tmp_path)), "--suppress-phone", "(614) 555-0103", "--reason", "test_stop", "--now", "2026-12-02T10:00:00"]) == 0
    assert "6145550103" in na.load_state()["do_not_contact_phones"]                                       # through suppress_global, into this test's state
    texted = [r for batch in fake.calls["sms"] for r in batch]
    assert {r["kind"] for r in texted} == {"listing", "buyer"}
    assert [r["street"] for r in texted if r["kind"] == "listing"] == ["321 Example Ave"]                   # 654 Sample Rd's phone is stopped
    assert all("5550103" not in r["phone"].replace("-", "").replace(" ", "") for r in texted) and all("$" not in r["text"] for r in texted)
    assert [r["phone"] for r in texted if r["kind"] == "buyer"] == ["(614) 555-0105"] and texted[0]["email"] == "catchall@example-homes.com"
    assert irp.main(["--pack", str(write_pack(tmp_path)), "--suppress-phone", "(614) 555-0109"]) == 2       # a stop needs a reason code


def test_an_indiana_text_carries_the_statutory_lines(irp, na, tmp_path, monkeypatch):
    fake = install(monkeypatch, make_fls(na, audits={}))
    doc = pack_doc()
    doc["sms_only_listings"] = [listing("147 Sample Ln", "agent9@example-homes.com", market="Indianapolis, IN", zip_="46201", verdict=CATCH, phone="(317) 555-0114")]
    run(irp, write_pack(tmp_path, doc))
    text = [r for batch in fake.calls["sms"] for r in batch if r["kind"] == "listing"][0]["text"]
    assert text.startswith(IN_SENTENCE)


# -- reruns and dry runs ----------------------------------------------------------------------------------------------------------------
def test_a_rerun_adds_nothing(irp, na, tmp_path, monkeypatch):
    refusals = {"second@example-realty.com": ("permanent", "pre-send gate [reo]: bank-owned")}
    fake = install(monkeypatch, make_fls(na, audits={"123 Example St": evidence_for(), "456 Sample Ave": evidence_for()}, refusals=refusals))
    pack = write_pack(tmp_path)
    first = run(irp, pack)
    assert first["appended"] == {"deals": 1, "partners": 1} and first["sms_only"]["total"] == 3 and first["quarantined"] == 1   # 2 listings + 1 buyer texted
    reg_before = irp.registry_path().read_text()
    calls_before = {k: len(v) for k, v in fake.calls.items()}
    second = run(irp, pack)
    assert second["appended"] == {"deals": 0, "partners": 0} and second["sms_only"]["total"] == 0 and second["eligible_now"] == {"deals": 0, "partners": 0}
    assert len(fake.calls["append"]) == calls_before["append"] and len(fake.calls["sms"]) == calls_before["sms"]
    assert len(fake.calls["quarantine"]) == calls_before["quarantine"]
    assert fake.calls["audit"][calls_before["audit"]:] == ["789 Test Rd"]          # a finished row spends no lookup; only the unconfirmed one is retried
    assert second["already_contacted"]["already_queued"] >= 2 and second["already_contacted"]["sms_queued_earlier"] == 3 and second["blocked"]["reo"] == 1
    assert second["needs_verification"]["no_listing_record"] == 1
    assert irp.registry_path().read_text() == reg_before and len(queue_items(na)) == 1
    ledger = irp.ledger_path().read_text()
    assert stat.S_IMODE(irp.ledger_path().stat().st_mode) == 0o600 and "Example" not in ledger and "@" not in ledger and "555" not in ledger


def test_dry_run_writes_nothing(irp, na, tmp_path, monkeypatch, capsys):
    fake = install(monkeypatch, make_fls(na, audits={"123 Example St": evidence_for()}))
    pack = write_pack(tmp_path)
    before = sorted(str(p.relative_to(tmp_path)) for p in tmp_path.rglob("*"))
    assert irp.main(["--pack", str(pack), "--dry-run", "--suppress-email", "stopme@example-x.com", "--reason", "test_stop", "--now", "2026-12-02T10:00:00"]) == 0
    after = sorted(str(p.relative_to(tmp_path)) for p in tmp_path.rglob("*"))
    assert after == before and not fake.calls["append"] and not fake.calls["sms"] and not fake.calls["quarantine"]
    out = capsys.readouterr().out
    assert "would append: deals 1, partners 1" in out and "eligible_now: deals 1, partners 1" in out and "dry run" in out
    assert "123 Example" not in out and "@" not in out and "555" not in out                                 # counts and codes only


def test_json_output_has_every_funnel_count(irp, na, tmp_path, monkeypatch, capsys):
    install(monkeypatch, make_fls(na, audits={"123 Example St": evidence_for()}))
    assert irp.main(["--pack", str(write_pack(tmp_path)), "--json", "--now", "2026-12-02T10:00:00"]) == 0
    s = json.loads(capsys.readouterr().out)
    for key in ("eligible_now", "appended", "sms_only", "blocked", "needs_verification", "already_contacted", "verified_buyers_loaded",
                "signed_deals_only_excluded"):
        assert key in s
    assert s["sms_only"] == {"listings": 2, "buyers": 1, "total": 3} and s["signed_deals_only_excluded"] == 2    # nothing stop-listed here


def test_offline_mode_spends_no_lookup_and_reads_only_the_verifier_cache(irp, na, tmp_path, monkeypatch):
    fake = install(monkeypatch, make_fls(na, audits={"123 Example St": evidence_for()}))
    s = run(irp, write_pack(tmp_path), offline=True)
    assert not fake.calls["audit"] and s["needs_verification"]["offline"] == 3 and not queue_items(na)
    verify = irp.cache_verifier(tmp_path / "missing.db")
    assert verify("someone@example.com")["provider"] == "offline_cache_miss" and verify("someone@example.com")["verdict"] == "UNVERIFIED_FAIL_CLOSED"


def test_without_free_lead_sourcing_nothing_is_queued_and_the_exit_code_says_so(irp, na, tmp_path, monkeypatch):
    monkeypatch.setitem(sys.modules, "engine.free_lead_sourcing", None)                    # an import of it now fails
    assert irp.main(["--pack", str(write_pack(tmp_path)), "--now", "2026-12-02T10:00:00"]) == 3
    assert not queue_items(na) and irp.registry_path().exists()                             # the registry still updates


# -- the markdown pack --------------------------------------------------------------------------------------------------------------------
MD = """### TABLE 1: listings

| Market | Address | ZIP | Beds/Baths | SqFt | YearBuilt | AskingPrice | DOM | PriceCutCount | SellerType_Signal | Estimated_Conservative_ARV | ListingAgent_Name | Brokerage | Agent_Verified_Email | Agent_Phone | Source_URL |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| Cincinnati, OH | 123 Example St | 45211 | 3/1 | 1,200 | 1925 | $120,000 | 90 | 1 | vacant | $190,000-$210,000 | Test Agent | Example Realty | agent@example-realty.com | (513) 555-0101 | https://example.com/a |
| Indianapolis, IN | 789 Test Rd | 46201 | 2/2 (Duplex) | 1,500 | 1928 | $95,000 | 120+ | 2 | tired landlord | $150,000-$165,000 | Third Agent | Example Realty | catchall@example-homes.com | (317) 555-0112 | https://example.com/b |
| Columbus, OH | 456 Sample Ave | 43205 | 3/1 | 1,100 | 1940 | $90,000 | 60 | 0 | estate | $140,000-$150,000 | Dead Agent | Example Realty | dead@example-dead.com | (614) 555-0111 | https://example.com/c |

### TABLE 2: buyers

| Market | Contact_or_Company | Role | Target_ZIPs_or_Box | Verified_Email | Phone | Website_or_Evidence |
| --- | --- | --- | --- | --- | --- | --- |
| Cincinnati, OH | Test Buyer - Example Homes LLC | CashBuyer | 45211 fixers | buyer@example-buyers.com | (513) 555-0104 | https://example.com/d |
| Columbus, OH | Signed Buyer Co | CashBuyer | any | signed@example-capital.com | (614) 555-0106 | https://example.com/e |
| Columbus, OH | Text Buyer | FlipAgent | 43205 | UNVERIFIED | (614) 555-0105 | https://example.com/f |

### TABLE 3: title

| Market | TitleCompany | Investor_Contact_Name | Email | Phone | Handles_Assignments | Handles_DoubleClose | Upfront_Search_Fee_Policy | Avg_Turnaround_Days | Source_URL |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| Cincinnati, OH (Hamilton County) | Example Title | Test Closer | closer@example-title.com | (513) 555-0109 | Yes | Yes | None | 10 | https://example.com/g |
"""
VERDICTS = {"agent@example-realty.com": SAFE, "catchall@example-homes.com": CATCH, "dead@example-dead.com": INVALID, "buyer@example-buyers.com": SAFE,
            "signed@example-capital.com": SAFE, "closer@example-title.com": CATCH}


def test_a_markdown_pack_parses_its_three_tables_and_buckets_rows_like_verify_dec2_pack(irp, monkeypatch):
    monkeypatch.setattr(irp.vdp, "SIGNED_ONLY", ("signed buyer co",))
    seen = []
    sec = irp.sections_from_markdown(MD, verify=lambda e: seen.append(e) or check(e, VERDICTS[e]))
    assert sorted(seen) == sorted(VERDICTS)                                                     # each address checked once
    assert [r["Address"] for r in sec["safe_listings"]] == ["123 Example St"] and sec["safe_listings"][0]["compliance_flag"] == "OH_ORC_5301_95_12PT_PRECONTRACT"
    assert [r["Address"] for r in sec["sms_only_listings"]] == ["789 Test Rd"] and sec["sms_only_listings"][0]["compliance_flag"] == "IN_IC_32_21_16_5_VERBATIM_LEAD"
    assert [r["Address"] for r in sec["invalid_listings"]] == ["456 Sample Ave"]
    assert {r["Contact_or_Company"]: r["outreach_class"] for r in sec["safe_buyers"]} == {"Test Buyer - Example Homes LLC": "STANDARD", "Signed Buyer Co": "SIGNED_DEALS_ONLY"}
    assert [r["Contact_or_Company"] for r in sec["sms_only_buyers"]] == ["Text Buyer"] and sec["sms_only_buyers"][0]["email_checks"] == []
    assert len(sec["title_rails"]) == 1 and sec["title_rails"][0]["email_verdict"] == CATCH
    with pytest.raises(irp.InputError):
        irp.sections_from_markdown("no tables here\n", verify=lambda e: check(e, SAFE))


def test_a_markdown_pack_imports_end_to_end(irp, na, tmp_path, monkeypatch):
    monkeypatch.setattr(irp.vdp, "SIGNED_ONLY", ("signed buyer co",))
    monkeypatch.setattr(irp.ev, "verify", lambda email, cache_path=None: check(email, VERDICTS[email]))
    fake = install(monkeypatch, make_fls(na, audits={"123 Example St": evidence_for()}))
    md = tmp_path / "wave2_pack.md"
    md.write_text(MD)
    assert irp.main(["--pack", str(md), "--now", "2026-12-02T10:00:00"]) == 0
    assert [i["street"] for i in queue_items(na)] == ["123 Example St"]
    assert [p["to"] for p in queue_items(na, na.PARTNER_QUEUE_PATH)] == ["buyer@example-buyers.com"]
    assert {r.get("street") or r.get("name") for b in fake.calls["sms"] for r in b} == {"789 Test Rd", "Text Buyer"}


def test_helpers_read_the_pack_cells():
    sys.path.insert(0, str(ROOT / "scripts"))
    try:
        mod = importlib.import_module("import_research_pack")
    finally:
        sys.path.remove(str(ROOT / "scripts"))
    assert mod.money_all("$150,000-$175,000") == [150_000, 175_000] and mod.money_all("$95.9K") == [95_900] and mod.money_all("n/a") == []
    assert mod.sqft_of("2,262-3,393 (feed conflict)") == (3393, True) and mod.sqft_of("1,200") == (1200, False) and mod.sqft_of("") == (None, False)
    assert mod.days_listed("44-45") == 45 and mod.days_listed("120+") == 120 and mod.days_listed("") is None
    assert mod.units_of("2/2 (Duplex)") == 2 and mod.units_of("3/1") == 1 and mod.units_of("triplex") == 3
    assert mod.units_of("6/6", "6-unit, tired landlord") == 6 and mod.units_of("12 units") == 12 and mod.units_of("5 unit rooms") == 1
    assert mod.units_of("4 units") == 4 and mod.units_of("3 units, as-is") == 3 and mod.units_of("two family") == 2 and mod.units_of("2 unit rooms") == 1
    pol = types.SimpleNamespace(policy=lambda: {"price_min": 70_000, "price_max": 200_000, "min_dom": 30, "units_max": 2})
    assert mod.listing_screen(pol) == {"price_min": 70_000, "price_max": 200_000, "min_dom": 30, "units_max": 2}
    assert mod.listing_screen(types.SimpleNamespace(policy=lambda: {}, MAX_UNITS=3))["units_max"] == 3                  # the module constant, if any
    assert mod.listing_screen(types.SimpleNamespace(policy=lambda: {"units_max": 6}))["units_max"] == 4                 # never widened past 4
    assert mod.listing_screen(None) == mod.SCREEN_FALLBACK
    screen = dict(mod.SCREEN_FALLBACK)
    assert mod.screen_problem({"AskingPrice": "$150,000", "DOM": "90", "PriceCutCount": "0", "Beds/Baths": "8/6", "SellerType_Signal": "8-unit"}, screen) == ("blocked", "policy_units")
    assert mod.screen_problem({"AskingPrice": "$150,000", "DOM": "20", "PriceCutCount": "1", "Beds/Baths": "3/1"}, screen) is None      # a cut makes up for days
    assert mod.screen_problem({"AskingPrice": "$150,000", "DOM": "20", "PriceCutCount": "0", "Beds/Baths": "3/1"}, screen) == ("blocked", "policy_dom")
    assert mod.street_of("123 Example St, Cincinnati") == "123 Example St" and mod.street_of("Example St") == ""
    assert mod.split_contact("Test Buyer - Example Homes LLC") == ("Test Buyer", "Example Homes LLC") and mod.split_contact("Text Buyer") == ("Text Buyer", "")
    assert mod.refusal_code({}, None) is None and mod.refusal_code({}, ("permanent", "pre-send gate [reo]: x")) == "reo"
    assert mod.refusal_code({}, ("permanent", "already written to (address or street found in sent mail)")) == "already_written"
    assert mod.refusal_code({}, ("permanent", "already written to (the same company was e-mailed from some mailbox)")) == "company_emailed"
    assert mod.bucket_of("company_emailed", live=False) == "already_contacted" and mod.bucket_of("time_of_day", live=False) == "eligible"
    assert mod.bucket_of("stale_brokerage", live=False) == "needs_verification" and mod.bucket_of("stale_brokerage", live=True) == "quarantine"
    assert mod.bucket_of("mx_unavailable", live=True) == "eligible" and mod.bucket_of("copy", live=True) == "blocked"
    key = mod.hashed("listing", "123 example", "45211", "agent@example-realty.com")
    assert len(key) == 16 and "example" not in key


# -- queue_ops pacing ---------------------------------------------------------------------------------------------------------------------
def test_queue_ops_pacing_prints_the_table_and_applies_only_when_asked(na, monkeypatch, capsys):
    sys.path.insert(0, str(ROOT / "scripts"))
    try:
        qo = importlib.import_module("queue_ops")
    finally:
        sys.path.remove(str(ROOT / "scripts"))
    applied = []
    fake = types.ModuleType("engine.free_lead_sourcing")
    fake.pacing_status = lambda now: [{"account": "pool1", "mode": "cold", "desired_cap": 18, "sender_cap": 20, "enforced": False, "held": None},
                                      {"account": "pool2", "mode": "reply_only", "desired_cap": 0, "sender_cap": 2, "enforced": True, "held": "auto-pacing"}]
    fake.apply_pacing = lambda now, dry=False: applied.append(dry) or {"holds_added": ["pool3"], "holds_removed": [], "dry": dry}
    monkeypatch.setitem(sys.modules, "engine.free_lead_sourcing", fake)
    assert qo.main(["pacing"]) == 0
    out = capsys.readouterr().out.splitlines()
    assert out[0].split() == ["account", "mode", "desired_cap", "sender_cap", "enforced", "held"] and out[1].split()[:5] == ["pool1", "cold", "18", "20", "no"]
    assert applied == []
    assert qo.main(["pacing", "--apply", "--dry-run"]) == 0 and applied == [True] and "(dry run) would apply: holds_added=" in capsys.readouterr().out
    assert qo.main(["pacing", "--dry-run"]) == 0 and applied == [True, True]                  # --dry-run alone previews the plan, never writes
    capsys.readouterr()
    assert qo.main(["pacing", "--apply"]) == 0 and applied == [True, True, False] and "\napplied: holds_added=" in capsys.readouterr().out
    assert qo.main(["pacing", "--json"]) == 0 and applied == [True, True, False]
    shown = json.loads(capsys.readouterr().out)
    assert shown["status"][1]["account"] == "pool2" and shown["applied"] is None
    fake.pacing_status = lambda now: (_ for _ in ()).throw(NameError("a constant the module lacks"))
    assert qo.main(["pacing"]) == 2 and "NameError" in capsys.readouterr().err                # a bug there is one plain line, never a traceback
    monkeypatch.setitem(sys.modules, "engine.free_lead_sourcing", None)
    assert qo.main(["pacing"]) == 2


# -- the sniper's opener -----------------------------------------------------------------------------------------------------------------
def test_the_sniper_stages_the_shared_touch1_copy_and_falls_back_to_its_own(na, monkeypatch):
    ls = lsn()
    monkeypatch.setattr(ls, "na", na)
    shared = types.ModuleType("engine.free_lead_sourcing")
    asked = []
    shared.touch1_listing_body = lambda c: asked.append(dict(c)) or (f"Hi {c['agent_name'].split()[0]},\n\nI'm an investor buying {c['street']} as a principal. "
                                                                    f"(1) Is it vacant? (2) What does the seller need to net?\n\n{TAIL}")
    monkeypatch.setitem(sys.modules, "engine.free_lead_sourcing", shared)
    tail = ls.sign_off(SN_Q)
    oh = ls.candidate_item(lrow(), ["BOM"], ls.agent_of(lrow()), tail, SN_NOW)
    assert oh["sniper"]["copy"] == "touch1" and "What does the seller need to net?" in oh["body"] and "back on the market" not in oh["body"]
    assert asked[0] == {"agent_name": "Jordan Agent", "street": "12 Fixer St", "city": "Columbus", "state": "OH", "zip": "43205"}
    assert na.copy_problems(na.clean_footer(oh["body"])) == [] and oh["boost"] == 110 and oh["id"].startswith("SN-20261130-OH-43205-")
    ind = ls.candidate_item(lrow(state="IN", city="Indianapolis"), ["BOM"], ls.agent_of(lrow()), tail, SN_NOW)
    assert ind["sniper"]["copy"] == "touch1" and IN_SENTENCE in ind["body"]                                   # the statutory lines are added when missing
    ls.candidate_item(lrow(property_type="land"), ["BOM", "LAND"], ls.agent_of(lrow()), tail, SN_NOW)
    assert asked[-1]["property_class"] == "land"
    fl = lrow(state="FL", city="Jacksonville", zip="32209", attorney_cleared=True)                         # a target the operator cleared (FL needs it)
    assert ls.candidate_item(fl, ["BOM"], ls.agent_of(lrow()), tail, SN_NOW)["sniper"]["copy"] == "touch1"     # judged on its text, not on the item rule
    assert ls.candidate_item({**fl, "attorney_cleared": False}, ["BOM"], ls.agent_of(lrow()), tail, SN_NOW)["sniper"]["copy"] == "sniper"
    shared.touch1_listing_body = lambda c: f"Hi there,\n\nIs {c['street']} still available at $150,000?\n\n{TAIL}"    # a price: fails the copy rule
    priced = ls.candidate_item(lrow(), ["BOM"], ls.agent_of(lrow()), tail, SN_NOW)
    assert priced["sniper"]["copy"] == "sniper" and "is back on the market" in priced["body"] and "$" not in priced["body"]
    monkeypatch.setitem(sys.modules, "engine.free_lead_sourcing", None)                                    # the module can't load
    fallback = ls.candidate_item(lrow(), ["DROP15"], ls.agent_of(lrow()), tail, SN_NOW)
    assert fallback["sniper"]["copy"] == "sniper" and "the price just came down" in fallback["body"]


def test_a_pack_that_names_only_the_city_gets_the_pilot_state():
    import import_research_pack as irp

    assert irp.with_market_state({"Market": "Columbus"})["Market"] == "Columbus, OH"
    assert irp.with_market_state({"Market": "Indianapolis"})["Market"] == "Indianapolis, IN"
    assert irp.with_market_state({"Market": "Cincinnati, OH"})["Market"] == "Cincinnati, OH"
    assert irp.with_market_state({"Market": "Toledo"})["Market"] == "Toledo"
