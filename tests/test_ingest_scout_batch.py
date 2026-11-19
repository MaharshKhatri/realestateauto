"""scripts/ingest_scout_batch.py: overnight scout drops -> a verified sealed-note file and an audit report (2026-11-19).

Offline: no DNS (a resolver is injected), no real database (a temp SQLite file with the four tables the script reads). All
numbers are invented."""
from __future__ import annotations

import json
import os
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from agents.scrapers import njgis_client
from engine import lead_seed
from engine import state_rules as sr
from scripts import ingest_scout_batch as ing
from tests.test_command_center import setup_paths  # noqa: F401 - pytest fixture
from tests.test_gmail_autopilot import live  # noqa: F401 - pytest fixture

AGENT_EMAIL = "pat@brokerage.example"
AGENT_PHONE = "(813) 555-0100"
BUYER_EMAIL = "jordan@examplehomebuyers.example"


def deal(**kw):
    d = {"address": "1234 Palm Ave", "city": "Tampa", "state": "FL", "zip": "33605", "county": "Hillsborough",
         "ask": 215000, "mls_number": "T3500001", "arv": 330000, "rehab": 45000, "max_offer": 150000, "offer": 170000,
         "fee": 20000, "sqft": 1450, "beds": 3, "baths": 2, "year_built": 1962, "taxes": 3800, "units": 1, "vacant": True,
         "dom": 95, "flood": 3, "agent_name": "Pat Example", "agent_email": AGENT_EMAIL, "agent_phone": AGENT_PHONE,
         "risk_flags": ["septic"], "source_url": "https://example.com/listing/1", "notes": "estate sale, as-is", "comps": 4}
    d.update(kw)
    return {k: v for k, v in d.items() if v is not None}


def buyer(**kw):
    b = {"name": "Jordan Example", "org": "Example Home Buyers LLC", "email": BUYER_EMAIL, "phone": "(732) 555-0111",
         "state": "NJ", "county": "Middlesex", "kind": "flipper", "source_url": "https://example.com/about"}
    b.update(kw)
    return {k: v for k, v in b.items() if v is not None}


def no_dns(addr):
    return None


def run_items(deals=(), buyers=(), *, known=None, dns=no_dns):
    raws = [ing.Raw("buyer", "buyers_batch1.json", b) for b in buyers] + [ing.Raw("deal", "deals_batch1.json", d) for d in deals]
    return ing.ingest(raws, known=known, dns_check=dns, ask_cap=900000)


def verdict_at(offer, spread=20000, **kw):
    d = deal(max_offer=offer - spread, offer=offer, fee=None, **kw)
    return sr.verify_deal({k: d[k] for k in ("state", "address", "city", "county", "zip", "ask", "arv", "rehab", "max_offer",
                                             "offer", "taxes", "comps") if k in d})


def make_db(path: Path, streets=(), emails=(), bounced=()):
    con = sqlite3.connect(path)
    con.executescript("CREATE TABLE properties (id INTEGER PRIMARY KEY, street_address TEXT, zip_code TEXT, city TEXT);"
                      "CREATE TABLE leads (id INTEGER PRIMARY KEY, property_id INTEGER);"
                      "CREATE TABLE firm_targets (id INTEGER PRIMARY KEY, email TEXT);"
                      "CREATE TABLE swarm_state (key TEXT PRIMARY KEY, value_json TEXT);")
    for i, (street, z, city) in enumerate(streets, 1):
        con.execute("INSERT INTO properties VALUES (?,?,?,?)", (i, street, z, city))
        con.execute("INSERT INTO leads (property_id) VALUES (?)", (i,))
    con.execute("INSERT INTO properties VALUES (999, '77 PARCEL ONLY RD', '33605', 'TAMPA')")        # a parcel with no lead
    for e in emails:
        con.execute("INSERT INTO firm_targets (email) VALUES (?)", (e,))
    con.execute("INSERT INTO swarm_state VALUES ('bounced_emails', ?)", (json.dumps({"emails": list(bounced)}),))
    con.commit()
    con.close()
    return path


# -- deals ------------------------------------------------------------------------------------------------------
def test_a_good_florida_deal_is_accepted_as_an_upsert_lead_item():
    out = run_items([deal()])
    r = out.results[0]
    assert r.ok, r.reasons
    spec = out.items[0]["upsert_lead"]
    assert (spec["address"], spec["city"], spec["county"], spec["state"], spec["zip"]) == (
        "1234 Palm Ave", "Tampa", "Hillsborough", "FL", "33605")
    assert (spec["list_price"], spec["arv"], spec["est_rehab"], spec["max_seller_offer"]) == (215000, 330000, 45000, 150000)
    assert spec["mls_number"] == "T3500001" and spec["agent_email"] == AGENT_EMAIL and spec["agent_phone"] == "8135550100"
    assert spec["sqft"] == 1450 and spec["risk_flags"] == ["septic"] and spec["human_only"] is True
    assert "scout batch" in spec["notes"] and "estate sale" in spec["notes"]
    assert r.numbers["roi_at_offer"] >= 0.18 and r.numbers["spread"] == 20000 and r.numbers["buyer_max"] > 0


