"""v7.4: the saved data APIs (85% free-quota caps, ZeroBounce first, permanent verifier cache, Hunter scope, listing status / photos /
value evidence on warm deals, HUD FMR, Telnyx caller name) and the stuck scheduled-reply repair. Fake transports only; nothing reaches a
provider. Streets, names and numbers are invented."""
from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from engine import api_quota

NOW = datetime(2026, 12, 12, 16, 0, tzinfo=UTC)          # a Saturday, 11 AM ET


@pytest.fixture(autouse=True)
def _scratch(tmp_path, monkeypatch):
    """Every cache, counter and ledger in a scratch folder: nothing here touches state/ or data/."""
    monkeypatch.setenv("LEAD_SOURCING_DB", str(tmp_path / "lead_sourcing_cache.db"))
    monkeypatch.setenv("RESEARCH_USAGE_DB", str(tmp_path / "research_usage.db"))
    monkeypatch.setenv("DESK_STATE_DIR", str(tmp_path / "desk"))


# -- api_quota -------------------------------------------------------------------------------------------------------------------------
def test_caps_are_85_percent_of_each_plan_and_claims_stop_at_the_cap():
    assert api_quota.cap("zerobounce") == 85 and api_quota.cap("realtyapi") == 212 and api_quota.cap("zillapi") == 85
    assert api_quota.cap("emailable") == 70 and api_quota.cap("hunter") == 23 and api_quota.cap("attom") == 85
    taken = sum(api_quota.claim("hunter", NOW) for _ in range(30))
    assert taken == 23 and api_quota.left("hunter", NOW) == 0
    assert not api_quota.claim("hunter", NOW)


def test_monthly_counters_reset_and_totals_do_not():
    for _ in range(85):
        assert api_quota.claim("zerobounce", NOW)
    assert not api_quota.claim("zerobounce", NOW)
    next_month = datetime(2027, 1, 2, 16, tzinfo=UTC)
    assert api_quota.claim("zerobounce", next_month)
    for _ in range(70):
        api_quota.claim("emailable", NOW)
    assert not api_quota.claim("emailable", next_month)       # a one-time allowance never comes back


def test_an_env_override_wins_and_zero_turns_a_provider_off(monkeypatch):
    monkeypatch.setenv("API_QUOTA_ATTOM", "0")
    assert api_quota.cap("attom") == 0 and not api_quota.claim("attom", NOW)


def test_the_counter_lives_in_the_ledger_beside_the_ai_spend(tmp_path):
    from engine import anthropic_client as ac
    api_quota.claim("realtyapi", NOW)
    raw = json.loads(ac.ledger_path().read_text())
    assert raw["free_quota"]["realtyapi"]["2026-12"] == 1


# -- e-mail verification -----------------------------------------------------------------------------------------------------------------
def test_zerobounce_is_first_and_its_statuses_map_to_verdicts():
    from engine import email_verifier as ev
    assert ev.PROVIDERS[0][0] == "zerobounce"
    assert ev.classify_zerobounce({"status": "valid"}) == ev.SAFE
    assert ev.classify_zerobounce({"status": "invalid"}) == ev.INVALID
    assert ev.classify_zerobounce({"status": "do_not_mail"}) == ev.INVALID
    assert ev.classify_zerobounce({"status": "catch-all"}) == ev.CATCH_ALL
    with pytest.raises(ev.OutOfCredits):
        ev.classify_zerobounce({"error": "Invalid API key or your account ran out of credits"})


def test_the_verifier_cache_is_permanent_by_default(monkeypatch):
    from engine import email_verifier as ev
    assert ev._ttl() == float("inf")
    monkeypatch.setenv("EMAIL_VERIFY_TTL_DAYS", "30")
    assert ev._ttl() == 30 * 86400


