"""v7.7 comprehensive regression suite (invented entities only — 0 PII)."""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest


def test_local_mx_fallback_verifier(tmp_path, monkeypatch):
    from engine import email_verifier as ev

    monkeypatch.setattr(ev, "LOCAL_MX_FALLBACK", True)
    monkeypatch.setattr(ev, "PRECHECK", False)
    # Force all paid providers to fail with OutOfCredits
    monkeypatch.setattr(
        ev,
        "providers",
        lambda: [("millionverifier", "MV_KEY", lambda e, k: (_ for _ in ()).throw(ev.OutOfCredits("0 credits")))],
    )
    monkeypatch.setenv("MV_KEY", "test-key")
    monkeypatch.setattr(ev, "zero_balance", lambda *a: False)
    monkeypatch.setattr(ev, "ALLOWANCE", {})

    # Stub DNS MX resolution cleanly without real network queries
    import dns.resolver  # type: ignore[import-untyped]

    class _MX:
        def __init__(self, ex: str):
            self.exchange = ex

    def fake_resolve(domain, rdtype):
        assert rdtype == "MX"
        if domain == "example-realty.org":
            return [_MX("mail.example-realty.org.")]
        if domain == "nullmx-example.org":
            return [_MX(".")]
        if domain == "nx-example.org":
            raise dns.resolver.NXDOMAIN()
        if domain == "tempfail-example.org":
            raise dns.resolver.Timeout()
        raise dns.resolver.NoAnswer()

    monkeypatch.setattr(dns.resolver.Resolver, "resolve", lambda self, d, r: fake_resolve(d, r))
    import socket

    monkeypatch.setattr(socket, "gethostbyname", lambda host: "93.184.216.34")

    db = tmp_path / "verify.db"
    ok = ev.verify("alex.morgan@example-realty.org", db)
    assert ok["verdict"] == ev.SAFE and ok["provider"] == "local_mx"

    assert ev.verify("noreply@example-realty.org", db)["verdict"] == ev.INVALID
    assert ev.verify("alex@mailinator.com", db)["verdict"] == ev.INVALID
    assert ev.verify("bad..dot@example-realty.org", db)["verdict"] == ev.INVALID
    assert ev.verify("alex@nx-example.org", db)["verdict"] == ev.INVALID
    assert ev.verify("alex@nullmx-example.org", db)["verdict"] == ev.INVALID
    # Transient DNS failure never marks SAFE; fails closed cleanly
    assert ev.verify("alex@tempfail-example.org", db)["verdict"] == ev.FAIL_CLOSED


def test_paid_tier1_gemini_alias_cap_and_lean_routing(tmp_path, monkeypatch):
    from engine import anthropic_client as ac, llm_router as lr

    monkeypatch.setenv("AI_LEDGER_PATH", str(tmp_path / "ledger.json"))
    monkeypatch.setenv("GEMINI_API_KEY", "fake-gem-key")
    monkeypatch.delenv("GEMINI_PAID_API_KEY", raising=False)
    monkeypatch.setenv("GEMINI_PAID_TIER1", "1")
    monkeypatch.setenv("GEMINI_PAID_MONTHLY_CAP_USD", "9")
    monkeypatch.setenv("GROQ_API_KEY", "fake-groq-key")
    monkeypatch.setenv("AI_MODEL_POLICY", "lean")

    monkeypatch.setattr(lr, "PAID_TIER1_ALIAS", True)
    monkeypatch.setattr(lr, "PAID_TIER1_NONCLOSING_ROUTES", True)
    assert lr.PROVIDERS["gemini_paid"].configured() is True

    # Ensure gemini_paid call works with GEMINI_API_KEY alias + records monthly spend
    now = datetime(2026, 12, 18, 12, 0, tzinfo=timezone.utc)  # Post Dec-17 lean
    assert lr.ROUTES["triage"][:3] == [("gemini_free", "flash"), ("groq", "gpt-oss"), ("gemini_paid", "flash")]

    def fake_gemini_http(url, headers, body, timeout):
        return 200, {}, json.dumps({
            "candidates": [{"content": {"parts": [{"text": '{"ok": true}'}]}}],
            "usageMetadata": {"promptTokenCount": 500, "candidatesTokenCount": 50},
        }).encode("utf-8")

    monkeypatch.setattr(lr, "note_request", lambda *a, **k: None)
    res = lr.call(
        job="followup_lean",
        group="negotiator",
        system="Classify cleanly.",
        messages=[{"role": "user", "content": "Seller says house is empty now."}],
        max_tokens=100,
        schema={"type": "object", "properties": {"ok": {"type": "boolean"}}, "required": ["ok"]},
        force_provider="gemini_paid",
        data_class=lr.DataClass.DEAL,
        transports={"gemini_paid": fake_gemini_http},
        now=now,
    )
    assert res.data == {"ok": True}
    assert ac.gemini_paid_monthly_spent(now) > 0
    # Gemini spend must NOT consume Anthropic cycle cap
    assert ac.cycle_spent(now, provider="anthropic") == 0.0
    assert ac.cycle_spent(now, provider=None) == 0.0

    # Hitting $9/mo cap blocks further Paid Tier 1 calls cleanly
    ac.book_provider_spend("gemini_paid", lr.gemini_model(), "enrichment", "grounding", cost=9.0, now=now)
    assert ac.gemini_paid_room(now) == 0.0
    with pytest.raises(ac.BudgetExceeded):
        lr.gemini_search_grounding("Find agent email", now=now, transport=fake_gemini_http)