@pytest.mark.parametrize("state,zip5,county,city", [("IL", "60601", "Cook", "Chicago"),
                                                    ("OK", "73101", "Oklahoma", "Oklahoma City"),
                                                    ("SC", "29401", "Charleston", "Charleston")])
def test_blocked_states_are_rejected_without_pricing(state, zip5, county, city):
    out = run_items([deal(state=state, zip=zip5, county=county, city=city)])
    assert not out.results[0].ok and out.items == []
    assert any("is blocked" in x for x in out.results[0].reasons)


def test_a_state_outside_the_supported_list_is_rejected():
    out = run_items([deal(state="CA", zip="90001", county="Los Angeles", city="Los Angeles")])
    r = out.results[0]
    assert not r.ok and r.hand_handled and any("HAND-HANDLED" in x for x in r.reasons)      # a real state, no profile
    assert out.items == []                                                                   # never reaches the note


def test_a_zip_that_names_another_state_is_rejected():
    out = run_items([deal(zip="07644")])                  # a New Jersey ZIP on a Florida deal
    assert not out.results[0].ok and any("disagree" in x for x in out.results[0].reasons)


def test_roi_of_17_9_percent_is_rejected_with_the_numbers():
    # the waterfall steps down to a $5,000 fee, so the 18% edge is where even that last step misses
    lo, hi = 100000, 400000                               # ROI falls as the price rises: find the dollar where it is 17.9%
    while hi - lo > 1:
        mid = (lo + hi) // 2
        if verdict_at(mid, 5000).numbers["roi_at_offer"] > 0.179:
            lo = mid
        else:
            hi = mid
    roi = verdict_at(hi, 5000).numbers["roi_at_offer"]
    assert 0.1785 < roi < 0.1795
    out = run_items([deal(offer=hi, max_offer=hi - 5000, fee=None)])
    r = out.results[0]
    assert not r.ok and r.fee_only and any("fee_below_floor" in x and "17.9% ROI" in x for x in r.reasons)
    report = ing.build_report(out)
    assert "ROI 17.9%" in report and "spread 5,000" in report and "buyer_max" in report
    assert "fee_below_floor (even the minimum fee does not clear; every other check passed): 1" in report


def test_a_spread_under_the_5k_minimum_is_rejected_and_15k_now_clears():
    out = run_items([deal(max_offer=150000, offer=154999, fee=None)])
    r = out.results[0]
    assert not r.ok and r.fee_only and any(x.startswith("fee_below_floor") and "5,000 minimum" in x for x in r.reasons)
    ok = run_items([deal(max_offer=150000, offer=165000, fee=None)]).results[0]       # a 15,000 fee was a reject at 20,000
    assert ok.ok and ok.fee_tier == 15000
    assert "fee tier $15,000" in ok.item["upsert_lead"]["notes"]


def test_a_duplicate_in_the_batch_is_rejected_but_the_first_stays():
    out = run_items([deal(), deal(address="1234 PALM AVENUE", mls_number="T9")])
    assert [r.ok for r in out.results] == [True, False]
    assert "duplicate of D1 in this batch" in out.results[1].reasons[0] and len(out.items) == 1


def test_a_street_already_a_lead_is_duplicate_of_existing_and_a_parcel_alone_is_not(tmp_path):
    known = ing.load_known(make_db(tmp_path / "w.db", streets=[("1234 PALM AVE", "33605", "TAMPA")]))
    assert known.checked and "1 lead streets" in known.status
    out = run_items([deal(), deal(address="77 Parcel Only Rd", mls_number="T2")], known=known)
    assert not out.results[0].ok and out.results[0].reasons[0].startswith("duplicate_of_existing")
    assert out.results[1].ok                               # in the parcel table, never a lead


def test_no_database_is_said_in_the_report():
    out = run_items([deal()])
    assert "no database: duplicates against live leads not checked" in ing.build_report(out)
    assert not ing.load_known(None).checked and "not found" in ing.load_known(Path("/nowhere/w.db")).status


@pytest.mark.parametrize("flag", ["do_not_contact", "hard_pass", "Hard Pass"])
def test_a_do_not_contact_or_hard_pass_flag_rejects(flag):
    out = run_items([deal(risk_flags=["septic", flag])])
    assert not out.results[0].ok and any("never contact" in x for x in out.results[0].reasons)


def test_an_ask_of_zero_or_above_the_cap_is_rejected():
    zero = run_items([deal(ask=0)]).results[0]
    big = run_items([deal(ask=1250000)]).results[0]
    assert not zero.ok and any("ask is zero or below" in x for x in zero.reasons)
    assert not big.ok and any("above the market cap 900,000" in x for x in big.reasons)


def test_a_deal_with_no_agent_contact_is_rejected_and_a_bad_email_keeps_the_phone():
    none = run_items([deal(agent_email=None, agent_phone=None)]).results[0]
    assert not none.ok and any("no usable agent contact" in x for x in none.reasons)
    role = run_items([deal(agent_email="info@brokerage.example")])
    r = role.results[0]
    assert r.ok and "agent_email" not in role.items[0]["upsert_lead"] and role.items[0]["upsert_lead"]["agent_phone"] == "8135550100"
    assert any("dropped, phone kept" in w for w in r.warnings)
    both = run_items([deal(agent_email="info@brokerage.example", agent_phone=None)]).results[0]
    assert not both.ok and any("no usable agent contact" in x and "role" in x for x in both.reasons)