def test_a_free_plan_verifier_is_skipped_once_its_quota_is_spent(monkeypatch):
    from engine import email_verifier as ev
    monkeypatch.setenv("API_QUOTA_ZEROBOUNCE", "1")
    allow = ev.ALLOWANCE["zerobounce"]
    assert allow() is True and allow() is False


# -- Hunter scope ------------------------------------------------------------------------------------------------------------------------
def test_hunter_is_kept_for_columbus_and_detroit_buyer_companies(monkeypatch):
    from engine import contact_enrichment as ce
    from engine import free_lead_sourcing as fls
    assert ce.hunter_market("Columbus, OH") and ce.hunter_market("detroit") and not ce.hunter_market("Akron")
    calls = []
    monkeypatch.setattr(fls, "_http", lambda *a, **k: calls.append(a) or SimpleNamespace(status_code=500, json=lambda: {}))
    run = ce._Run(NOW, False, ce.provider_caps())
    run.hunter_ok = False
    assert ce._hunter(run, "domain-search", {"domain": "example-buyers.test"}) is None
    assert not calls and "hunter_scoped" in str(run.__dict__)
    assert fls._hunter_get("email-finder", {"domain": "example-agent.test"}, NOW) is None     # agent path: never Hunter now


# -- listing intel -----------------------------------------------------------------------------------------------------------------------
def _warm_deal(**extra):
    return {"id": "MI|14 example ave", "street": "14 Example Ave", "city": "Detroit", "state": "MI", "zip": "48205", "beds": 3,
            "stage": "NEGOTIATING", "facts": {"price_floor": 45000}, **extra}


def _realty_ok(*_a, **_k):
    return 200, {"message": "200: Success", "propertyDetails": {
        "homeStatus": "FOR_SALE", "zestimate": 82000, "rentZestimate": 1250, "price": 69900,
        "photos": [{"url": "x"}] * 14,
        "collections": {"modules": [{"name": "Similar homes", "propertyDetails": [
            {"price": 75000, "bedrooms": 3, "bathrooms": 1, "livingArea": 1100, "homeStatus": "FOR_SALE", "streetAddress": "9 Sample St"}]}]}}}


def test_the_waterfall_stops_at_realtyapi_when_it_answers_everything(monkeypatch):
    from engine import listing_intel as li
    monkeypatch.setenv("REALTYAPI_KEY", "test-key")
    monkeypatch.setenv("ZILLAPI_KEY", "test-key")
    asked = []
    monkeypatch.setattr(li, "HTTP", lambda method, url, **kw: asked.append(url) or _realty_ok())
    got = li.lookup(_warm_deal(), NOW)
    assert got["status"] == "FOR_SALE" and got["active"] is True and got["photo_count"] == 14
    assert got["value"] == 82000 and got["rent"] == 1250 and got["providers"] == ["realtyapi"]
    assert len(asked) == 1 and "realtyapi" in asked[0]
    assert all("Sample" not in json.dumps(c) for c in got["comps"])         # comps carry no street
    assert li.lookup(_warm_deal(), NOW + timedelta(hours=1))["providers"] == ["realtyapi"] and len(asked) == 1   # cached


def test_a_failing_provider_falls_through_to_the_next(monkeypatch):
    from engine import listing_intel as li
    for k in ("REALTYAPI_KEY", "ZILLAPI_KEY", "RENTCAST_API_KEY", "ATTOM_API_KEY"):
        monkeypatch.setenv(k, "test-key")

    def http(method, url, **kw):
        if "realtyapi" in url:
            return 429, None
        return 200, {"data": {"homeStatus": "PENDING", "zestimate": 90000, "photoCount": 2}}

    monkeypatch.setattr(li, "HTTP", http)
    got = li.lookup(_warm_deal(street="15 Example Ave"), NOW)
    assert got["providers"] == ["zillapi"] and "realtyapi:http_429" in got["errors"]
    assert got["active"] is False and got["photo_count"] == 2