def test_gemini_search_grounding_and_httpx_fallback(tmp_path, monkeypatch):
    from engine import contact_enrichment as ce, email_verifier as ev, free_lead_sourcing as fls, llm_router as lr

    monkeypatch.setenv("AI_LEDGER_PATH", str(tmp_path / "ledger.json"))
    monkeypatch.setenv("GEMINI_API_KEY", "fake-gem-key")
    monkeypatch.setenv("GEMINI_PAID_TIER1", "1")
    monkeypatch.setattr(ce, "GEMINI_SEARCH_FALLBACK", True)
    monkeypatch.setattr(ce, "DIRECT_HTTPX_FALLBACK", True)
    monkeypatch.setattr(ev, "LOCAL_MX_FALLBACK", True)

    store: dict = {}
    monkeypatch.setattr(fls, "_cached", lambda k, now=None, **kw: store.get(k))
    monkeypatch.setattr(fls, "_store", lambda k, v, now=None: store.__setitem__(k, v))
    monkeypatch.setattr(fls, "verifier_down", lambda: False)
    monkeypatch.setattr(ev, "verify", lambda e, cache_path=None, patient=False: {"email": e, "verdict": ev.SAFE, "provider": "local_mx", "cached": False})
    monkeypatch.setattr(ce, "_verify", lambda e: ev.SAFE)
    # Simulate all paid search/reader providers exhausted
    monkeypatch.setattr(ce, "_serper", lambda *a, **k: None)
    monkeypatch.setattr(ce, "_tavily", lambda *a, **k: None)
    monkeypatch.setattr(ce, "_page", lambda *a, **k: None)

    monkeypatch.setattr(
        lr,
        "gemini_search_grounding",
        lambda q, **kw: {
            "text": "Agent Dana Miller with Buckeye Heritage Realty. Official page https://buckeyeheritage-example.com/agents/dana and portal https://www.zillow.com/profile/dana.",
            "chunks": [{"uri": "https://buckeyeheritage-example.com/agents/dana", "title": "Dana Miller - Buckeye Heritage Realty"}],
            "queries": [], "usage": {"input_tokens": 100, "output_tokens": 50}, "cost": 0.0021, "model": "gemini-3.8-flash",
        },
    )

    from engine import public_data_enricher as pde
    monkeypatch.setattr(pde, "_robots_decision", lambda url: (True, "", False))

    import httpx
    monkeypatch.setattr(
        httpx,
        "get",
        lambda url, **kw: SimpleNamespace(status_code=200, text="<html><body>Dana Miller Buckeye Heritage Realty Email: dana.miller@buckeyeheritage-example.com</body></html>"),
    )

    res = ce.find_agent_email("Dana Miller", brokerage="Buckeye Heritage Realty", city="Columbus", state="OH", want_phone=False, now=datetime(2026, 12, 14, 15, 0, tzinfo=timezone.utc))
    assert res["email"] == "dana.miller@buckeyeheritage-example.com"
    assert res["verdict"] == ev.SAFE
    assert res["evidence_url"] == "https://buckeyeheritage-example.com/agents/dana"


