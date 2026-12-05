"""scripts/enrich_buyers.py: the buyer registry's missing contacts (--registry), repeat cash buyers from public records (--discover) and the
newly SAFE buyers' partner notes (--partners). Everything is offline and synthetic: the registry, the ledger, the sender's state and the
partner queue live in a scratch folder; engine.contact_enrichment, engine.buyer_sourcing, engine.offer_math and (except in the one
end-to-end test) engine.free_lead_sourcing are fakes; every name, address and phone below is invented."""
from __future__ import annotations

import fcntl
import importlib
import json
import stat
import sys
import types
from datetime import datetime, timezone
from pathlib import Path

import pytest

from test_national_autopilot import na  # noqa: F401  (the sender fixture: a scratch queue folder, no Gmail, no DNS)

ROOT = Path(__file__).resolve().parent.parent
NOW = datetime(2026, 12, 3, 15, 0, tzinfo=timezone.utc)          # 10:00 AM ET on a Thursday
SAFE, CATCH, FAIL = "SAFE_TO_EMAIL", "CATCH_ALL_OR_SMS_ONLY", "UNVERIFIED_FAIL_CLOSED"
TAIL = 'Thanks,\nTest\n\nTest Operator, 1 Test Rd, Testville, OH 43000\nIf you\'d rather not hear from me, reply "no more".'


# -- builders ---------------------------------------------------------------------------------------------------------------------------
def answer(email=None, verdict=None, phone=None, *, provenance="found", source="hunter", url="https://example-firm.example/team", checked=1,
           spent=None):
    """One contact_enrichment answer in contract A's shape (nothing found = email and phone None)."""
    return {"email": email, "verdict": verdict, "phone": phone, "provenance": provenance if (email or phone) else None, "source": source,
            "evidence_url": url, "checked": checked, "spent": {"hunter": 1} if spent is None else spent}


def make_ce(answers=None, *, budget=None, on_call=None):
    """A stand-in for engine/contact_enrichment.py with contract A's names and signatures, its agent Tavily switch (TAVILY_FOR_AGENTS) and
    its Tavily step (_tavily, original kept as tavily_step); every call is recorded, with "tavily" = was Tavily open during it."""
    calls: list[dict] = []
    ce = types.ModuleType("engine.contact_enrichment")

    def reply(key):
        if on_call:
            on_call(key)
        return (answers or {}).get(key, answer())

    def _tavily(run, query):                                    # contract A's Tavily step (nothing here calls it)
        calls.append({"fn": "tavily", "name": query})

    def tavily_open():
        return getattr(ce, "TAVILY_FOR_AGENTS", None) is True and getattr(ce, "_tavily", None) is _tavily

    def find_agent_email(name, *, brokerage=None, office_domain=None, city=None, state=None, phone=None, dry=False, now=None):
        calls.append({"fn": "agent", "name": name, "brokerage": brokerage, "office_domain": office_domain, "city": city, "state": state,
                      "phone": phone, "dry": dry, "tavily": tavily_open(), "tavily_flag": getattr(ce, "TAVILY_FOR_AGENTS", None)})
        return reply(name)

    def find_company_contact(company, *, person=None, domain=None, city=None, state=None, dry=False, now=None):
        calls.append({"fn": "company", "name": company, "person": person, "domain": domain, "city": city, "state": state, "dry": dry,
                      "tavily": tavily_open()})
        return reply(company)

    ce.TAVILY_FOR_AGENTS = True
    ce._tavily = ce.tavily_step = _tavily
    ce.find_agent_email = find_agent_email
    ce.find_company_contact = find_company_contact
    ce.budget_status = lambda now=None: budget if budget is not None else {"hunter": {"used": 1, "cap": 45}}
    ce.calls = calls
    return ce


def disc(entity, *, market="cincinnati", state="OH", zips=("45205", "45211"), purchases=3, lo=40_000, hi=150_000, last="2026-11-02",
         source="hamilton_cagis"):
    """One engine.buyer_sourcing row in contract D's shape."""
    return {"entity": entity, "market": market, "state": state, "zips": list(zips), "purchases": purchases, "price_min": lo, "price_max": hi,
            "last_purchase": last, "source": source, "evidence": "parcel 000-0000-0000-00"}


def make_bs(rows):
    calls: list[dict] = []
    bs = types.ModuleType("engine.buyer_sourcing")

    def discover_repeat_buyers(markets=None, *, since_days=365, min_purchases=2, limit=200, dry=False, now=None):
        calls.append({"markets": markets, "since_days": since_days, "min_purchases": min_purchases, "limit": limit, "dry": dry})
        return [dict(r) for r in rows]

    bs.discover_repeat_buyers = discover_repeat_buyers
    bs.last_report = lambda: {"sources": [{"market": "cincinnati", "status": "ok", "reason": None, "returned": len(rows)},
                                          {"market": "dayton", "status": "skipped", "reason": "no_allowed_source", "returned": 0}]}
    bs.calls = calls
    return bs


def make_om(raise_on=None):
    """engine.offer_math with only pilot_block_reason: "SFR OWNER" names read as an institutional landlord."""
    om = types.ModuleType("engine.offer_math")

    def pilot_block_reason(**kw):
        name = str(kw.get("owner_name") or "")
        if raise_on and raise_on in name:
            raise RuntimeError("policy unreadable")
        return "the owner's name reads as an institutional landlord: not a pilot seller" if "SFR OWNER" in name else None

    om.pilot_block_reason = pilot_block_reason
    return om


def make_fls(na, refusals=None):
    """A stand-in for engine/free_lead_sourcing.py's partner functions; append_items writes the partner file the way the real one does."""
    calls = {"build": [], "check": [], "append": []}
    fake = types.ModuleType("engine.free_lead_sourcing")

    def build_partner_item(b, *, source, now):
        calls["build"].append(dict(b))
        to = b["to"]
        return {"id": f"P-{na._slug(to)}", "to": to, "subject": f"Your buy box in {b['market']}?", "state": b["state"], "market": b["market"],
                "body": f"Hi there,\n\nWhat is your buy box in {b['market']}?\n\n{TAIL}", "company": b.get("company", ""),
                "contact_name": b.get("contact_name", ""), "kind": "cash_buyer", "track": "partner", "priority": b.get("priority", 100),
                "status": "queued", "source": source, "email_verdict": b.get("email_verdict")}

    def check_items(items, *, track, live=False):
        calls["check"].append((track, live, [i["to"] for i in items]))
        return [(dict(i), (refusals or {}).get(i["to"])) for i in items]

    def append_items(items, *, queue, hold=False):
        calls["append"].append((queue, [i["id"] for i in items], hold))
        with na.file_lock("queue"):
            doc = na.read_json(na.PARTNER_QUEUE_PATH, {}) or {}
            have = {i.get("to") for i in doc.get("items") or []}
            new = [i for i in items if i["to"] not in have]
            doc["items"] = list(doc.get("items") or []) + new
            doc.setdefault("hold", [])
            if hold:
                doc["hold"] += [i["id"] for i in new]
            na.atomic_write_json(na.PARTNER_QUEUE_PATH, doc)
        return {"added": len(new), "skipped_dupes": len(items) - len(new)}

    def sms_queue_mark_upgraded(*, phone=None, email=None, street=None, name=None, reason="upgraded_to_email", now=None, dry=False):
        reg = na.read_json(Path(sys.modules["enrich_buyers"].irp.registry_path()), {}) or {}
        calls.setdefault("upgraded", []).append({"phone": phone, "email": email, "street": street, "name": name, "reason": reason,
                                                 "registry_emails": sorted(r.get("email") or "" for r in reg.get("buyers") or [])})
        return 2

    fake.build_partner_item = build_partner_item
    fake.check_items = check_items
    fake.append_items = append_items
    fake.sms_queue_mark_upgraded = sms_queue_mark_upgraded
    fake.calls = calls
    return fake


def reg_row(name, *, email="", verdict=CATCH, phone="(513) 555-0141", market="Cincinnati, OH", role="CashBuyer", **extra):
    """A registry row the way scripts/import_research_pack.py writes one."""
    row = {"name": name, "email": email, "market": market, "box": "45211 fixers", "outreach_class": "STANDARD", "role": role, "phone": phone,
           "channel": "email" if email else "sms" if phone else "none", "email_verdict": verdict, "source": "pack.json",
           "added_at": "2026-12-02T00:00:00Z", "updated_at": "2026-12-02T00:00:00Z"}
    row.update(extra)
    return row


def bind_sender(monkeypatch, na, script):
    """Points the script, and every module it imported from scripts/ (the importer, the SMS pack), at `na`, this test's sender module, for
    this test (tests/test_sniper_auto_release.py binds the sniper the same way). A module keeps the sender object it imported, and
    tests/test_presend_gate.py pops the sender from sys.modules and imports a new object: a script imported before that file would go on
    reading an earlier test's stop list, queue and state folder, while engine/free_lead_sourcing (which looks the sender up in sys.modules on
    every call) appends to this test's."""
    scripts = (ROOT / "scripts").resolve()
    seen, todo = set(), [script]
    while todo:
        mod = todo.pop()
        if id(mod) in seen:
            continue
        seen.add(id(mod))
        for name, value in list(vars(mod).items()):
            if not isinstance(value, types.ModuleType) or value is na:
                continue
            if value.__name__ == "national_autopilot":
                monkeypatch.setattr(mod, name, na)
            elif getattr(value, "__file__", None) and Path(value.__file__).resolve().parent == scripts:
                todo.append(value)


@pytest.fixture()
def eb(na, tmp_path, monkeypatch):
    """The script bound to this test's scratch folder and this test's sender module; no verifier call, no real policy, no real waits."""
    monkeypatch.setenv("CEO_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("LEAD_SOURCING_STATE_DIR", str(tmp_path / "lead_sourcing"))
    sys.path.insert(0, str(ROOT / "scripts"))
    try:
        mod = importlib.import_module("enrich_buyers")
    finally:
        sys.path.remove(str(ROOT / "scripts"))
    bind_sender(monkeypatch, na, mod)
    monkeypatch.setattr(mod, "_sleep", lambda s: None)
    monkeypatch.setattr(mod.ev, "verify", lambda *a, **k: (_ for _ in ()).throw(AssertionError("enrich_buyers never calls the verifier itself")))
    monkeypatch.setitem(sys.modules, "engine.offer_math", make_om())
    return mod


def install(monkeypatch, name, module):
    monkeypatch.setitem(sys.modules, name, module)
    return module


def write_registry(eb, rows):
    path = eb.irp.registry_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"buyers": rows, "updated_at": "2026-12-02T00:00:00Z"}))
    return path


def registry(eb):
    return json.loads(eb.irp.registry_path().read_text())["buyers"]