def test_a_spent_quota_is_never_asked(monkeypatch):
    from engine import listing_intel as li
    monkeypatch.setenv("REALTYAPI_KEY", "test-key")
    monkeypatch.setenv("API_QUOTA_REALTYAPI", "0")
    monkeypatch.setattr(li, "HTTP", lambda *a, **k: pytest.fail("no call past the quota"))
    got = li.lookup(_warm_deal(street="16 Example Ave"), NOW)
    assert got["providers"] == [] and "realtyapi:quota" in got["errors"]


def test_only_warm_deals_are_looked_up_and_photos_online_is_set(monkeypatch, tmp_path):
    from engine import deal_ledger, desk_state, listing_intel as li
    monkeypatch.setenv("DESK_STATE_DIR", str(tmp_path))
    monkeypatch.setenv("REALTYAPI_KEY", "test-key")
    monkeypatch.setattr(li, "HTTP", lambda *a, **k: _realty_ok())
    monkeypatch.setattr(li, "fmr_for", lambda deal: {"year": 2027, "level": "zip", "beds": 3, "rent": 1340.0})
    cold = {"id": "MI|20 example ave", "street": "20 Example Ave", "city": "Detroit", "state": "MI", "zip": "48205", "stage": "INQUIRY"}
    desk_state.atomic(deal_ledger.path(), json.dumps({"deals": {"warm": _warm_deal(street="17 Example Ave"), "cold": cold}}))
    assert li.tick(NOW) == 1
    deals = deal_ledger.doc()["deals"]
    assert deals["warm"]["listing_intel"]["photo_count"] == 14 and deals["warm"]["photos_online"] is True
    assert deals["warm"]["hud_fmr"]["rent"] == 1340.0
    assert "listing_intel" not in deals["cold"]
    assert li.tick(NOW + timedelta(hours=1)) == 0                       # rechecked only after RECHECK_HOURS


def test_hud_fmr_reads_the_user_token_name_too(monkeypatch):
    from engine import public_data_enricher as public
    monkeypatch.delenv("HUD_FMR_TOKEN", raising=False)
    monkeypatch.setenv("HUD_USER_API_TOKEN", "test-token")
    seen = {}

    def fetch(src, method, url, headers=None, **kw):
        seen["auth"] = (headers or {}).get("Authorization")
        raise public.SourceError(src, "stop_here")

    monkeypatch.setattr(public, "_fetch", fetch)
    monkeypatch.setattr(public, "cache_get", lambda *a, **k: None)
    public.hud_fmr("26163", "48205")
    assert seen["auth"] == "Bearer test-token"


def test_the_teaser_names_the_fair_market_rent_and_buy_box_states_get_none(monkeypatch):
    from engine import anthropic_dispo_brain as brain
    deal = {"state": "OH", "city": "Columbus", "beds": 3, "hud_fmr": {"rent": 1340, "beds": 3}}
    assert brain.fmr_line(deal) == "HUD Fair Market Rent there is about $1,340 a month for a 3-bedroom. "
    assert brain.fmr_line({"state": "OH"}) == ""


# -- caller name -------------------------------------------------------------------------------------------------------------------------
def test_caller_name_only_for_confirmed_unnamed_buyer_phones(monkeypatch, tmp_path):
    from engine import caller_name, deal_ledger, desk_state
    monkeypatch.setenv("DESK_STATE_DIR", str(tmp_path))
    looked = []
    monkeypatch.setattr(caller_name, "FETCH", lambda number: looked.append(number) or "SAMPLE HOLDINGS LLC")
    monkeypatch.setattr(caller_name, "_stopped", lambda number, now: number.endswith("0199"))
    deal = {"id": "OH|1 example rd", "street": "1 Example Rd", "state": "OH", "stage": "NEGOTIATING", "agent_phone": "+16145550100",
            "buyers": {"+16145550111": {"anti_circumvention_confirmed": True},
                       "+16145550122": {"anti_circumvention_confirmed": True, "name": "Pat"},
                       "+16145550133": {"contact": "+16145550133"},
                       "+16145550199": {"committed_price": 50000},
                       "+16145550100": {"qualified": True}}}
    desk_state.atomic(deal_ledger.path(), json.dumps({"deals": {"d": deal}}))
    assert caller_name.tick(NOW) == 1
    assert looked == ["+16145550111"]
    row = deal_ledger.doc()["deals"]["d"]["buyers"]["+16145550111"]
    assert row["caller_name"] == "SAMPLE HOLDINGS LLC" and row["caller_name_source"] == "telnyx_cnam"
    assert caller_name.tick(NOW + timedelta(hours=1)) == 0 and len(looked) == 1     # checked once