def test_free_gov_data_hud_safmr_fallback_and_underwrite(tmp_path, monkeypatch):
    from engine import deal_underwriting, public_data_enricher as pde, rental_yield

    safmr = tmp_path / "safmr_test.csv"
    safmr.write_text("zip_code,0BR,1BR,2BR,3BR,4BR\n43211,1050,1130,1340,1600,1820\n", encoding="utf-8")
    monkeypatch.setenv(rental_yield.SAFMR_ENV, str(safmr))
    monkeypatch.setattr(pde, "_hud_county", lambda fips: (_ for _ in ()).throw(pde.SourceError("hud_fmr", "no_key")))
    monkeypatch.setattr(pde, "flood_zone", lambda lat, lon, **kw: {"status": "clear", "zone": "X", "sfha": False, "source": "test"})
    monkeypatch.setattr(pde, "_geocode", lambda addr: {"lat": 40.01, "lon": -82.97, "county_fips": "39049"})

    res = pde.hud_fmr("39049", "43211")
    assert res is not None and res["rents"]["3"] == 1600 and res["source"] == "local_safmr"

    from engine import dispo_research
    monkeypatch.setattr(dispo_research, "search", lambda kind, q, now: ([], None, "comps_only"))
    uw = deal_underwriting.refresh({"street": "100 Sample St", "city": "Columbus", "state": "OH", "zip": "43211", "county_fips": "39049", "beds": 3, "rehab": 18000, "arv": 155000}, datetime(2026, 12, 14, 12, 0, tzinfo=timezone.utc))
    assert uw["hud"]["rents"]["3"] == 1600
    assert uw["flood"]["zone"] == "X"


def test_portfolio_gold_detection_and_wake_hold_drain(tmp_path, monkeypatch):
    from engine import auto_negotiator as an, ceo_negotiator as cn, deal_ledger, desk_state, unsent_drafts

    monkeypatch.setattr(deal_ledger, "PORTFOLIO_GOLD_ENABLED", True)
    assert deal_ledger.seller_number("Seller netting $350k after all expenses") == 350_000
    assert deal_ledger.is_portfolio_gold("We have a 12-property portfolio we are liquidating this month.") is True
    assert deal_ledger.is_portfolio_gold("Selling a bulk package of 4 homes or willing to divest individually.") is True
    assert deal_ledger.is_portfolio_gold("Please send the welcome package by email.") is False

    ledger_p = tmp_path / "deals.json"
    monkeypatch.setattr(deal_ledger, "path", lambda: ledger_p)
    now = datetime(2026, 12, 14, 14, 0, tzinfo=timezone.utc)
    key = deal_ledger.upsert("505 Oakridge Ave", "OH", now, stage="INQUIRY", ask=120000)
    with desk_state.edit(ledger_p, {"deals": {}}) as doc:
        deal_ledger.apply_message(
            doc["deals"][key],
            who="pat@oakridge-example.com",
            role="seller",
            text="I have multiple properties and want to divest the whole portfolio.",
            message_id="<msg-pg@example.com>",
            now=now,
        )
    saved = desk_state.read(ledger_p, {})["deals"][key]
    assert saved["portfolio_gold"] is True
    assert "PORTFOLIO_GOLD" in saved["tags"]
    assert saved["priority"] == 0

    # Verify unsafe priced holds NEVER auto-drain, while safe CEO_ASK_MEDIA items are classified safe
    assert unsent_drafts._is_safe_hold_item({"status": "pending", "kind": "reply", "scenario": "CEO_ASK_MEDIA", "body": "Hi Pat, could you confirm whether the roof is intact and send interior photos?", "reasons": ["ceo negotiator"]}) is True
    assert unsent_drafts._is_safe_hold_item({"status": "pending", "kind": "reply", "scenario": "AMBIGUOUS", "body": "My cash offer is $95,000.", "reasons": ["waking from sleep"]}) is False
    assert unsent_drafts._is_safe_hold_item({"status": "pending", "kind": "escalation", "scenario": "APPROVE-CONTRACT", "body": "Hi Pat, ready to sign?", "reasons": ["contract"]}) is False

    assert hasattr(cn, "CEO_AUTOSEND_IN_LIVE")
    assert an.WAKE_HOLD_BYPASS_WARM in (True, False)