def test_a_dead_domain_or_bounced_agent_email_is_dropped():
    dead = run_items([deal()], dns=lambda e: "the domain doesn't exist").items[0]["upsert_lead"]
    assert "agent_email" not in dead
    known = ing.Known(bounced={AGENT_EMAIL})
    assert "agent_email" not in run_items([deal()], known=known).items[0]["upsert_lead"]


def test_missing_required_keys_and_unknown_keys():
    r = run_items([deal(county=None, arv=None, bogus="x")]).results[0]
    assert not r.ok and "missing required key: county" in r.reasons and "missing required key: arv" in r.reasons
    assert any("1 unknown key(s) ignored" in w for w in r.warnings) and not any("bogus" in w for w in r.warnings)
    assert "arv must be above zero" not in r.reasons                  # the stock verify line is not repeated
    assert not run_items([deal(max_offer=None, offer=None)]).results[0].ok
    assert "missing required key: max_offer or offer" in run_items([deal(max_offer=None, offer=None)]).results[0].reasons


def test_every_ingested_deal_is_human_only_whatever_the_batch_says():
    for st, zip_code, city, county in (("FL", "33605", "Tampa", "Hillsborough"), ("TX", "75201", "Dallas", "Dallas"),
                                       ("OH", "43215", "Columbus", "Franklin"), ("NC", "27601", "Raleigh", "Wake")):
        d = deal(state=st, zip=zip_code, city=city, county=county, human_only=False)
        out = run_items([d])
        assert out.results[0].ok, (st, out.results[0].reasons)
        assert out.items[0]["upsert_lead"]["human_only"] is True, st
        assert any("human_only forced on" in w for w in out.results[0].warnings), st
    assert run_items([deal(human_only=True)]).items[0]["upsert_lead"]["human_only"] is True
    assert run_items([deal()]).items[0]["upsert_lead"]["human_only"] is True


def test_the_note_says_outreach_is_not_cleared_outside_nj_and_ny():
    for st, zip_code, city, county in (("FL", "33605", "Tampa", "Hillsborough"), ("TX", "75201", "Dallas", "Dallas"),
                                       ("GA", "30301", "Atlanta", "Fulton"), ("OH", "43215", "Columbus", "Franklin"),
                                       ("IN", "46204", "Indianapolis", "Marion"), ("NC", "27601", "Raleigh", "Wake")):
        note = run_items([deal(state=st, zip=zip_code, city=city, county=county)]).items[0]["upsert_lead"]["notes"]
        assert "outreach_cleared false" in note, st
    assert "market the contract only" in run_items([deal(state="NC", zip="27601", city="Raleigh", county="Wake")]
                                                   ).items[0]["upsert_lead"]["notes"]
    assert "market the contract only" not in run_items([deal()]).items[0]["upsert_lead"]["notes"]


# -- buyers -----------------------------------------------------------------------------------------------------
def test_a_good_buyer_becomes_a_firm_target_and_comes_before_the_deals():
    out = run_items([deal()], [buyer(counties=["Union", "Essex"])])
    assert list(out.items[0]) == ["firm_target"] and list(out.items[1]) == ["upsert_lead"]
    t = out.items[0]["firm_target"]
    assert (t["email"], t["name"], t["org"], t["phone"], t["county"], t["kind"], t["stream"]) == (
        BUYER_EMAIL, "Jordan Example", "Example Home Buyers LLC", "7325550111", "Middlesex", "flipper", "s1")
    assert t["source"] == "https://example.com/about"
    assert t["data"] == {"state": "NJ", "county": "Middlesex", "counties": ["Middlesex", "Union", "Essex"],
                         "partner_ok": 1, "cash_buyer": 1}


def test_buyer_defaults_never_invent_an_org_or_an_email():
    out = run_items(buyers=[buyer(org=None, email=None, kind=None, state=None, source_url=None)])
    r = out.results[0]
    assert not r.ok and any("needs an org" in x for x in r.reasons)          # a phone alone, no org
    out = run_items(buyers=[buyer(email=None, kind=None, state=None, source_url=None)])
    t = out.items[0]["firm_target"]
    assert t["email"] is None and t["kind"] == "flipper" and t["source"] == "scout batch" and t["data"]["state"] == "NJ"
    assert any("NJ assumed" in w for w in out.results[0].warnings)
    assert not run_items(buyers=[buyer(name=None)]).results[0].ok
    assert not run_items(buyers=[buyer(email=None, phone=None)]).results[0].ok


@pytest.mark.parametrize("email,why", [("info@examplehomebuyers.example", "role"), ("jordan@aol.com", "blocked-domain"),
                                       ("agent@coldwellbankermoves.com", "retired"), ("sales@example.org", "role"),
                                       ("not-an-email", "not a valid address")])