# -- stuck scheduled replies -----------------------------------------------------------------------------------------------------------
def test_an_orphaned_scheduled_reply_is_detected_once_and_never_twice():
    from engine import unanswered
    inb = SimpleNamespace(message_id="<m1@example.test>")
    st = {"decisions": {"<m1@example.test>": {"what": "ai_scheduled", "ts": (NOW - timedelta(hours=2)).isoformat()}}}
    assert unanswered.orphan_scheduled(inb, approvals=[], an_state=st, now=NOW)
    assert not unanswered.orphan_scheduled(inb, approvals=[{"message_id": "<m1@example.test>"}], an_state=st, now=NOW)
    st["ai_pending"] = {"k": {"message_id": "<m1@example.test>"}}
    assert not unanswered.orphan_scheduled(inb, approvals=[], an_state=st, now=NOW)       # still pending: not an orphan
    fresh = {"decisions": {"<m1@example.test>": {"what": "ai_scheduled", "ts": (NOW - timedelta(minutes=5)).isoformat()}}}
    assert not unanswered.orphan_scheduled(inb, approvals=[], an_state=fresh, now=NOW)


def test_a_cancelled_draft_records_its_decision(monkeypatch):
    from engine import ai_negotiator as ai
    from engine import auto_negotiator as an
    st = {"ai_pending": {"k": {"message_id": "<m2@example.test>"}}}
    inb = SimpleNamespace(message_id="<m2@example.test>")
    monkeypatch.setattr(ai, "log_event", lambda *a, **k: None)
    monkeypatch.setattr(ai, "llm_mode", lambda: "price_free_live")
    queued = []
    monkeypatch.setattr(an, "queue_for_approval", lambda *a, **k: queued.append(1) or {"id": 1})
    monkeypatch.setattr(an, "inbound_from_approval", lambda item: inb)
    item = {"message_id": "<m2@example.test>", "mailbox": "pool3", "body": "draft", "intent": "AMBIGUOUS"}
    idx = SimpleNamespace(relate=lambda _inb: {"state": "OH"})
    ai._cancel(item, "the send-time check refused it: reask:price_floor", io=None, now=NOW, idx=idx, st=st, key="k", out={})
    assert queued and "k" not in st["ai_pending"]
    assert st.get("decisions", {}).get("<m2@example.test>", {}).get("what") in ("ai_cancelled", "ai_cancelled_queued")
    assert "ai_scheduled" not in json.dumps(st.get("decisions"))


# -- health ping -------------------------------------------------------------------------------------------------------------------------
def test_the_health_ping_prints_provider_and_ok_or_error_only(monkeypatch, capsys):
    import importlib
    health = importlib.import_module("api_health")
    monkeypatch.setattr(health, "check", lambda name: name != "hunter")
    assert health.main(["--free-only"]) == 1
    lines = capsys.readouterr().out.strip().splitlines()
    assert lines and all(len(line.split()) == 2 and line.split()[1] in ("ok", "error") for line in lines)
    assert "hunter error" in lines and "zerobounce ok" in lines

    def boom(name):
        raise RuntimeError("secret-key-value in a URL")

    monkeypatch.setattr(health, "check", boom)
    health.main(["--only", "zerobounce"])
    assert "secret" not in capsys.readouterr().out