def by_name(rows):
    return {r.get("name") or r.get("company"): r for r in rows}


def stop_list(na, *, dnc=(), phones=(), bounced=()):
    na.atomic_write_json(na.STATE_PATH, {"do_not_contact": list(dnc), "do_not_contact_phones": list(phones),
                                          "bounced": {b: "2026-12-01T00:00:00Z" for b in bounced}})


def run(eb, **kw):
    return eb.run_enrichment(eb.Options(now=NOW, **kw))


def mode(path):
    return stat.S_IMODE(path.stat().st_mode)


# -- the dry run ------------------------------------------------------------------------------------------------------------------------
def test_a_dry_run_is_the_default_passes_dry_to_every_provider_and_writes_nothing(eb, na, monkeypatch):
    write_registry(eb, [reg_row("Pat Example", role="Renovated resale listing agent"), reg_row("Example Homes LLC", phone="(513) 555-0142")])
    before = eb.irp.registry_path().read_bytes()
    ce = install(monkeypatch, "engine.contact_enrichment", make_ce({
        "Pat Example": answer("pat.example@example-mail.example", SAFE),
        "Example Homes LLC": answer("deals@example-homes.example", SAFE),
        "EXAMPLE CAPITAL LLC": answer("deals@example-capital.example", SAFE)}))
    bs = install(monkeypatch, "engine.buyer_sourcing", make_bs([disc("EXAMPLE CAPITAL LLC")]))
    fls = install(monkeypatch, "engine.free_lead_sourcing", make_fls(na))
    s = run(eb, registry=True, discover=True, partners=True)
    assert s["dry_run"] is True and eb.Options().apply is False
    assert len(ce.calls) == 3 and all(c["dry"] is True for c in ce.calls) and bs.calls[0]["dry"] is True
    assert eb.irp.registry_path().read_bytes() == before and not eb.ledger_path().exists()
    assert not fls.calls["append"] and not na.PARTNER_QUEUE_PATH.exists()
    assert s["registry"]["filled_email"] == 2 and s["discover"]["new_rows"] == 1 and s["partners"]["would_append"] == 3   # the preview


# -- --registry ------------------------------------------------------------------------------------------------------------------------
def test_a_safe_found_answer_fills_the_email_and_keeps_the_old_catch_all_address(eb, na, monkeypatch):
    path = write_registry(eb, [reg_row("Pat Example - Example Homes LLC", email="pat@example-homes.example", verdict=CATCH)])
    ce = install(monkeypatch, "engine.contact_enrichment", make_ce({
        "Example Homes LLC": answer("pat.example@example-mail.example", SAFE, source="serper", url="https://example-homes.example/about")}))
    s = run(eb, registry=True, apply=True)
    [row] = registry(eb)
    assert row["email"] == "pat.example@example-mail.example" and row["email_verdict"] == SAFE and row["channel"] == "email"
    assert row["email_catch_all"] == "pat@example-homes.example"                  # never delete information
    assert row["email_source"] == "serper" and row["email_evidence_url"] == "https://example-homes.example/about"
    assert row["enriched_at"] == row["updated_at"] == "2026-12-03T15:00:00Z" and mode(path) == 0o600
    assert ce.calls[0]["fn"] == "company" and ce.calls[0]["person"] == "Pat Example" and ce.calls[0]["domain"] == "example-homes.example"
    assert ce.calls[0]["city"] == "Cincinnati" and ce.calls[0]["state"] == "OH" and ce.calls[0]["dry"] is False
    assert s["registry"]["filled_email"] == 1 and (s["registry"]["missing_email_before"], s["registry"]["missing_email_after"]) == (1, 0)


def test_a_missing_phone_is_filled_only_from_a_safe_answer_found_on_a_page(eb, na, monkeypatch):
    write_registry(eb, [reg_row("Alpha Homes LLC", phone=""), reg_row("Bravo Homes LLC", phone=""), reg_row("Charlie Homes LLC", phone=""),
                        reg_row("Delta Homes LLC", email="deals@delta-homes.example", verdict=SAFE, phone="")])
    install(monkeypatch, "engine.contact_enrichment", make_ce({
        "Alpha Homes LLC": answer("deals@alpha-homes.example", CATCH, "(513) 555-0171"),
        "Bravo Homes LLC": answer("deals@bravo-homes.example", SAFE, "(513) 555-0172", provenance="inferred"),
        "Charlie Homes LLC": answer("deals@charlie-homes.example", SAFE, "513-555-0173"),
        "Delta Homes LLC": answer("other@delta-homes.example", SAFE, "(513) 555-0174")}))
    s = run(eb, registry=True, apply=True)
    rows = by_name(registry(eb))
    assert rows["Alpha Homes LLC"]["phone"] == "" and rows["Alpha Homes LLC"]["email"] == ""         # a catch-all answer fills nothing
    assert rows["Bravo Homes LLC"]["phone"] == "" and rows["Bravo Homes LLC"]["email"] == ""         # a pattern guess fills nothing
    assert rows["Charlie Homes LLC"]["phone"] == "(513) 555-0173" and rows["Charlie Homes LLC"]["phone_source"] == "hunter"
    assert rows["Delta Homes LLC"]["phone"] == "(513) 555-0174" and rows["Delta Homes LLC"]["email"] == "deals@delta-homes.example"   # a usable address stays
    assert s["registry"]["catch_all"] == 1 and s["registry"]["not_found_on_a_page"] == 1 and s["registry"]["filled_phone"] == 2


def test_fields_the_operator_typed_are_never_written(eb, na, monkeypatch):
    write_registry(eb, [
        reg_row("Echo Homes LLC", verdict="BOUNCED", phone="", email_bounced="old@echo-homes.example", operator_fields=["email", "name", "phone"]),
        reg_row("Golf Homes LLC", verdict="BOUNCED", phone="", email_bounced="old@golf-homes.example", operator_fields=["email", "name"]),
        reg_row("Hotel Homes LLC", phone="", operator_fields=["name", "phone"])])
    ce = install(monkeypatch, "engine.contact_enrichment", make_ce({
        "Echo Homes LLC": answer("new@echo-homes.example", SAFE, "(513) 555-0175"),
        "Golf Homes LLC": answer("new@golf-homes.example", SAFE, "(513) 555-0176"),
        "Hotel Homes LLC": answer("new@hotel-homes.example", SAFE, "(513) 555-0177")}))
    s = run(eb, registry=True, apply=True)
    rows = by_name(registry(eb))
    assert "Echo Homes LLC" not in [c["name"] for c in ce.calls] and s["registry"]["operator_field_kept"] == 1     # nothing it may fill
    assert rows["Golf Homes LLC"]["email"] == "" and rows["Golf Homes LLC"]["phone"] == "(513) 555-0176"           # the typed e-mail field stays
    assert rows["Hotel Homes LLC"]["email"] == "new@hotel-homes.example" and rows["Hotel Homes LLC"]["phone"] == ""   # the typed phone stays


def test_a_signed_deals_only_buyer_is_never_searched(eb, na, monkeypatch):
    write_registry(eb, [reg_row("Signed Example Holdings LLC", outreach_class="SIGNED_DEALS_ONLY"), reg_row("Open Example Holdings LLC")])
    ce = install(monkeypatch, "engine.contact_enrichment", make_ce())
    s = run(eb, registry=True, apply=True)
    assert [c["name"] for c in ce.calls] == ["Open Example Holdings LLC"] and s["registry"]["signed_deals_only"] == 1


def test_two_rows_the_write_could_not_tell_apart_are_never_searched(eb, na, monkeypatch):
    write_registry(eb, [reg_row("Twin Example Homes LLC", phone="(513) 555-0193"), reg_row("Twin Example Homes, LLC", phone="(513) 555-0194")])
    ce = install(monkeypatch, "engine.contact_enrichment", make_ce({"Twin Example Homes LLC": answer("deals@twin-homes.example", SAFE)}))
    s = run(eb, registry=True, apply=True)
    assert not ce.calls and s["registry"]["ambiguous_row"] == 2 and all(r["email"] == "" for r in registry(eb))


def test_a_stopped_buyer_is_never_searched_and_a_stopped_answer_is_refused_whole(eb, na, monkeypatch):
    stop_list(na, dnc=["@stopped-firm.example"], phones=["5135550161", "5135550162"])
    write_registry(eb, [reg_row("India Homes LLC", phone="(513) 555-0161"), reg_row("Juliet Homes LLC", phone=""),
                        reg_row("Kilo Homes LLC", phone="")])
    ce = install(monkeypatch, "engine.contact_enrichment", make_ce({
        "India Homes LLC": answer("deals@india-homes.example", SAFE),
        "Juliet Homes LLC": answer("deals@stopped-firm.example", SAFE, "(513) 555-0178"),
        "Kilo Homes LLC": answer("deals@kilo-homes.example", SAFE, "(513) 555-0162")}))
    s = run(eb, registry=True, apply=True)
    rows = by_name(registry(eb))
    assert [c["name"] for c in ce.calls] == ["Juliet Homes LLC", "Kilo Homes LLC"]                  # the stopped phone's buyer: never asked
    assert all(rows[n]["email"] == "" and rows[n]["phone"] in ("", "(513) 555-0161") for n in rows)   # nothing written for any of them
    assert s["registry"]["stop_list"] == 3 and not s["registry"].get("filled_email")


def test_a_bounced_role_or_already_held_address_is_never_filled(eb, na, monkeypatch):
    stop_list(na, bounced=["dead@lima-homes.example"])
    write_registry(eb, [reg_row("Lima Homes LLC", phone=""), reg_row("Mike Homes LLC", phone=""), reg_row("November Homes LLC", phone=""),
                        reg_row("Other Homes LLC", email="taken@other-homes.example", verdict=SAFE, phone="(513) 555-0151")])
    install(monkeypatch, "engine.contact_enrichment", make_ce({
        "Lima Homes LLC": answer("dead@lima-homes.example", SAFE, "(513) 555-0179"),
        "Mike Homes LLC": answer("info@mike-homes.example", SAFE, "(513) 555-0180"),
        "November Homes LLC": answer("taken@other-homes.example", SAFE, "(513) 555-0181")}))
    s = run(eb, registry=True, apply=True)
    rows = by_name(registry(eb))
    assert all(rows[n]["email"] == "" and rows[n]["phone"] == "" for n in ("Lima Homes LLC", "Mike Homes LLC", "November Homes LLC"))
    assert (s["registry"]["bounced"], s["registry"]["risky_address"], s["registry"]["email_on_other_row"]) == (1, 1, 1)