def test_role_inbox_aol_retired_and_malformed_buyer_emails_are_rejected(email, why):
    out = run_items(buyers=[buyer(email=email, phone=None)])
    assert not out.results[0].ok and any(why in x for x in out.results[0].reasons)


def test_a_dead_domain_buyer_is_rejected_by_the_injected_resolver_and_cant_tell_never_rejects():
    resolver = lambda e: "the domain doesn't exist" if e.endswith("@deadco.example") else None  # noqa: E731
    bad = run_items(buyers=[buyer(email="a@deadco.example", phone=None)], dns=resolver).results[0]
    assert not bad.ok and any("failed DNS" in x for x in bad.reasons)
    assert run_items(buyers=[buyer(email="a@liveco.example", phone=None)], dns=resolver).results[0].ok
    assert run_items(buyers=[buyer(email="a@deadco.example", phone=None)], dns=None).results[0].ok     # --no-dns


def test_a_bad_buyer_email_with_a_phone_and_org_keeps_the_phone_only_target():
    out = run_items(buyers=[buyer(email="info@examplehomebuyers.example")])
    t = out.items[0]["firm_target"]
    assert out.results[0].ok and t["email"] is None and t["phone"] == "7325550111"
    assert any("dropped, phone and org kept" in w for w in out.results[0].warnings)


def test_buyers_are_deduped_in_the_batch_and_against_known_targets_and_bounces(tmp_path):
    out = run_items(buyers=[buyer(), buyer(email=BUYER_EMAIL.upper(), name="Other")])
    assert [r.ok for r in out.results] == [True, False] and "duplicate of B1 in this batch" in out.results[1].reasons[0]
    known = ing.load_known(make_db(tmp_path / "w.db", emails=[BUYER_EMAIL], bounced=["gone@flip.example"]))
    dup = run_items(buyers=[buyer()], known=known).results[0]
    assert not dup.ok and dup.reasons[0].startswith("duplicate_of_existing")
    bounced = run_items(buyers=[buyer(email="gone@flip.example", phone=None)], known=known).results[0]
    assert not bounced.ok and any("bounced before" in x for x in bounced.reasons)


def test_a_buyer_in_a_blocked_state_or_with_a_builder_kind_is_rejected():
    assert any("is blocked" in x for x in run_items(buyers=[buyer(state="IL")]).results[0].reasons)
    assert any("not a buyer kind" in x for x in run_items(buyers=[buyer(kind="roofer")]).results[0].reasons)
    assert run_items(buyers=[buyer(kind="Investor Agent")]).items[0]["firm_target"]["kind"] == "investor_agent"


# -- schema detection, determinism, files ------------------------------------------------------------------------
def write(p: Path, name: str, data) -> None:
    (p / name).write_text(json.dumps(data))


def test_both_schemas_are_detected_by_file_name_and_by_content(tmp_path):
    write(tmp_path, "deals_batch1.json", [deal()])                                               # name: deals
    write(tmp_path, "buyers_batch1.json", {"buyers": [buyer()]})                                 # name + object
    write(tmp_path, "tonight.json", {"deals": [deal(address="9 Oak St", mls_number="T5")], "buyers": [buyer(email="b@flip.example", org="Flip Co")]})
    write(tmp_path, "mixed.json", [deal(address="5 Elm St", mls_number="T6"), buyer(email="c@flip.example", org="Third Co")])  # content
    write(tmp_path, "empty.json", {"note": "nothing here"})
    out = ing.run(tmp_path, dry_run=True, dns=False, db_path=None, echo=None)
    kinds = [(r.kind, r.file) for r in out.results]
    assert kinds.count(("deal", "deals_batch1.json")) == 1 and kinds.count(("buyer", "buyers_batch1.json")) == 1
    assert ("deal", "tonight.json") in kinds and ("buyer", "tonight.json") in kinds
    assert ("deal", "mixed.json") in kinds and ("buyer", "mixed.json") in kinds
    assert sum(r.kind == "deal" for r in out.results) == 3 and sum(r.kind == "buyer" for r in out.results) == 3
    assert any("empty.json" in w for w in out.warnings)


def test_output_is_deterministic_and_idempotent_and_never_reads_its_own_files(tmp_path):
    write(tmp_path, "deals_batch1.json", [deal(), deal(address="22 Bay St", mls_number="T7", agent_email="x@flip.example")])
    write(tmp_path, "buyers_batch1.json", [buyer(), buyer(email="info@x.example", phone=None, name="Role")])
    kw = dict(dns=False, db_path=None, echo=None)
    ing.run(tmp_path, **kw)
    note, rep = (tmp_path / "note_overnight.json").read_bytes(), (tmp_path / "ingest_report.md").read_bytes()
    ing.run(tmp_path, **kw)
    assert (tmp_path / "note_overnight.json").read_bytes() == note and (tmp_path / "ingest_report.md").read_bytes() == rep
    items = json.loads(note)
    assert [list(i)[0] for i in items] == ["firm_target", "upsert_lead", "upsert_lead"]
    assert "Items read: 4" in rep.decode()                      # the note and the report were not read back as input