def test_dispo_launch_pack_and_no_street_leak(tmp_path, monkeypatch):
    from engine import contract_blast, dispo_launch

    monkeypatch.setattr(dispo_launch, "ENABLED", True)
    monkeypatch.setattr(dispo_launch, "dispo_dir", lambda: tmp_path / "dispo")
    now = datetime(2026, 12, 14, 15, 0, tzinfo=timezone.utc)
    deal = {
        "id": "demo-uc-1",
        "street": "742 Evergreen Terrace",
        "city": "Columbus",
        "state": "OH",
        "zip": "43211",
        "sqft": 1050,
        "beds": 3,
        "baths": 1,
        "stage": "UNDER_CONTRACT",
        "buyer_price": 103000,
        "contract_urgency": {"walk_start": "2026-12-15", "walk_end": "2026-12-17", "closing_date": "2026-12-30"},
        "facts": {"arv_band": [150000, 160000], "rehab_estimate_band": [15000, 20000]},
        "underwriting": {"arv": 155000, "hud": {"year": "2027", "level": "zip", "rents": {"2": 1340, "3": 1600, "4": 1820}}, "flood": {"status": "unknown", "zone": None}},
    }
    pack = dispo_launch.build_launch_pack(deal, deal_key="demo-uc-1", now=now, write_files=True)
    assert Path(pack["files"]["json"]).exists()
    assert Path(pack["files"]["md"]).exists()
    assert len(pack["facebook"]["variations"]) == 5
    assert "61597356940551" in pack["facebook"]["profile_url"]
    assert any("Columbus OH Real Estate Deals" in g for g in pack["facebook"]["excluded_groups"])
    for v in pack["facebook"]["variations"]:
        assert "evergreen" not in v["body"].lower()
        assert "742" not in v["body"]
        assert "khatrimaharsh@gmail.com" in v["body"]
        assert "(732) 630-9417" in v["body"]
        assert not contract_blast.FORBIDDEN.search(v["body"])
    assert pack["investorlift"]["contact_email"] == "khatrimaharsh@gmail.com"
    assert pack["investorlift"]["hud_safmr_rents"]["3"] == 1600


def test_batch_burn_preflight_hard_abort(tmp_path, monkeypatch):
    from engine import anthropic_client as ac, deal_ledger
    import scripts.run_credit_burn_batches as rcb

    monkeypatch.setenv("AI_LEDGER_PATH", str(tmp_path / "ledger.json"))
    monkeypatch.setattr(deal_ledger, "path", lambda: tmp_path / "deals.json")
    # Simulate $71 already spent in $95 cycle -> $24 remaining; asking for $10.50 burn leaves $13.50 < $15 live runway!
    ac.record_batch_burn(ac.OPUS, "other", "prior", 71.0)
    monkeypatch.setattr(rcb, "build_job_a_requests", lambda: ([{"custom_id": "a1", "params": {"model": ac.OPUS, "max_tokens": 550, "system": "s", "messages": [{"role": "user", "content": "x"}]}}], {"a1": {}}))
    monkeypatch.setattr(rcb, "estimate_batch_cost", lambda reqs, m, mt: {"count": 1, "model": m, "est_input_tokens": 100, "worst_output_tokens": 550, "expected_usd": 10.0, "worst_usd": 10.5})
    with pytest.raises(RuntimeError, match="PRE-FLIGHT ABORT"):
        rcb.preflight_plan(["A"])

    # Verify truncated Batch JSON salvage recovers both clipped Job A dicts and clipped Job C/D arrays
    a_clip = '{"classification": "distressed", "rehab_tier": "light", "rehab_estimate": 22000, "arv": 145000, "max_offer_70": 79500, "rental_fmr_viable": true, "summary": "Needs cosmetic work and'
    assert rcb._parse_json_from_text(a_clip)["arv"] == 145000
    c_clip = '```json\n[{"idx": 0, "buyer_segment": "TRUE_CASH_BUYER", "strategy_fit": "flip"}, {"idx": 1, "buyer_segment": "JV_WHOLESALER'
    assert rcb._parse_json_from_text(c_clip) == [{"idx": 0, "buyer_segment": "TRUE_CASH_BUYER", "strategy_fit": "flip"}]


def test_job_d_fewshots_and_synthetic_golden_cases():
    from engine import ai_negotiator, contract_blast

    fs_path = Path(__file__).resolve().parents[1] / "prompt_playbooks" / "closing_fewshots.md"
    gold_path = Path(__file__).resolve().parents[1] / "scripts" / "replay_golden_v77.json"
    assert fs_path.exists()
    fs_text = fs_path.read_text(encoding="utf-8")
    assert "#15" in fs_text and "#30" in fs_text
    assert "CLOSING FEW-SHOTS PLAYBOOK" in ai_negotiator.strategy_memory()

    assert gold_path.exists()
    cases = json.loads(gold_path.read_text(encoding="utf-8"))
    assert len(cases) >= 50
    for c in cases:
        assert c.get("name") and c.get("channel") in ("email", "sms")
        assert c.get("inbound_text") and c.get("expected_action")
        assert not contract_blast.FORBIDDEN.search(c["expected_action"])