@pytest.mark.parametrize("url,source", [("https://www.linkedin.com/in/someone", "serper"), ("https://www.zillow.com/profile/someone", "tavily"),
                                        ("truepeoplesearch.com/find/someone", "jina"), ("https://example-firm.example/team", "apify")])
def test_evidence_from_people_search_portals_or_social_sites_and_unknown_sources_is_never_used(eb, na, monkeypatch, url, source):
    write_registry(eb, [reg_row("Oscar Homes LLC", phone="")])
    install(monkeypatch, "engine.contact_enrichment", make_ce({"Oscar Homes LLC": answer("deals@oscar-homes.example", SAFE, url=url, source=source)}))
    s = run(eb, registry=True, apply=True)
    assert registry(eb)[0]["email"] == "" and (s["registry"].get("denied_evidence") or s["registry"].get("source_not_allowed")) == 1


def test_contract_as_own_denied_domains_are_honored_too(eb, na, monkeypatch):
    write_registry(eb, [reg_row("Tango Data LLC", phone="")])
    ce = make_ce({"Tango Data LLC": answer("deals@tango-data.example", SAFE, url="https://www.sample-broker-data.example/profile")})
    ce.DENIED_DOMAINS = frozenset({"sample-broker-data.example"})
    install(monkeypatch, "engine.contact_enrichment", ce)
    s = run(eb, registry=True, apply=True)
    assert registry(eb)[0]["email"] == "" and s["registry"]["denied_evidence"] == 1


def test_a_search_with_no_dry_mode_is_never_called_on_a_dry_run(eb, na, monkeypatch):
    write_registry(eb, [reg_row("Uniform Capital LLC")])
    called: list = []
    ce = make_ce()
    ce.find_company_contact = lambda company, *, person=None, domain=None, city=None, state=None, now=None: called.append(company) or answer()
    install(monkeypatch, "engine.contact_enrichment", ce)
    s = run(eb, registry=True)
    assert not called and s["errors"] == {"find_company_contact_has_no_dry_mode": 1}
    run(eb, registry=True, apply=True)                          # --apply may call it: there is no dry run to protect
    assert called == ["Uniform Capital LLC"]


def test_an_allowed_source_with_its_own_page_as_evidence_is_used(eb, na, monkeypatch):
    write_registry(eb, [reg_row("Papa Homes LLC", phone="")])
    install(monkeypatch, "engine.contact_enrichment", make_ce({
        "Papa Homes LLC": answer("deals@papa-homes.example", SAFE, url="https://papa-homes.example/contact", source="firecrawl")}))
    run(eb, registry=True, apply=True)
    row = registry(eb)[0]
    assert row["email"] == "deals@papa-homes.example" and row["email_source"] == "firecrawl"


def test_the_phone_is_judged_and_recorded_on_its_own_provenance(eb, na, monkeypatch):
    write_registry(eb, [reg_row("Quebec Homes LLC", phone=""), reg_row("Romeo Homes LLC", phone=""), reg_row("Sierra Homes LLC", phone="")])
    install(monkeypatch, "engine.contact_enrichment", make_ce({
        "Quebec Homes LLC": {**answer("deals@quebec-homes.example", SAFE, "(513) 555-0188"), "phone_source": "jina",
                             "phone_evidence_url": "https://quebec-homes.example/contact"},
        "Romeo Homes LLC": {**answer("deals@romeo-homes.example", SAFE, "(513) 555-0189"), "phone_source": "serper",
                            "phone_evidence_url": "https://www.facebook.com/romeo"},
        "Sierra Homes LLC": {**answer("deals@sierra-homes.example", SAFE, "(513) 555-0190"), "phone_source": "apify",
                             "phone_evidence_url": "https://sierra-homes.example/"}}))
    run(eb, registry=True, apply=True)
    rows = by_name(registry(eb))
    q = rows["Quebec Homes LLC"]
    assert q["phone"] == "(513) 555-0188" and q["phone_source"] == "jina" and q["phone_evidence_url"] == "https://quebec-homes.example/contact"
    assert q["email_source"] == "hunter" and q["email_evidence_url"] == "https://example-firm.example/team"
    assert rows["Romeo Homes LLC"]["phone"] == "" and rows["Romeo Homes LLC"]["email"] == "deals@romeo-homes.example"   # a social page: no phone
    assert rows["Sierra Homes LLC"]["phone"] == "" and rows["Sierra Homes LLC"]["email"] == "deals@sierra-homes.example"


def test_known_dead_addresses_are_excluded_and_a_phone_is_asked_for_only_when_missing(eb, na, monkeypatch):
    write_registry(eb, [reg_row("Tango Homes LLC", email="desk@tango-homes.example", verdict=CATCH, email_bounced="old@tango-mail.example"),
                        reg_row("Uniform Homes LLC", phone="")])
    seen: list[dict] = []
    ce = make_ce()

    def find_company_contact(company, *, person=None, domain=None, city=None, state=None, dry=False, now=None, exclude=(), want_email=True,
                             want_phone=True):
        seen.append({"name": company, "exclude": list(exclude), "want_phone": want_phone})
        return answer()
    ce.find_company_contact = find_company_contact
    install(monkeypatch, "engine.contact_enrichment", ce)
    run(eb, registry=True, apply=True)
    calls = {c["name"]: c for c in seen}
    assert calls["Tango Homes LLC"]["exclude"] == ["desk@tango-homes.example", "tango-homes.example", "old@tango-mail.example"]
    assert calls["Tango Homes LLC"]["want_phone"] is False and calls["Uniform Homes LLC"]["want_phone"] is True
    assert eb.supported(make_ce().find_company_contact, {"exclude": ["x"], "dry": True}) == {"dry": True}     # an older version: never passed


def test_agents_companies_people_and_liquidity_rows_are_searched_the_right_way(eb, na, monkeypatch):
    write_registry(eb, [
        reg_row("Sierra Example", role="Flip listing agent, Example Realty Group", phone="(513) 555-0143", email="sierra@example-realty.example"),
        reg_row("Tango Capital LLC", role="CashBuyer"),
        reg_row("Uniform Example", role="Local principal cash buyer"),
        {"company": "Victor Homes LLC", "market": "Columbus", "role": "Buyer", "email": None, "phone": "+16145550144", "emails": [],
         "phones": ["+16145550144"], "channel_status": "phone_only"}])
    ce = install(monkeypatch, "engine.contact_enrichment", make_ce({"Victor Homes LLC": answer("deals@victor-homes.example", SAFE)}))
    s = run(eb, registry=True, apply=True)
    calls = {c["name"]: c for c in ce.calls}
    assert calls["Sierra Example"]["fn"] == "agent" and calls["Sierra Example"]["brokerage"] == "Example Realty Group"
    assert calls["Sierra Example"]["office_domain"] == "example-realty.example" and calls["Sierra Example"]["phone"] == "(513) 555-0143"
    assert calls["Sierra Example"]["tavily"] is False and calls["Tango Capital LLC"]["tavily"] is False     # buyer marketing: no Tavily
    assert calls["Sierra Example"]["tavily_flag"] is False                     # contract A's own agent switch off, not only its step
    assert ce.TAVILY_FOR_AGENTS is True and ce._tavily is ce.tavily_step                                     # ... and put back after
    assert calls["Tango Capital LLC"]["fn"] == "company" and calls["Tango Capital LLC"]["person"] is None
    assert "Uniform Example" not in calls and s["registry"]["no_company_or_agent_name"] == 1      # a private person is never searched
    assert calls["Victor Homes LLC"]["city"] == "Columbus" and calls["Victor Homes LLC"]["state"] == "OH"
    victor = by_name(registry(eb))["Victor Homes LLC"]
    assert victor["email"] == "deals@victor-homes.example" and victor["channel_status"] == "email_ready" and victor["emails"] == ["deals@victor-homes.example"]


def test_the_limit_caps_searches_and_a_paid_miss_is_not_searched_again_for_two_weeks(eb, na, monkeypatch):
    write_registry(eb, [reg_row("Whiskey Homes LLC"), reg_row("Xray Homes LLC"), reg_row("Yankee Homes LLC")])
    answers = {"Yankee Homes LLC": answer(spent={}, checked=0)}                               # a miss that cost nothing
    ce = install(monkeypatch, "engine.contact_enrichment", make_ce(answers))
    s = run(eb, registry=True, apply=True, limit=1)
    assert [c["name"] for c in ce.calls] == ["Whiskey Homes LLC"] and s["registry"]["over_limit"] == 2
    ledger = eb.ledger_path()
    assert mode(ledger) == 0o600 and "Homes" not in ledger.read_text() and "@" not in ledger.read_text()
    ce.calls.clear()
    s = run(eb, registry=True, apply=True, limit=3)
    assert [c["name"] for c in ce.calls] == ["Xray Homes LLC", "Yankee Homes LLC"] and s["registry"]["searched_recently"] == 1
    ce.calls.clear()
    run(eb, registry=True, apply=True, limit=3)
    assert [c["name"] for c in ce.calls] == ["Yankee Homes LLC"]                             # an unpaid miss is asked again
    ce.calls.clear()
    run(eb, registry=True, apply=True, limit=3, force=True)
    assert len(ce.calls) == 3


def test_no_search_when_every_search_provider_is_spent_for_the_month(eb, na, monkeypatch):
    write_registry(eb, [reg_row("Zulu Homes LLC")])
    spent = {p: {"used": 5, "cap": 5} for p in ("hunter", "serper", "tavily", "jina", "firecrawl")}
    ce = install(monkeypatch, "engine.contact_enrichment", make_ce(budget=spent))
    s = run(eb, registry=True, apply=True)
    assert not ce.calls and s["registry"]["budget_exhausted"] == 1
    assert eb.exhausted(spent) and not eb.exhausted({**spent, "firecrawl": {"used": 4, "cap": 5}}) and not eb.exhausted({"hunter": spent["hunter"]})


def test_the_write_rereads_the_registry_inside_the_lock(eb, na, monkeypatch):
    """Another writer (the research-pack importer) adds a buyer while the searches run: the write merges onto it, never over it."""
    write_registry(eb, [reg_row("Alpha Capital LLC")])

    def importer_adds_a_row(_key):
        doc = json.loads(eb.irp.registry_path().read_text())
        if not any(r["name"] == "Bravo Capital LLC" for r in doc["buyers"]):
            doc["buyers"].append(reg_row("Bravo Capital LLC", email="deals@bravo-capital.example", verdict=SAFE))
            eb.irp.registry_path().write_text(json.dumps(doc))
    install(monkeypatch, "engine.contact_enrichment", make_ce({"Alpha Capital LLC": answer("deals@alpha-capital.example", SAFE)},
                                                              on_call=importer_adds_a_row))
    run(eb, registry=True, apply=True)
    rows = by_name(registry(eb))
    assert rows["Alpha Capital LLC"]["email"] == "deals@alpha-capital.example" and rows["Bravo Capital LLC"]["email"] == "deals@bravo-capital.example"