def test_dry_run_writes_nothing_and_the_cli_exit_codes(tmp_path, capsys):
    write(tmp_path, "deals_batch1.json", [deal()])
    assert ing.main(["--dir", str(tmp_path), "--dry-run", "--no-dns", "--no-db"]) == 0
    assert not (tmp_path / "note_overnight.json").exists() and "dry run" in capsys.readouterr().out
    assert ing.main(["--dir", str(tmp_path), "--no-dns", "--no-db"]) == 0
    assert json.loads((tmp_path / "note_overnight.json").read_text())[0]["upsert_lead"]["state"] == "FL"
    assert ing.main(["--dir", str(tmp_path / "missing")]) == 2
    (tmp_path / "broken.json").write_text("{not json")
    assert ing.main(["--dir", str(tmp_path), "--no-dns", "--no-db"]) == 2
    assert "broken.json" in capsys.readouterr().err
    (tmp_path / "broken.json").unlink()
    empty = tmp_path / "empty_dir"
    empty.mkdir()
    assert ing.main(["--dir", str(empty), "--no-dns", "--no-db"]) == 0
    assert json.loads((empty / "note_overnight.json").read_text()) == []


def test_the_report_never_contains_an_agent_email_or_phone(tmp_path):
    write(tmp_path, "deals_batch1.json", [deal(), deal(address="3 Lake Dr", mls_number="T8", ask=1500000,
                                                      agent_email="lee@rival.example", agent_phone="(727) 555-0188"),
                                          deal(address="4 Pine Dr", mls_number="T9", agent_email="info@brokerage.example")])
    write(tmp_path, "buyers_batch1.json", [buyer(), buyer(email="jordan@aol.com", name="Aol Guy", phone="(201) 555-0123")])
    ing.run(tmp_path, dns=False, db_path=None, echo=None)
    text = (tmp_path / "ingest_report.md").read_text()
    for secret in (AGENT_EMAIL, "8135550100", "555-0100", "5550100", "lee@rival", "5550188", "555-0188", "info@", BUYER_EMAIL,
                   "7325550111", "555-0111", "5550111", "aol.com", "Pat Example", "Jordan", "rival.example"):
        assert secret not in text, secret
    assert "@" not in text
    assert "D1 1234 Palm" in text and "B1 Example" in text and "PASS" in text and "FAIL" in text
    assert ing.scrub("call (813) 555-0100 or 8135550100 or a@b.co") == "call [phone] or [phone] or [e-mail]"


def test_the_report_lists_counts_state_verify_lines_and_what_was_not_checked():
    out = run_items([deal(), deal(state="IL", zip="60601", county="Cook", city="Chicago", address="8 Wacker Dr")], [buyer()])
    text = ing.build_report(out)
    assert "- Items read: 3" in text and "- Deals: 2 read, 1 accepted, 1 rejected" in text
    assert "- Buyers: 1 read, 1 accepted, 0 rejected" in text and "(1 firm_target, 1 upsert_lead)" in text
    assert "## Not checked" in text and "DNS: e-mail domains were looked up" in text
    assert "FL:" in text and "IL:" not in text.split("## Not checked")[1]


# -- the produced items are known-good for the desk ----------------------------------------------------------------
class NoParcel:
    def resolve_municipality(self, county, town):
        return None

    def find_by_address(self, county, street, mun=None):
        return None


class NoUnderwrite:
    def underwrite(self, session, prop):
        return None


def test_accepted_items_are_accepted_by_upsert_lead(live, monkeypatch):
    import engine.underwriter as uw
    monkeypatch.setattr(njgis_client, "NJGISClient", lambda *a, **k: NoParcel())
    monkeypatch.setattr(uw, "Underwriter", lambda *a, **k: NoUnderwrite())
    monkeypatch.setattr(uw, "_default_listing_provider", lambda *a, **k: None)
    from engine import deal_locks as dl
    out = run_items([deal(), deal(address="22 Bay St", mls_number="T7", human_only=False, agent_email=None)])
    assert out.items[1]["upsert_lead"]["human_only"] is True
    assert len(out.items) == 2
    db = live
    first, created = lead_seed.upsert_lead(db, dict(out.items[0]["upsert_lead"]), gis=NoParcel(), underwriter=NoUnderwrite())
    second, _ = lead_seed.upsert_lead(db, dict(out.items[1]["upsert_lead"]), gis=NoParcel(), underwriter=NoUnderwrite())
    db.commit()
    assert created and first.property.state_code == "FL" and first.property.county == "Hillsborough"
    raw = first.property.raw_json
    assert (raw["operator_arv"], raw["operator_rehab"], raw["operator_max_offer"], raw["mls_number"]) == (
        330000, 45000, 150000, "T3500001")
    agent = next(c for c in first.contacts if c.contact_type == "LISTING_AGENT")
    assert agent.email == AGENT_EMAIL and agent.phone == "8135550100"
    assert dl.human_only(db, lead_id=first.id) and dl.human_only(db, lead_id=second.id)      # the batch can never open one
    assert first.property.active_signals and second.id != first.id


# -- review fixes 2026-11-19: every case below failed before the fix -------------------------------------------------
@pytest.mark.parametrize("rehab", [0, "0", "$0", -5000, 0.0])
def test_a_rehab_of_zero_or_below_is_rejected_as_missing(rehab):
    r = run_items([deal(rehab=rehab)]).results[0]
    assert not r.ok and any(x.startswith("rehab missing") for x in r.reasons)
    assert r.numbers.get("roi_at_offer") is None                  # no inflated ROI is ever computed from a made-up zero


def test_a_missing_rehab_says_rehab_missing_too():
    r = run_items([deal(rehab=None)]).results[0]
    assert not r.ok and any(x.startswith("rehab missing") for x in r.reasons)
    assert not any("rehab is missing" in x for x in r.reasons)    # the stock verify line is not repeated


def test_a_fax_labelled_agent_phone_is_dropped_and_never_counts_as_the_contact():
    only = run_items([deal(agent_email=None, agent_phone="fax (813) 555-0100")]).results[0]
    assert not only.ok and any("no usable agent contact" in x for x in only.reasons)
    assert any("fax" in w for w in only.warnings)
    out = run_items([deal(agent_phone="Office Fax: 813-555-0100")])
    assert out.results[0].ok and "agent_phone" not in out.items[0]["upsert_lead"]
    assert run_items([deal(agent_phone="phone (813) 555-0100")]).items[0]["upsert_lead"]["agent_phone"] == "8135550100"


@pytest.mark.parametrize("flags", [["do not contact seller"], ["do_not_call"], ["No Contact"], ["hard_pass_seller"],
                                   ["Do-Not-Contact-Owner"], ["donotcall"], ["septic", "seller_hard_pass"]])
def test_blocking_risk_flags_match_by_substring(flags):
    r = run_items([deal(risk_flags=flags)]).results[0]
    assert not r.ok and any("never contact" in x for x in r.reasons)
    assert not any(f in " ".join(r.reasons) for f in flags)       # the scout's flag text is not echoed


@pytest.mark.parametrize("flags", [["septic"], ["flood zone", "old roof"], ["contact_agent_first"]])
def test_other_risk_flags_still_pass(flags):
    assert run_items([deal(risk_flags=flags)]).results[0].ok


def test_a_zip_outside_every_known_state_is_rejected_even_with_a_supported_state_label():
    r = run_items([deal(state="FL", zip="90210", city="Tampa", county="Hillsborough")]).results[0]
    assert not r.ok and any("ZIP does not belong to a state the desk operates in" in x for x in r.reasons)


def test_a_state_text_that_does_not_normalize_is_rejected_and_never_echoed():
    bad = "call (813)555-0100 Tampa"
    out = run_items([deal(state=bad)])
    r = out.results[0]
    assert not r.ok and any("state is not a state the desk operates in" in x for x in r.reasons)
    text = ing.build_report(out)
    assert "call" not in text.split("## Failures")[1].split("## Warnings")[0].lower() and "555" not in text
    garbage = run_items([deal(state="Tampa")]).results[0]          # a real ZIP (33605) does not rescue a garbage label
    assert not garbage.ok and any("state is not a state the desk operates in" in x for x in garbage.reasons)
    assert not any("Tampa" in x for x in garbage.reasons)
    ca = run_items([deal(state="CA", zip="90001", county="Los Angeles", city="Los Angeles")]).results[0]
    assert ca.hand_handled and not any("90001" in x for x in ca.reasons)


def test_a_buyer_state_text_is_not_echoed():
    r = run_items(buyers=[buyer(state="Narnia call 8135550100")]).results[0]
    assert not r.ok and any("state is not a state the desk operates in" in x for x in r.reasons)
    assert not any("Narnia" in x or "8135550100" in x for x in r.reasons)
    k = run_items(buyers=[buyer(kind="roofer 813-555-0100")]).results[0]
    assert not k.ok and not any("roofer" in x or "555" in x for x in k.reasons)


def test_the_duplicate_key_is_street_plus_unit(tmp_path):
    known = ing.load_known(make_db(tmp_path / "w.db", streets=[("100 MAIN ST UNIT 4B", "07644", "LODI")]))
    nj = dict(state="NJ", zip="07644", city="Lodi", county="Bergen", ask=230000, arv=380000, rehab=50000, max_offer=160000,
              offer=185000)
    same = run_items([deal(address="100 Main St, Unit 4B", **nj)], known=known).results[0]
    assert not same.ok and same.reasons[0].startswith("duplicate_of_existing")
    for variant in ("100 Main Street #4B", "100 MAIN ST APT 4B", "100 Main St, Apt. 4B, Lodi, NJ 07644"):
        assert not run_items([deal(address=variant, **nj)], known=known).results[0].ok, variant
    other = run_items([deal(address="100 Main St, Unit 5", **nj)], known=known).results[0]
    assert other.ok, other.reasons                                 # a different unit is a different lead
    building = run_items([deal(address="100 Main St, Lodi, NJ 07644", **nj)], known=known).results[0]
    assert building.ok                                             # the bare building is not the unit