def test_a_stop_request_recorded_while_the_searches_run_wins_at_the_write(eb, na, monkeypatch):
    write_registry(eb, [reg_row("Victor Capital LLC", phone="(513) 555-0191")])

    def the_buyer_texts_stop(_key):                             # the sender's one stop-list writer, mid-run
        na.suppress_global(na.load_state(), phones=["5135550191"], reason="test_stop", now=NOW)
    install(monkeypatch, "engine.contact_enrichment", make_ce({"Victor Capital LLC": answer("deals@victor-capital.example", SAFE)},
                                                              on_call=the_buyer_texts_stop))
    s = run(eb, registry=True, apply=True)
    assert registry(eb)[0]["email"] == "" and s["registry"]["at_write:stop_list"] == 1 and not s["registry"].get("filled_email")


def test_a_busy_importer_lock_writes_nothing(eb, na, monkeypatch):
    path = write_registry(eb, [reg_row("Charlie Capital LLC")])
    before = path.read_bytes()
    install(monkeypatch, "engine.contact_enrichment", make_ce({"Charlie Capital LLC": answer("deals@charlie-capital.example", SAFE)}))
    monkeypatch.setattr(eb, "LOCK_TRIES", 2)
    held = open(eb.irp.state_dir() / eb.irp.LOCK_NAME, "a+")
    try:
        fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with pytest.raises(TimeoutError):
            run(eb, registry=True, apply=True)
    finally:
        fcntl.flock(held, fcntl.LOCK_UN)
        held.close()
    assert path.read_bytes() == before and not eb.ledger_path().exists()