def test_two_units_of_one_building_are_not_in_batch_duplicates_and_the_unit_reaches_the_note():
    out = run_items([deal(address="100 Main St, Unit 4", mls_number="T1"), deal(address="100 Main St, Unit 5", mls_number="T2"),
                     deal(address="100 Main St Unit 4", mls_number="T3")])
    assert [r.ok for r in out.results] == [True, True, False]
    assert out.items[0]["upsert_lead"]["address"] == "100 Main St Unit 4"
    assert out.items[1]["upsert_lead"]["address"] == "100 Main St Unit 5"
    plain = run_items([deal(address="1234 Palm Ave, Tampa, FL 33605")]).items[0]["upsert_lead"]["address"]
    assert plain == "1234 Palm Ave"                                 # a trailing city / state / ZIP is still dropped


def make_stop_db(path: Path, *, targets=(), delayed=None, dead=None, suppressed=(), bounced=()):
    con = sqlite3.connect(path)
    con.executescript("CREATE TABLE properties (id INTEGER PRIMARY KEY, street_address TEXT, zip_code TEXT, city TEXT);"
                      "CREATE TABLE leads (id INTEGER PRIMARY KEY, property_id INTEGER);"
                      "CREATE TABLE firm_targets (id INTEGER PRIMARY KEY, email TEXT, stage TEXT, data_json TEXT);"
                      "CREATE TABLE swarm_state (key TEXT PRIMARY KEY, value_json TEXT);"
                      "CREATE TABLE mail_suppressions (address_key TEXT, source TEXT, address TEXT);")
    for email, stage, data in targets:
        con.execute("INSERT INTO firm_targets (email, stage, data_json) VALUES (?,?,?)", (email, stage, json.dumps(data)))
    if delayed is not None:
        con.execute("INSERT INTO swarm_state VALUES ('delivery_delayed', ?)", (json.dumps(delayed),))
    if dead is not None:
        con.execute("INSERT INTO swarm_state VALUES ('dead_domains', ?)", (json.dumps(dead),))
    con.execute("INSERT INTO swarm_state VALUES ('bounced_emails', ?)", (json.dumps({"emails": list(bounced)}),))
    for key, addr in suppressed:
        con.execute("INSERT INTO mail_suppressions VALUES (?, 'stop_mail', ?)", (key, addr))
    con.commit()
    con.close()
    return path


def test_stop_signals_in_the_database_drop_the_agent_email_with_a_warning(tmp_path):
    now = datetime.now(timezone.utc)
    known = ing.load_known(make_stop_db(
        tmp_path / "w.db",
        targets=[("closed@brokerage.example", "OPTED_OUT", {}), ("lost@brokerage.example", "LOST", {}),
                 ("flag@brokerage.example", "CONTACTED", {"do_not_cold_email": 1}), ("fine@brokerage.example", "NEW", {})],
        delayed={"slow@brokerage.example": (now - timedelta(days=3)).isoformat(),
                 "old@brokerage.example": (now - timedelta(days=30)).isoformat()},
        dead={"deadco.example": {"why": "no mail server"}}, suppressed=[("x", "Stop@Brokerage.Example")]), now)
    assert known.checked and "firm targets" in known.status
    for addr in ("closed", "lost", "flag", "slow", "stop"):
        out = run_items([deal(agent_email=f"{addr}@brokerage.example")], known=known)
        r = out.results[0]
        assert r.ok and "agent_email" not in out.items[0]["upsert_lead"], addr          # phone kept, e-mail dropped
        assert any("dropped, phone kept" in w and "(stop signal)" in w or "suppression list" in w for w in r.warnings), addr
        assert not any(f"{addr}@" in w for w in r.warnings)                              # the address is never repeated
    for addr in ("fine@brokerage.example", "old@brokerage.example"):
        assert run_items([deal(agent_email=addr)], known=known).items[0]["upsert_lead"]["agent_email"] == addr
    dead = run_items([deal(agent_email="pat@deadco.example", agent_phone=None)], known=known).results[0]
    assert not dead.ok and any("quarantined" in x for x in dead.reasons)
    # a closed target's e-mail given as a buyer is a duplicate of an existing target, not a new one
    dup = run_items(buyers=[buyer(email="closed@brokerage.example")], known=known).results[0]
    assert not dup.ok and dup.reasons[0].startswith("duplicate_of_existing")


def test_a_stale_database_copy_is_reported_with_its_age_and_the_duplicate_check_is_not_performed(tmp_path):
    db = make_db(tmp_path / "w.db", streets=[("1234 PALM AVE", "33605", "TAMPA")], emails=["x@y.example"])
    old = (datetime.now() - timedelta(days=16)).timestamp()
    os.utime(db, (old, old))
    known = ing.load_known(db)
    assert known.stale and not known.checked and "NOT performed" in known.status
    assert any(w.startswith("WARNING") and "16." in w and "NOT performed" in w for w in known.warnings)
    out = run_items([deal()], known=known)
    assert out.results[0].ok                               # not rejected on stale data, and the report says why
    text = ing.build_report(out)
    assert "age 16." in text and "STALE" in text and "NOT performed" in text and "WARNING: database file w.db" in text