def test_an_unreadable_registry_or_a_missing_module_stops_before_any_search(eb, na, monkeypatch, capsys):
    path = eb.irp.registry_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{not json")
    ce = install(monkeypatch, "engine.contact_enrichment", make_ce())
    assert eb.main(["--registry", "--apply"]) == 2 and path.read_text() == "{not json" and not ce.calls
    write_registry(eb, [reg_row("Delta Capital LLC")])
    monkeypatch.setitem(sys.modules, "engine.contact_enrichment", None)                 # the other session's module is not there
    assert eb.main(["--registry", "--apply", "--json"]) == 3
    assert json.loads(capsys.readouterr().out)["errors"] == {"contact_enrichment_unavailable": 1}


# -- --discover ------------------------------------------------------------------------------------------------------------------------
def test_discovery_adds_companies_with_a_safe_email_or_a_phone_and_never_a_person_or_an_institution(eb, na, monkeypatch):
    write_registry(eb, [reg_row("Tango Capital, LLC", email="deals@tango-capital.example", verdict=SAFE)])
    install(monkeypatch, "engine.buyer_sourcing", make_bs([
        disc("EXAMPLE CAPITAL LLC", purchases=4), disc("SAMPLE HOLDINGS LLC", market="columbus", zips=("43205",)), disc("PAT EXAMPLE"),
        disc("EXAMPLE FAMILY REVOCABLE TRUST"), disc("EXAMPLE SFR OWNER LLC"), disc("EXAMPLE STATE BANK"), disc("TANGO CAPITAL LLC"),
        disc("ZULU HOMES LLC", purchases=2)]))
    ce = install(monkeypatch, "engine.contact_enrichment", make_ce({
        "EXAMPLE CAPITAL LLC": answer("deals@example-capital.example", SAFE, url="https://example-capital.example/"),
        "SAMPLE HOLDINGS LLC": answer(None, None, "(614) 555-0182", source="serper", url="https://sample-holdings.example/contact")}))
    s = run(eb, discover=True, apply=True)
    assert [c["name"] for c in ce.calls] == ["EXAMPLE CAPITAL LLC", "SAMPLE HOLDINGS LLC", "ZULU HOMES LLC"]     # most purchases first
    assert all(c["fn"] == "company" for c in ce.calls)
    rows = by_name(registry(eb))
    cap = rows["EXAMPLE CAPITAL LLC"]
    assert cap["role"] == "Repeat cash buyer (public record)" and cap["market"] == "Cincinnati, OH" and cap["outreach_class"] == "STANDARD"
    assert cap["box"] == "ZIPs 45205, 45211; $40K-$150K; 4 recorded purchases (last 2026-11-02)"
    assert cap["source"] == "public_record:hamilton_cagis" and cap["email_verdict"] == SAFE and cap["channel"] == "email"
    assert cap["email_source"] == "hunter" and cap["zips"] == ["45205", "45211"]
    held = rows["SAMPLE HOLDINGS LLC"]
    assert held["email"] == "" and held["phone"] == "(614) 555-0182" and held["channel"] == "sms" and held["market"] == "Columbus, OH"
    assert len(rows) == 3 and "ZULU HOMES LLC" not in rows
    d = s["discover"]
    assert (d["natural_person"], d["personal_trust_or_estate"], d["pilot_policy"], d["lender"], d["already_in_registry"]) == (1, 1, 1, 1, 1)
    assert d["new_rows"] == 2 and d["new_with_email"] == 1 and d["new_phone_only"] == 1 and d["no_contact_found"] == 1
    assert s["discover_sources"] == {"cincinnati": "ok 8", "dayton": "skipped:no_allowed_source 0"}


def test_discovery_never_adds_a_stopped_company_or_one_in_a_closed_state(eb, na, monkeypatch):
    stop_list(na, dnc=["@stopped-firm.example"], phones=["6145550183"])
    write_registry(eb, [])
    install(monkeypatch, "engine.buyer_sourcing", make_bs([disc("STOPPED CAPITAL LLC"), disc("STOPPED PHONE LLC"),
                                                           disc("GARDEN STATE HOMES LLC", market="newark", state="NJ")]))
    ce = install(monkeypatch, "engine.contact_enrichment", make_ce({
        "STOPPED CAPITAL LLC": answer("deals@stopped-firm.example", SAFE, "(614) 555-0184"),
        "STOPPED PHONE LLC": answer(None, None, "(614) 555-0183")}))
    s = run(eb, discover=True, apply=True)
    assert registry(eb) == [] and s["discover"]["stop_list"] == 2 and s["discover"]["blocked_state"] == 1
    assert "GARDEN STATE HOMES LLC" not in [c["name"] for c in ce.calls]


def test_discovery_never_adds_a_company_whose_found_address_bounced_even_with_a_phone(eb, na, monkeypatch):
    stop_list(na, bounced=["deals@bounced-capital.example"])
    write_registry(eb, [])
    install(monkeypatch, "engine.buyer_sourcing", make_bs([disc("BOUNCED CAPITAL LLC")]))
    install(monkeypatch, "engine.contact_enrichment", make_ce({"BOUNCED CAPITAL LLC": answer("deals@bounced-capital.example", SAFE, "(614) 555-0192")}))
    s = run(eb, discover=True, apply=True)
    assert registry(eb) == [] and s["discover"]["bounced"] == 1 and not s["discover"].get("new_rows")


def test_a_bounce_recorded_while_discovery_runs_keeps_the_new_row_out(eb, na, monkeypatch):
    write_registry(eb, [])
    install(monkeypatch, "engine.buyer_sourcing", make_bs([disc("LATE BOUNCE CAPITAL LLC")]))

    def it_bounces(_key):
        stop_list(na, bounced=["deals@late-bounce-capital.example"])
    install(monkeypatch, "engine.contact_enrichment", make_ce({"LATE BOUNCE CAPITAL LLC": answer("deals@late-bounce-capital.example", SAFE)},
                                                              on_call=it_bounces))
    s = run(eb, discover=True, apply=True)
    assert registry(eb) == [] and s["registry"]["at_write:stop_list"] == 1


@pytest.mark.parametrize("name,code", [
    ("PAT EXAMPLE", "natural_person"), ("Owner @ 1 Example St", "natural_person"), ("EXAMPLE FAMILY TRUST", "personal_trust_or_estate"),
    ("ESTATE OF PAT EXAMPLE", "personal_trust_or_estate"), ("CITY OF EXAMPLE", "government"), ("EXAMPLE MORTGAGE LLC", "lender"),
    ("EXAMPLE CONDOMINIUM ASSOCIATION", "not_a_buyer"), ("EXAMPLE SFR OWNER LLC", "pilot_policy"), ("EXAMPLE REAL ESTATE LLC", None),
    ("SAMPLE TRUST HOMES LLC", None), ("EXAMPLE CAPITAL LLC", None)])
def test_entity_screen(eb, name, code):
    assert eb.entity_problem(name) == code


def test_a_policy_screen_that_cannot_run_blocks_the_entity(eb, monkeypatch):
    monkeypatch.setitem(sys.modules, "engine.offer_math", make_om(raise_on="EXAMPLE"))
    assert eb.entity_problem("EXAMPLE CAPITAL LLC") == "pilot_check_failed"


# -- --partners ------------------------------------------------------------------------------------------------------------------------
def enriched(name, email, **extra):
    return reg_row(name, email=email, verdict=SAFE, email_source="hunter", enriched_at="2026-12-02T00:00:00Z", **extra)


def test_newly_safe_buyers_are_queued_unheld_only_when_the_sender_refuses_nothing_but_the_hour(eb, na, monkeypatch):
    write_registry(eb, [
        enriched("Alpha Buyer LLC", "deals@alpha-buyer.example"), enriched("Bravo Buyer LLC", "deals@bravo-buyer.example"),
        enriched("Charlie Buyer LLC", "deals@charlie-buyer.example"), enriched("Signed Buyer LLC", "deals@signed-buyer.example",
                                                                               outreach_class="SIGNED_DEALS_ONLY"),
        reg_row("Delta Buyer LLC", email="deals@delta-buyer.example", verdict=CATCH, email_source="hunter"),
        reg_row("Echo Buyer LLC", email="deals@echo-buyer.example", verdict=SAFE),
        enriched("Foxtrot Buyer LLC", "deals@foxtrot-buyer.example")])
    fls = install(monkeypatch, "engine.free_lead_sourcing", make_fls(na, refusals={
        "deals@bravo-buyer.example": ("hold", "OH recipients wait until 8:30 AM ET"),
        "deals@charlie-buyer.example": ("permanent", "already written to (address or street found in sent mail)"),
        "deals@foxtrot-buyer.example": ("hold", "held by the operator (--release to let it go)")}))
    s = run(eb, partners=True, apply=True)
    assert fls.calls["check"] == [("partner", False, ["deals@alpha-buyer.example", "deals@bravo-buyer.example", "deals@charlie-buyer.example",
                                                      "deals@foxtrot-buyer.example"])]         # the sender's refusal(), offline
    assert fls.calls["append"] == [("partners", ["P-deals-alpha-buyer-example", "P-deals-bravo-buyer-example"], False)]     # UNHELD
    doc = json.loads(na.PARTNER_QUEUE_PATH.read_text())
    assert [i["to"] for i in doc["items"]] == ["deals@alpha-buyer.example", "deals@bravo-buyer.example"] and doc["hold"] == []
    assert all(i["email_verdict"] == SAFE and i["source"] == "enrich_buyers" and isinstance(i["priority"], (int, float)) for i in doc["items"])
    p = s["partners"]
    assert (p["appended"], p["already_written"], p["held"], p["signed_deals_only"], p["candidates"]) == (2, 1, 1, 1, 5)


def test_partner_notes_respect_the_limit_the_queue_and_the_stop_list(eb, na, monkeypatch):
    stop_list(na, dnc=["deals@golf-buyer.example"])
    write_registry(eb, [enriched("Golf Buyer LLC", "deals@golf-buyer.example"), enriched("Hotel Buyer LLC", "deals@hotel-buyer.example"),
                        enriched("India Buyer LLC", "deals@india-buyer.example"), enriched("Juliet Buyer LLC", "deals@juliet-buyer.example")])
    na.atomic_write_json(na.PARTNER_QUEUE_PATH, {"items": [{"id": "P-x", "to": "deals@hotel-buyer.example"}], "hold": []})
    fls = install(monkeypatch, "engine.free_lead_sourcing", make_fls(na))
    s = run(eb, partners=True, apply=True, limit=1)
    assert fls.calls["append"] == [("partners", ["P-deals-india-buyer-example"], False)]
    assert (s["partners"]["stop_list"], s["partners"]["already_queued"], s["partners"]["over_limit"]) == (1, 1, 1)


def test_partner_priority_puts_buyers_with_more_recorded_purchases_first(eb):
    assert eb.partner_priority({}) == 100 and eb.partner_priority({"purchases": 4}) == 80 and eb.partner_priority({"purchases": 40}) == 10


def test_end_to_end_a_new_buyer_passes_the_real_senders_rules(eb, na, tmp_path, monkeypatch):
    """The real engine.free_lead_sourcing builds, judges and appends; the item lands unheld and the sender's own refusal() lets it go."""
    from core.config import settings
    monkeypatch.setitem(settings(), "operator", {"name": "Test Operator", "company_name": "", "phone": "", "email": "",
                                                 "mailing_address": "100 Test St, Testville, OH 45999"})
    monkeypatch.setenv("LEAD_SOURCING_DB", str(tmp_path / "lead_sourcing" / "ledger.db"))
    monkeypatch.setenv("EMAIL_VERIFY_CACHE", str(tmp_path / "verify.db"))
    real = importlib.import_module("engine.free_lead_sourcing")      # every fake an earlier test installed was taken out by monkeypatch
    assert hasattr(real, "reset_run_state") and hasattr(real, "check_items")
    real.reset_run_state()
    monkeypatch.setattr(real, "policy", lambda: real.normalize_policy({}))
    monkeypatch.setattr(real, "_http", lambda *a, **k: (_ for _ in ()).throw(AssertionError("no HTTP in tests")))
    write_registry(eb, [enriched("Kilo Buyer LLC", "deals@kilo-buyer.example", market="Columbus, OH")])
    s = run(eb, partners=True, apply=True)
    assert s["partners"]["appended"] == 1, s["partners"]
    doc = json.loads(na.PARTNER_QUEUE_PATH.read_text())
    [item] = doc["items"]
    assert item["to"] == "deals@kilo-buyer.example" and item["email_verdict"] == SAFE and item["track"] == "partner"
    assert item["id"] not in (doc.get("hold") or []) and item["source"] == "enrich_buyers"
    [loaded] = na.load_partner_queue()
    why = na.refusal(loaded, na.Context.build(na.load_state(), na.SentIndex(), check_dns=False), na.now_et())
    assert not loaded["held"] and (why is None or "recipients wait until" in why[1])


# -- output ----------------------------------------------------------------------------------------------------------------------------
def test_the_output_is_counts_and_reason_codes_only(eb, na, monkeypatch, capsys):
    write_registry(eb, [reg_row("Lima Example", role="Flip listing agent, Example Realty"), reg_row("Mike Capital LLC", phone="")])
    install(monkeypatch, "engine.contact_enrichment", make_ce({
        "Lima Example": answer("lima.example@example-mail.example", SAFE, "(513) 555-0185"),
        "Mike Capital LLC": answer("deals@mike-capital.example", SAFE, "(513) 555-0186"),
        "NOVEMBER CAPITAL LLC": answer("deals@november-capital.example", SAFE, "(513) 555-0187")}))
    install(monkeypatch, "engine.buyer_sourcing", make_bs([disc("NOVEMBER CAPITAL LLC")]))
    install(monkeypatch, "engine.free_lead_sourcing", make_fls(na))
    for argv in (["--registry", "--discover", "--partners", "--apply", "--now", "2026-12-03T10:00"],
                 ["--registry", "--discover", "--partners", "--json", "--force", "--now", "2026-12-03T10:00"]):
        assert eb.main(argv) == 0
        out = capsys.readouterr().out
        assert out.strip() and "@" not in out and "555" not in out and not any(w in out for w in ("Lima", "Mike", "NOVEMBER", "Example"))
    assert sum(1 for r in registry(eb) if r["email_verdict"] == SAFE) == 3


@pytest.mark.parametrize("name,expected", [
    ("Pat Example (Example Realty)", ("Pat Example", "Example Realty")), ("Pat Example - Example Realty", ("Pat Example", "Example Realty")),
    ("Pat Example, Example Realty", ("Pat Example", "Example Realty")), ("Pat Example Example Realty", ("Pat Example", "Example Realty")),
    ("Pat Q Example (Example 1 Realty, Sample Team LLC)", ("Pat Q Example", "Example 1 Realty")),
    ("Example Home Buyer (Pat Example Real Estate)", ("", "")), ("Pat", ("", "")), ("Pat Example Example Sample Advisors", ("", ""))])
def test_an_agents_name_and_brokerage_are_read_from_every_shape_the_packs_use(eb, name, expected):
    assert eb.split_agent(name) == expected


def test_a_name_that_reads_as_a_company_is_searched_as_one_and_a_private_person_never(eb):
    plan = eb.search_plan({"name": "Example Home Buyer", "role": "CashBuyer", "market": "Columbus, OH"})
    assert plan[0] == "company" and plan[1]["company"] == "Example Home Buyer" and plan[1]["person"] is None
    assert eb.search_plan({"name": "Pat Example", "role": "Contact for a repeat buyer LLC", "market": "Columbus, OH"}) is None
    agent = eb.search_plan({"name": "Pat Example, Example Realty", "role": "Renovated resale listing agent", "market": "Dayton, OH"})
    assert agent[0] == "agent" and agent[1]["name"] == "Pat Example" and agent[1]["brokerage"] == "Example Realty" and agent[1]["city"] == "Dayton"


@pytest.mark.parametrize("url,denied", [("https://www.facebook.com/x", True), ("https://m.linkedin.com/in/x", True), ("redfin.com/x", True),
                                        ("https://www.fastpeoplesearch.com/x", True), ("https://example-firm.example/team", False), ("", False),
                                        ("https://notzillow.example/x", False)])
def test_denied_evidence_hosts(eb, url, denied):
    assert eb.denied_evidence(url) is denied


def test_box_and_band_text(eb):
    assert eb.price_band(40_500, 149_200) == "$40K-$150K" and eb.price_band(None, None) == "" and eb.price_band(90_000, None) == "$90K-$90K"
    assert eb.box_text(["45205", "x", "45205"], None, None, 1, "2026-01-05T00:00") == "ZIPs 45205; 1 recorded purchase (last 2026-01-05)"
    assert eb.market_label("kansas_city", "KS") == "Kansas City, KS" and eb.market_label("Cincinnati, OH", "") == "Cincinnati, OH"


# -- 2026-12-03: the SMS queue, the operator's go-ahead for the weekly hook, patient checks ----------------------------------------------
def test_a_buyer_made_emailable_has_its_texts_marked_upgraded_after_the_registry_write(eb, na, monkeypatch):
    write_registry(eb, [reg_row("Example Homes LLC", phone="(513) 555-0142"), reg_row("Kilo Homes LLC", phone="(513) 555-0143")])
    install(monkeypatch, "engine.contact_enrichment", make_ce({
        "Example Homes LLC": answer("deals@example-homes.example", SAFE),
        "Kilo Homes LLC": answer("deals@kilo-homes.example", CATCH)}))                      # a catch-all answer fills nothing: no mark
    fls = install(monkeypatch, "engine.free_lead_sourcing", make_fls(na))
    s = run(eb, registry=True)                                                              # a dry run marks nothing
    assert "upgraded" not in fls.calls and s["registry"]["filled_email"] == 1
    s = run(eb, registry=True, apply=True)
    [mark] = fls.calls["upgraded"]
    assert (mark["phone"], mark["email"], mark["name"], mark["reason"]) == ("5135550142", "deals@example-homes.example", "Example Homes LLC",
                                                                             "upgraded_to_email")
    assert "deals@example-homes.example" in mark["registry_emails"]                         # the registry was written first
    assert s["registry"]["sms_rows_upgraded"] == 2 and s["registry"]["filled_email"] == 1


def test_only_an_apply_run_from_the_command_line_records_manual_apply_at(eb, na, monkeypatch):
    write_registry(eb, [reg_row("Lima Homes LLC", phone="(513) 555-0144")])
    install(monkeypatch, "engine.contact_enrichment", make_ce())
    run(eb, registry=True, apply=True, source="hook")                                       # free_lead_sourcing's weekly run
    assert "manual_apply_at" not in (json.loads(eb.ledger_path().read_text()) if eb.ledger_path().exists() else {})
    run(eb, registry=True)                                                                  # a dry run from the command line: nothing
    assert "manual_apply_at" not in (json.loads(eb.ledger_path().read_text()) if eb.ledger_path().exists() else {})
    s = run(eb, partners=True, apply=True)                                                  # the operator's own --apply, whatever it found
    doc = json.loads(eb.ledger_path().read_text())
    assert doc["manual_apply_at"] == "2026-12-03T15:00:00Z" and s["manual_apply_recorded"] is True and s["source"] == "cli"
    assert mode(eb.ledger_path()) == 0o600
    eb.run_enrichment(eb.Options(registry=True, apply=True, source="hook", force=True, now=datetime(2026, 12, 10, 15, 0, tzinfo=timezone.utc)))
    later = json.loads(eb.ledger_path().read_text())
    assert later["manual_apply_at"] == "2026-12-03T15:00:00Z" and isinstance(later["rows"], dict)      # the hook never moves it
    assert eb.main(["--registry", "--apply", "--now", "2026-12-11T10:00:00"]) == 0
    assert json.loads(eb.ledger_path().read_text())["manual_apply_at"] == "2026-12-11T15:00:00Z"


def test_an_unconfirmed_found_address_gets_one_patient_check(eb, na, monkeypatch, tmp_path):
    monkeypatch.setenv("EMAIL_VERIFY_CACHE", str(tmp_path / "verify_cache.db"))
    write_registry(eb, [reg_row("Mike Homes LLC", phone="(513) 555-0145"), reg_row("November Homes LLC", phone="(513) 555-0146")])
    install(monkeypatch, "engine.contact_enrichment", make_ce({
        "Mike Homes LLC": answer("deals@mike-homes.example", FAIL),
        "November Homes LLC": answer("deals@november-homes.example", CATCH)}))              # a catch-all is never asked again
    asked = []

    def verify(email, cache_path=None, *, patient=False):
        asked.append((email, patient, Path(cache_path).name if cache_path else None))
        return {"email": email, "verdict": SAFE, "provider": "test", "cached": False}
    monkeypatch.setattr(eb.ev, "verify", verify)
    s = run(eb, registry=True)                                                              # dry: the verifier's cache only
    assert not asked and s["registry"]["patient_rechecked"] == 1 and not s["registry"].get("patient_safe")
    s = run(eb, registry=True, apply=True)
    assert asked == [("deals@mike-homes.example", True, "verify_cache.db")] and s["registry"]["patient_safe"] == 1
    rows = by_name(registry(eb))
    assert rows["Mike Homes LLC"]["email"] == "deals@mike-homes.example" and rows["Mike Homes LLC"]["email_verdict"] == SAFE
    assert rows["November Homes LLC"]["email"] == ""


# -- 2026-12-04: Tavily never finds an address for buyer marketing ---------------------------------------------------------------------------
# Every lookup here feeds a cold partner note (a buyer pitch), and Tavily's terms bar using it for unsolicited marketing. contact_enrichment
# keeps Tavily out of company lookups unless CONTACT_ENRICHMENT_TAVILY_COMPANIES=on, but uses it for every AGENT lookup (TAVILY_FOR_AGENTS:
# a listing inquiry answers the agent's own listing), so an investor-friendly agent in the buyer registry must have it kept out here.
class _Resp:
    def __init__(self, data, status=200):
        self.status_code, self._data, self.headers = status, data, {}

    def json(self):
        return self._data


class _Web:
    """free_lead_sourcing._http for the REAL engine.contact_enrichment: Hunter and Serper know nothing, Tavily holds the agent's (invented)
    address. Every request is kept; anything else fails the test."""

    def __init__(self):
        self.calls: list[tuple[str, str]] = []

    def __call__(self, method, url, **kw):
        self.calls.append((method, url))
        if url == "https://api.hunter.io/v2/account":
            return _Resp({"data": {"requests": {"credits": {"remaining": 40}}}})
        if url.startswith("https://api.hunter.io/v2/"):
            return _Resp({"data": None})
        if url == "https://google.serper.dev/search":
            return _Resp({"organic": [], "credits": 1})
        if url == "https://api.tavily.com/usage":
            return _Resp({"key": {"usage": 10, "limit": 1000}, "account": {"plan_usage": 10, "plan_limit": 1000}})
        if url == "https://api.tavily.com/search":
            return _Resp({"results": [{"url": "https://ohio-agents.test/quinn", "title": "Quinn Sample",
                                       "content": "Quinn Sample of Samplecrest Realty, quinn.sample@samplecrest.test"}]})
        raise AssertionError(f"unexpected HTTP {method} {url}")

    def tavily(self):
        return [u for _m, u in self.calls if u == "https://api.tavily.com/search"]

    def searched(self):
        return [u for _m, u in self.calls if u == "https://google.serper.dev/search"]


@pytest.fixture()
def real_ce(eb, tmp_path, monkeypatch):
    """The real engine.contact_enrichment on a fake web: provider keys that are not real ones, every file under tmp_path, no robots.txt
    read and no verifier call (every address it is asked about is SAFE)."""
    monkeypatch.setenv("LEAD_SOURCING_DB", str(tmp_path / "lead_sourcing" / "ledger.db"))
    monkeypatch.setenv("EMAIL_VERIFY_CACHE", str(tmp_path / "verify.db"))
    monkeypatch.delenv("CONTACT_ENRICHMENT_TAVILY_COMPANIES", raising=False)
    for key in ("HUNTER_API_KEY", "SERPER_API_KEY", "TAVILY_API_KEY", "JINA_API_KEY", "FIRECRAWL_API_KEY"):
        monkeypatch.setenv(key, f"{key.lower()}-TEST")
    ce = importlib.import_module("engine.contact_enrichment")        # every fake an earlier test installed was taken out by monkeypatch
    fls = ce.fls
    assert hasattr(fls, "reset_run_state") and hasattr(ce, "find_agent_email")
    fls.reset_run_state()
    monkeypatch.setattr(fls, "policy", lambda: fls.normalize_policy({}))
    monkeypatch.setattr(ce, "_raw_budgets", lambda: {})
    monkeypatch.setattr(ce.ev, "millionverifier_cap", lambda: 50)
    monkeypatch.setattr(ce, "_robots_ok", lambda url: (True, "test"))
    monkeypatch.setattr(ce, "_verify", lambda email: SAFE)
    web = _Web()
    monkeypatch.setattr(fls, "_http", web)
    yield types.SimpleNamespace(ce=ce, web=web)
    fls.reset_run_state()


def test_a_registry_agent_is_never_looked_up_through_tavily_unless_the_operator_switched_it_on(eb, na, real_ce, monkeypatch):
    """The review's probe, through the real contact_enrichment: an investor-friendly listing agent in the buyer registry, Serper finding
    nothing usable (the case where contact_enrichment hands an agent lookup to Tavily), the weekly hook's live run with no switch."""
    ce, web = real_ce.ce, real_ce.web
    before = (getattr(ce, "TAVILY_FOR_AGENTS", None), getattr(ce, "_tavily", None))
    write_registry(eb, [reg_row("Quinn Sample (Samplecrest Realty)", role="Investor-friendly listing agent, Samplecrest Realty",
                                market="Testville, OH")])
    s = run(eb, registry=True, apply=True)                                  # the weekly hook's run: live, no switch
    assert s["searches"] == 1 and len(web.searched()) == 1                  # the lookup ran (Serper found nothing usable) ...
    assert web.tavily() == [] and registry(eb)[0]["email"] == ""            # ... and Tavily was never asked
    assert (getattr(ce, "TAVILY_FOR_AGENTS", None), getattr(ce, "_tavily", None)) == before         # contact_enrichment as it was
    if before[0] is not True:                                               # (a contract A that never asks Tavily about an agent)
        return
    # A listing inquiry about the same agent still may ask Tavily, and its answer is now in the cache under the very same query ...
    out = ce.find_agent_email("Quinn Sample", brokerage="Samplecrest Realty", city="Testville", state="OH", now=NOW, want_phone=False)
    assert len(web.tavily()) == 1 and out["source"] == "tavily" and out["email"] == "quinn.sample@samplecrest.test"
    s = run(eb, registry=True, force=True)                                  # ... which a dry run never reads for buyer marketing
    assert s["registry"]["no_contact_found"] == 1 and len(web.tavily()) == 1
    monkeypatch.setenv("CONTACT_ENRICHMENT_TAVILY_COMPANIES", "on")         # the operator's switch lets buyer marketing use it too
    run(eb, registry=True, apply=True, force=True)
    [row] = registry(eb)
    assert row["email"] == "quinn.sample@samplecrest.test" and row["email_source"] == "tavily"


def test_a_contact_tavily_found_is_never_stored_without_the_switch_and_both_come_back_with_it(eb, na, monkeypatch):
    monkeypatch.delenv("CONTACT_ENRICHMENT_TAVILY_COMPANIES", raising=False)
    write_registry(eb, [reg_row("Pat Example", role="Renovated resale listing agent", phone=""), reg_row("Romeo Homes LLC", phone="")])
    ce = install(monkeypatch, "engine.contact_enrichment", make_ce({          # contract A answering from Tavily anyway (a regression)
        "Pat Example": answer("pat.example@example-mail.example", SAFE, "(513) 555-0188", source="tavily"),
        "Romeo Homes LLC": answer("deals@romeo-homes.example", SAFE, "(513) 555-0189", source="tavily")}))
    s = run(eb, registry=True, apply=True)
    assert all(r["email"] == "" and r["phone"] == "" for r in registry(eb)) and s["registry"]["tavily_off_buyer_marketing"] == 2
    assert [c["tavily"] for c in ce.calls] == [False, False]
    monkeypatch.setenv("CONTACT_ENRICHMENT_TAVILY_COMPANIES", "on")
    ce.calls.clear()
    s = run(eb, registry=True, apply=True, force=True)
    rows = by_name(registry(eb))
    assert rows["Pat Example"]["email"] == "pat.example@example-mail.example" and rows["Romeo Homes LLC"]["phone"] == "(513) 555-0189"
    assert [c["tavily"] for c in ce.calls] == [True, True] and s["registry"]["filled_email"] == 2


def test_an_agent_lookup_that_cannot_be_kept_away_from_tavily_is_never_made(eb, na, monkeypatch):
    monkeypatch.delenv("CONTACT_ENRICHMENT_TAVILY_COMPANIES", raising=False)
    write_registry(eb, [reg_row("Pat Example", role="Renovated resale listing agent"), reg_row("Romeo Homes LLC")])
    ce = make_ce()
    del ce.TAVILY_FOR_AGENTS, ce._tavily                       # a contact_enrichment with no switch to turn off
    install(monkeypatch, "engine.contact_enrichment", ce)
    for apply in (False, True):                                 # a dry run neither (its cache holds Tavily's answers too)
        ce.calls.clear()
        s = run(eb, registry=True, apply=apply)
        assert [c["name"] for c in ce.calls] == ["Romeo Homes LLC"]    # a company rests on contract A's own switch
        assert s["errors"]["find_agent_email_tavily_unguarded"] == 1 and s["registry"]["search_error"] == 1
    told: list = []

    def find_agent_email(name, *, brokerage=None, office_domain=None, city=None, state=None, phone=None, dry=False, now=None,
                         allow_tavily=True):
        told.append(allow_tavily)
        return answer()
    ce.find_agent_email = find_agent_email                      # a version that takes the word itself
    s = run(eb, registry=True, apply=True, force=True)
    assert told == [False] and "find_agent_email_tavily_unguarded" not in s["errors"]
    monkeypatch.setenv("CONTACT_ENRICHMENT_TAVILY_COMPANIES", "on")
    s = run(eb, registry=True, apply=True, force=True)
    assert told == [False, True] and not s["errors"]            # the operator's switch: nothing is kept out


def test_contact_enrichment_s_tavily_switch_is_put_back_after_a_lookup_that_failed(eb, na, monkeypatch):
    monkeypatch.delenv("CONTACT_ENRICHMENT_TAVILY_COMPANIES", raising=False)
    write_registry(eb, [reg_row("Pat Example", role="Renovated resale listing agent")])
    ce = install(monkeypatch, "engine.contact_enrichment", make_ce(on_call=lambda key: (_ for _ in ()).throw(RuntimeError("down"))))
    s = run(eb, registry=True, apply=True)
    assert s["errors"]["find_agent_email:RuntimeError"] == 1 and ce.calls[0]["tavily"] is False
    assert ce.TAVILY_FOR_AGENTS is True and ce._tavily is ce.tavily_step


@pytest.mark.parametrize("value,module_says,on", [("on", None, True), ("1", None, True), (" TRUE ", None, True), ("yes", None, True),
                                                  ("", None, False), ("off", None, False), ("enabled", None, False),
                                                  ("on", False, False), ("on", "raise", False), ("on", True, True)])
def test_the_tavily_switch_is_read_the_way_contact_enrichment_reads_it_and_off_wins(eb, monkeypatch, value, module_says, on):
    monkeypatch.setenv("CONTACT_ENRICHMENT_TAVILY_COMPANIES", value)
    ce = install(monkeypatch, "engine.contact_enrichment", make_ce())
    if module_says == "raise":
        ce._tavily_for_companies = lambda: (_ for _ in ()).throw(RuntimeError("unreadable"))
    elif module_says is not None:
        ce._tavily_for_companies = lambda: module_says
    assert eb.tavily_for_buyer_marketing(ce) is on
    assert eb.provenance_problem("tavily", "https://example-firm.example/team") == (None if on else "tavily_off_buyer_marketing")
    assert eb.provenance_problem("serper", "https://example-firm.example/team") is None           # the other sources: unchanged
    assert eb.provenance_problem("tavily", "https://www.zillow.com/x") == "denied_evidence"         # a denied host is refused first


def test_a_contact_enrichment_that_ignores_its_own_switch_still_reaches_no_tavily(eb, na, monkeypatch):
    monkeypatch.delenv("CONTACT_ENRICHMENT_TAVILY_COMPANIES", raising=False)
    write_registry(eb, [reg_row("Pat Example", role="Renovated resale listing agent")])
    ce = make_ce()
    reasons: list = []

    def find_agent_email(name, *, dry=False, now=None, **kw):  # asks for Tavily's answer whatever TAVILY_FOR_AGENTS says
        got = ce._tavily(types.SimpleNamespace(note=reasons.append), name)
        return {**answer(), "reasons": list(reasons), "spent": {}, "checked": 0} if got is None else answer("x@example.test", SAFE)
    ce.find_agent_email = find_agent_email
    install(monkeypatch, "engine.contact_enrichment", ce)
    s = run(eb, registry=True, apply=True)
    assert not [c for c in ce.calls if c["fn"] == "tavily"] and reasons == ["tavily_off_buyer_marketing"]
    assert s["provider_reasons"] == {"tavily_off_buyer_marketing": 1} and ce._tavily is ce.tavily_step


def test_a_contact_stored_from_tavily_is_pitched_only_while_the_switch_is_on(eb, na, monkeypatch):
    """--partners reads a stored contact's source again: an address Tavily found while CONTACT_ENRICHMENT_TAVILY_COMPANIES was on gets no
    partner note once the switch is off, a phone Tavily found stays off the item, evidence on a denied host is never pitched; the switch
    brings the Tavily ones back. A phone with no source of ours (a pack's, the operator's) is not judged."""
    monkeypatch.delenv("CONTACT_ENRICHMENT_TAVILY_COMPANIES", raising=False)
    stamp = "2026-12-02T00:00:00Z"
    write_registry(eb, [
        reg_row("Oscar Buyer LLC", email="deals@oscar-buyer.example", verdict=SAFE, phone="", email_source="tavily",
                email_evidence_url="https://oscar-buyer.example/contact", enriched_at=stamp),
        reg_row("Papa Buyer LLC", email="deals@papa-buyer.example", verdict=SAFE, phone="(513) 555-0161", email_source="serper",
                email_evidence_url="https://papa-buyer.example/team", phone_source="tavily",
                phone_evidence_url="https://papa-buyer.example/team", enriched_at=stamp),
        reg_row("Quebec Buyer LLC", email="deals@quebec-buyer.example", verdict=SAFE, phone="(513) 555-0162", email_source="hunter",
                enriched_at=stamp),
        reg_row("Uniform Buyer LLC", email="deals@uniform-buyer.example", verdict=SAFE, phone="", email_source="serper",
                email_evidence_url="https://www.zillow.com/profile/uniform", enriched_at=stamp)])
    fls = install(monkeypatch, "engine.free_lead_sourcing", make_fls(na))
    s = run(eb, partners=True, apply=True)
    built = {b["to"]: b for b in fls.calls["build"]}
    assert sorted(built) == ["deals@papa-buyer.example", "deals@quebec-buyer.example"]
    assert "phone" not in built["deals@papa-buyer.example"] and built["deals@quebec-buyer.example"]["phone"] == "(513) 555-0162"
    p = s["partners"]
    assert (p["tavily_off_buyer_marketing"], p["denied_evidence"], p["phone_left_out:tavily_off_buyer_marketing"], p["appended"]) == (1, 1, 1, 2)
    assert sorted(i["to"] for i in json.loads(na.PARTNER_QUEUE_PATH.read_text())["items"]) == sorted(built)
    na.atomic_write_json(na.PARTNER_QUEUE_PATH, {"items": [], "hold": []})
    fls.calls["build"].clear()
    monkeypatch.setenv("CONTACT_ENRICHMENT_TAVILY_COMPANIES", "on")         # the operator's switch: the Tavily contacts come back
    s = run(eb, partners=True, apply=True)
    built = {b["to"]: b for b in fls.calls["build"]}
    assert sorted(built) == ["deals@oscar-buyer.example", "deals@papa-buyer.example", "deals@quebec-buyer.example"]
    assert built["deals@papa-buyer.example"]["phone"] == "(513) 555-0161"
    assert s["partners"]["denied_evidence"] == 1 and "tavily_off_buyer_marketing" not in s["partners"]   # a denied host: never


def test_an_answer_from_a_lookup_that_paid_for_tavily_is_refused_whole_and_reported(eb, na, monkeypatch):
    """A contract A that reached Tavily anyway (its own refactor, a re-export the guard can't switch off): its answer says "jina" (a page
    Tavily surfaced, read through Jina), but "spent" names Tavily. Nothing from it is kept, the guard's failure is an error in the report,
    and with the operator's switch on the same answer fills the row."""
    monkeypatch.delenv("CONTACT_ENRICHMENT_TAVILY_COMPANIES", raising=False)
    write_registry(eb, [reg_row("Pat Example", role="Renovated resale listing agent", phone=""), reg_row("Romeo Homes LLC", phone="")])
    via_tavily = {"spent": {"serper": 1, "tavily": 1}, "source": "jina", "url": "https://pat-example-homes.example/about"}
    ce = install(monkeypatch, "engine.contact_enrichment", make_ce({
        "Pat Example": answer("pat.example@example-mail.example", SAFE, "(513) 555-0190", **via_tavily),
        "Romeo Homes LLC": answer("deals@romeo-homes.example", SAFE, "(513) 555-0191", **via_tavily)}))
    s = run(eb, registry=True, apply=True)
    assert all(r["email"] == "" and r["phone"] == "" for r in registry(eb))
    assert s["registry"]["tavily_off_buyer_marketing"] == 2 and s["spent"]["tavily"] == 2
    assert s["errors"]["find_agent_email_tavily_used_despite_guard"] == 1 and s["errors"]["find_company_contact_tavily_used_despite_guard"] == 1
    assert eb.judge_result(answer("x@example-mail.example", SAFE, spent={"tavily": 0}), stops=eb.Stops(), taken_emails=set(),
                           taken_phones=set()).code == ""                       # nothing paid to Tavily: judged as usual
    monkeypatch.setenv("CONTACT_ENRICHMENT_TAVILY_COMPANIES", "on")
    ce.calls.clear()
    s = run(eb, registry=True, apply=True, force=True)
    rows = by_name(registry(eb))
    assert rows["Pat Example"]["email"] == "pat.example@example-mail.example" and rows["Romeo Homes LLC"]["phone"] == "(513) 555-0191"
    assert not s["errors"] and s["registry"]["filled_email"] == 2


def test_an_answer_that_cannot_be_kept_costs_no_patient_verifier_credit(eb, na, monkeypatch, tmp_path):
    monkeypatch.setenv("EMAIL_VERIFY_CACHE", str(tmp_path / "verify_cache.db"))
    monkeypatch.delenv("CONTACT_ENRICHMENT_TAVILY_COMPANIES", raising=False)
    write_registry(eb, [reg_row("Mike Homes LLC", phone="(513) 555-0145"), reg_row("November Homes LLC", phone="(513) 555-0146"),
                        reg_row("Oscar Homes LLC", phone="(513) 555-0147"), reg_row("Papa Homes LLC", phone="(513) 555-0148")])
    install(monkeypatch, "engine.contact_enrichment", make_ce({
        "Mike Homes LLC": answer("deals@mike-homes.example", FAIL, source="tavily"),
        "November Homes LLC": answer("deals@november-homes.example", FAIL, spent={"tavily": 1}),
        "Oscar Homes LLC": answer("deals@oscar-homes.example", FAIL, url="https://www.zillow.com/profile/oscar"),
        "Papa Homes LLC": answer("deals@papa-homes.example", FAIL)}))              # the one that may still be kept
    asked = []

    def verify(email, cache_path=None, *, patient=False):
        asked.append(email)
        return {"email": email, "verdict": SAFE, "provider": "test", "cached": False}
    monkeypatch.setattr(eb.ev, "verify", verify)
    s = run(eb, registry=True, apply=True)
    assert asked == ["deals@papa-homes.example"] and s["registry"]["patient_rechecked"] == 1
    assert [r["name"] for r in registry(eb) if r["email"]] == ["Papa Homes LLC"]


# -- the ZIP filter (contract C3: a P1_BUYER_BLITZ round from engine/priority_directives.run_cycle) -----------------------------------
def make_zip_bs(rows):
    """engine.buyer_sourcing with the ZIP keyword: discover_repeat_buyers(zips=[...]) keeps a company whose recorded ZIPs name one."""
    calls: list[dict] = []
    bs = types.ModuleType("engine.buyer_sourcing")

    def discover_repeat_buyers(markets=None, *, since_days=365, min_purchases=2, limit=200, dry=False, now=None, zips=None):
        calls.append({"markets": markets, "zips": zips, "dry": dry, "limit": limit})
        want = set(zips) if zips is not None else None
        return [dict(r) for r in rows if (markets is None or r["market"] in markets) and (want is None or set(r["zips"]) & want)]

    bs.discover_repeat_buyers = discover_repeat_buyers
    bs.last_report = lambda: {"sources": [{"market": "columbus", "status": "ok", "reason": None, "returned": len(rows)}]}
    bs.calls = calls
    return bs


def test_a_zip_filter_searches_only_the_registry_rows_placed_in_those_zips(eb, na, monkeypatch, capsys):
    names = ("Alpha Homes LLC", "Bravo Homes LLC", "Charlie Homes LLC", "Delta Homes LLC", "Echo Homes LLC")
    write_registry(eb, [reg_row("Alpha Homes LLC", phone=""),                                          # box "45211 fixers": elsewhere
                        reg_row("Bravo Homes LLC", phone="", box="ZIPs 45205, 45214; $40K-$150K"),
                        reg_row("Charlie Homes LLC", phone="", box="fixers", zips=["45205"]),
                        reg_row("Delta Homes LLC", phone="", box="call 5554520501"),                  # a (fictional) phone holding 45205: no ZIP
                        reg_row("Echo Homes LLC", phone="", box="", market="Cincinnati, OH 45205")])
    ce = install(monkeypatch, "engine.contact_enrichment", make_ce({n: answer(f"deals@{n.split()[0].lower()}-homes.example", SAFE) for n in names}))
    s = run(eb, registry=True, zips=("4520",))                                      # no valid ZIP: nobody is placed, never everybody
    assert not ce.calls and (s["registry"]["candidates"], s["registry"]["outside_zips"], s["zips"]) == (0, 5, [])
    s = run(eb, registry=True, apply=True, zips=("45205",), source="blitz")
    assert sorted(c["name"] for c in ce.calls) == ["Bravo Homes LLC", "Charlie Homes LLC", "Echo Homes LLC"]
    assert (s["registry"]["candidates"], s["registry"]["outside_zips"], s["zips"], s["source"]) == (3, 2, ["45205"], "blitz")
    rows = by_name(registry(eb))
    assert rows["Alpha Homes LLC"]["email"] == rows["Delta Homes LLC"]["email"] == "" and rows["Bravo Homes LLC"]["email_verdict"] == SAFE
    assert s["manual_apply_recorded"] is False                                      # a blitz is not the operator's own --apply
    assert "ZIPs 45205" in "\n".join(eb.summary_lines(s))


def test_discovery_under_a_zip_filter_asks_buyer_sourcing_for_those_zips_and_filters_again(eb, na, monkeypatch):
    found = [disc("EXAMPLE CAPITAL LLC", market="columbus", zips=("43206", "43211")), disc("SAMPLE HOLDINGS LLC", market="columbus", zips=("43205",)),
             disc("NOZIP HOMES LLC", market="columbus", zips=())]
    write_registry(eb, [])
    bs = install(monkeypatch, "engine.buyer_sourcing", make_zip_bs(found))
    ce = install(monkeypatch, "engine.contact_enrichment", make_ce({e["entity"]: answer(f"deals@{e['entity'].split()[0].lower()}.example", SAFE)
                                                                    for e in found}))
    s = run(eb, discover=True, apply=True, markets=["columbus"], zips=("43206",), source="blitz")
    assert bs.calls == [{"markets": ["columbus"], "zips": ["43206"], "dry": False, "limit": eb.DISCOVER_POOL}]
    assert [c["name"] for c in ce.calls] == ["EXAMPLE CAPITAL LLC"] and s["discover"]["new_rows"] == 1
    [row] = registry(eb)
    assert row["zips"] == ["43206", "43211"] and row["box"].startswith("ZIPs 43206, 43211;") and row["market"] == "Columbus, OH"
    write_registry(eb, [])                                                          # a buyer_sourcing without the keyword: filtered here
    old = install(monkeypatch, "engine.buyer_sourcing", make_bs(found))
    ce.calls.clear()
    s = run(eb, discover=True, zips=("43206",), force=True)
    assert "zips" not in old.calls[0] and s["discover"]["zip_filter_here_only"] == 1 and s["discover"]["outside_zips"] == 2
    assert [c["name"] for c in ce.calls] == ["EXAMPLE CAPITAL LLC"]
    s = run(eb, discover=True, zips=("abcde",))                                     # no valid ZIP: no source is asked at all
    assert len(old.calls) == 1 and s["discover"]["no_valid_zip"] == 1


def test_a_zip_filter_pitches_only_the_buyers_placed_in_those_zips(eb, na, monkeypatch):
    write_registry(eb, [enriched("Alpha Buyer LLC", "deals@alpha-buyer.example", box="43206 fixers", market="Columbus, OH"),
                        enriched("Bravo Buyer LLC", "deals@bravo-buyer.example", box="43211 fixers", market="Columbus, OH")])
    fls = install(monkeypatch, "engine.free_lead_sourcing", make_fls(na))
    s = run(eb, partners=True, apply=True, zips=("43206",), source="blitz")
    assert fls.calls["append"] == [("partners", ["P-deals-alpha-buyer-example"], False)]
    assert (s["partners"]["candidates"], s["partners"]["outside_zips"], s["partners"]["appended"]) == (1, 1, 1)


def test_the_time_box_stops_new_searches_and_keeps_what_was_found(eb, na, monkeypatch):
    names = ("Alpha Homes LLC", "Bravo Homes LLC", "Charlie Homes LLC")
    write_registry(eb, [reg_row(n, phone="") for n in names])
    clock = [1000.0]
    monkeypatch.setattr(eb, "_clock", lambda: clock[0])

    def fifty_seconds(_key):
        clock[0] += 50.0
    install(monkeypatch, "engine.contact_enrichment", make_ce({n: answer(f"deals@{n.split()[0].lower()}-homes.example", SAFE) for n in names},
                                                              on_call=fifty_seconds))
    s = run(eb, registry=True, apply=True, seconds=90)
    assert s["searches"] == 2 and s["registry"]["time_box"] == 1 and s["registry"]["filled_email"] == 2
    assert sum(1 for r in registry(eb) if r["email"]) == 2


def test_row_zips_reads_listed_zips_and_lone_five_digit_numbers_the_way_the_blitz_counts_them(eb):
    from engine import priority_directives as pdirs
    rows = [{"zips": ["43206", "4321", "43211-0001"], "box": "fixers"}, {"box": "ZIPs 45205, 45211; $40K-$150K; 3 recorded purchases (last 2026-11-02)"},
            {"box": "call 5554520501 or 555-452-0501"}, {"market": "Columbus, OH 43205"}, {"zips": "43206", "box": None}, {}]
    assert [sorted(eb.row_zips(r)) for r in rows] == [["43206", "43211"], ["45205", "45211"], [], ["43205"], [], []]
    assert all(eb.row_zips(r) == pdirs.row_zips(r) for r in rows)
    assert eb.zip_set(["43206", "43206-1234", "4320", 43205, "abcde"]) == {"43206", "43205"} and eb.zip_set("43206, 43205") == {"43206", "43205"}
    assert eb.in_zips(rows[0], None) and not eb.in_zips(rows[0], frozenset()) and eb.in_zips(rows[0], frozenset({"43211"}))


def test_the_cli_takes_zips_and_refuses_one_that_is_not_five_digits(eb, na, monkeypatch, capsys):
    write_registry(eb, [reg_row("Alpha Homes LLC", phone="")])
    install(monkeypatch, "engine.contact_enrichment", make_ce())
    assert eb.main(["--registry", "--zips", "45211", "--json", "--now", "2026-12-03T10:00"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["zips"] == ["45211"] and out["registry"]["candidates"] == 1
    assert eb.main(["--registry", "--zips", "4521", "--now", "2026-12-03T10:00"]) == 2 and "--zips" in capsys.readouterr().err
    assert eb.main(["--registry", "--zips", "45205", "--now", "2026-12-03T10:00"]) == 0
    assert "ZIPs 45205" in capsys.readouterr().out


# -- test isolation: the script reads THIS test's sender ---------------------------------------------------------------------------------
@pytest.fixture()
def swapped_sender(tmp_path, monkeypatch):
    """What tests/test_presend_gate.py's sender fixture leaves for the test files after it (a full run's order: this file, test_presend_gate,
    test_priority_directives). Listed before `eb` so it runs before `na` and `eb`: the script imported (keeping the sender object it found),
    then the sender popped from sys.modules (put back after this test), so the next import of it is a new object. Returns the object the
    script was holding."""
    earlier = tmp_path / "earlier_test"
    monkeypatch.setenv("NATIONAL_AUTOPILOT_DROPS", str(earlier))
    monkeypatch.setenv("CEO_STATE_DIR", str(earlier / "state"))
    monkeypatch.setenv("SMTP_USER", "operator@example.com")
    sys.path.insert(0, str(ROOT / "scripts"))
    try:
        held = importlib.import_module("enrich_buyers").na
    finally:
        sys.path.remove(str(ROOT / "scripts"))
    monkeypatch.delitem(sys.modules, "national_autopilot", raising=False)
    return held


def test_the_script_reads_this_tests_stop_list_and_queue_after_another_file_swapped_the_sender_module(swapped_sender, eb, na):
    assert swapped_sender is not na and swapped_sender.PARTNER_QUEUE_PATH != na.PARTNER_QUEUE_PATH     # the situation, reproduced
    stop_list(na, dnc=["deals@stopped-buyer.example"], bounced=["deals@gone-buyer.example"])
    stops = eb.Stops.load()                                       # this test's stop list, never an earlier test's folder
    assert stops.email_stopped("deals@stopped-buyer.example") and stops.email_bounced("deals@gone-buyer.example")
    na.atomic_write_json(na.PARTNER_QUEUE_PATH, {"items": [{"id": "P-1", "to": "deals@queued-buyer.example"}], "hold": []})
    assert [i["to"] for i in eb.na.partner_file()["items"]] == ["deals@queued-buyer.example"]     # what --partners and the blitz count read
    assert eb.na is na and eb.irp.na is na and eb.irp.esp.na is na                                     # the script, the importer, the SMS pack