def test_a_fresh_database_copy_reports_its_age_without_a_stale_warning(tmp_path):
    db = make_db(tmp_path / "w.db", streets=[("1234 PALM AVE", "33605", "TAMPA")], emails=["x@y.example"])
    known = ing.load_known(db)
    assert known.checked and not known.stale and "age 0." in known.age_note and "modified 20" in known.age_note
    text = ing.build_report(run_items([deal()], known=known))
    assert "- Database file modified 20" in text and "STALE" not in text and "WARNING" not in text
    forced = ing.load_known(db, datetime.now(timezone.utc) + timedelta(days=3))      # the same file, three days on
    assert forced.stale and not forced.checked


def test_an_empty_firm_target_table_is_warned_about(tmp_path):
    known = ing.load_known(make_db(tmp_path / "w.db"))
    assert any("0 firm targets" in w for w in known.warnings)


def test_the_phone_scrub_catches_every_separator_shape_and_leaves_money_alone():
    for shape in ("(813)555-0100", "813/555/0100", "813 5550100", "813.555.0100", "(813) 555 0100", "8135550100", "813-5550100"):
        assert "555" not in ing.scrub(f"call {shape} now"), shape
    keep = "ROI 17.9%, spread 20,000, buyer_max 150,300, ask cap 900,000, ZIP 33605, 2026-11-19 12:00"
    assert ing.scrub(keep) == keep


def test_a_phone_in_an_address_never_reaches_the_report_label_or_text(tmp_path):
    write(tmp_path, "deals_batch1.json", [deal(address="call (813)555-0100 Palm Ave", state="Tampa"),
                                          deal(address="9 Oak St", mls_number="T9", state="FL", rehab=0)])
    ing.run(tmp_path, dns=False, db_path=None, echo=None)
    text = (tmp_path / "ingest_report.md").read_text()
    assert "555" not in text and "813" not in text


def test_an_unsupported_real_state_is_hand_handled_not_dropped_silently_and_the_fee_floor_is_reported():
    import scripts.ingest_scout_batch as ing
    from engine import state_rules as sr
    assert ing.us_state_code("nc") == "NC" and ing.us_state_code("North Carolina") == "NC" and ing.us_state_code("ZZ") is None
    assert not sr.is_blocked("NC") and "NC" in sr.supported_states()          # NC got its profile 2026-11-19
    assert not sr.is_blocked("WA") and "WA" not in sr.supported_states()
    # an operator-raised floor still turns a lower fee into fee_below_floor; verify_deal honors the explicit floor
    deal = {"state": "FL", "address": "1 Test St", "city": "Miami", "county": "Miami-Dade", "zip": "33101", "ask": 300000,
            "arv": 450000, "rehab": 40000, "max_offer": 230000, "fee": 15000, "comps": 3, "sqft": 1500}
    assert sr.verify_deal(deal).ok
    raised = sr.verify_deal(deal, min_spread=20000)
    assert not raised.ok and any(r.startswith("fee_below_floor") and "minimum" in r for r in raised.reasons)
    assert sr.verify_deal(deal, min_spread=15000).ok


def test_a_deal_the_scout_marked_near_miss_ask_first_is_not_ingested_as_priced():
    out = run_items([deal(gate_status="NEAR_MISS_ASK_FIRST", verified={"note": "x"}), deal(address="2 Other St", gate_status="PASS")])
    assert not out.results[0].ok and any("ask-first" in x for x in out.results[0].reasons)
    assert not any("unknown key" in w for w in out.results[0].warnings)


def test_sprint_two_field_names_are_read_and_a_no_wholesalers_listing_is_double_close_only():
    sprint2 = {k: v for k, v in deal().items() if k not in ("ask", "rehab", "max_offer", "offer", "fee", "taxes")}
    sprint2.update({"list_price": 215000, "est_rehab": 45000, "max_seller_offer": 150000, "target_wholesale_fee": 20000,
                    "annual_tax": 3800, "risk_flags": ["listing says 'No wholesalers please': direct purchase or double close only"]})
    out = run_items([sprint2], buyers=[buyer(company="Sample Buyers LLC", org=None)])
    r = out.results[-1]
    assert r.ok, r.reasons
    spec = r.item["upsert_lead"]
    assert spec["no_assignment"] is True and spec["human_only"] is True and "double_close_only" in spec["risk_flags"]
    assert spec["est_rehab"] and spec["list_price"]
    assert out.results[0].ok                                         # the buyer's "company" became its org


def test_we_buy_houses_builder_and_spec_builder_are_filed_as_flippers_but_landlords_are_not():
    out = run_items(buyers=[buyer(kind="we_buy_houses", email="a@bizexample.com", org="A LLC"),
                            buyer(kind="spec_builder", email="b@bizexample.com", org="B LLC", name="Bee Example"),
                            buyer(kind="builder", email="c@bizexample.com", org="C LLC", name="Cee Example"),
                            buyer(kind="landlord", email="d@bizexample.com", org="D LLC", name="Dee Example"),
                            buyer(kind="buy_and_hold", email="e@bizexample.com", org="E LLC", name="Eee Example")])
    ok = [r.ok for r in out.results]
    assert ok == [True, True, True, False, False]
    assert all(i["firm_target"]["kind"] == "flipper" for i in out.items)
