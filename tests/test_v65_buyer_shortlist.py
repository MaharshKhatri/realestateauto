"""v6.5 Part B: fast buyer matching. A scored shortlist exists before a seller accepts, the top 5 are pre-warmed once our offer is in
writing, the shortlist's top 10 go out in the same runner cycle as the acceptance, and [BUYER-SLA] fires at 24 h / 48 h. Invented buyers,
streets and numbers only."""
from __future__ import annotations

import inspect
import json
import re
import sqlite3
from datetime import datetime, timedelta, timezone

import pytest

from engine import (
    acceptance_blast, anthropic_dispo_brain as brain, buyer_shortlist as bs, deal_ledger, desk_alerts, desk_dispatch, desk_state,
    telemetry,
)

UTC = timezone.utc
NOW = datetime(2026, 12, 8, 15, tzinfo=UTC)
KEY = "deal-columbus-1"


def _deal(**over):
    deal = {"id": KEY, "street": "12 Example Ave", "city": "Columbus", "state": "OH", "zip": "43205", "market": "Columbus, OH",
            "stage": "FLOOR_CONFIRMED", "facts": {"price_floor": "120000"}, "underwriting": {"flip_max": 200000}, "beds": 3,
            "ask": 150000, "buyer_price": 135000, "property_type": "single family", "rehab": "medium rehab", "buyers": {},
            "agent_email": "agent@brokerage-example.com", "agent_name": "Pat Agent", "agent_phone": "+16145550199",
            "last_cash_offer": 120000}
    deal.update(over)
    return deal


def _buyer(n, **over):
    row = {"name": f"Buyer {n} LLC", "email": f"buyer{n}@invest-example.com", "email_verdict": "SAFE_TO_EMAIL", "market": "Columbus, OH",
           "state": "OH", "zips": ["43205"], "price_min": 100000, "max_price": 180000, "box": "single family rehab",
           "last_purchase": (NOW - timedelta(days=30)).date().isoformat()}
    row.update(over)
    return row


@pytest.fixture
def desk(tmp_path, monkeypatch):
    for name, value in {"DESK_STATE_DIR": tmp_path, "SMS_STATE_DIR": tmp_path, "METRO_BLAST_ENABLED": "on",
                        "SMS_TRANSPORT_MODE": "copy_paste_queue"}.items():
        monkeypatch.setenv(name, str(value))
    alerts: list[tuple[str, str, str]] = []
    monkeypatch.setattr(desk_alerts, "emit", lambda kind, entity, body, **k: alerts.append((kind, entity, body)) or True)
    registry = [_buyer(i) for i in range(1, 21)]
    monkeypatch.setattr(bs, "_registry", lambda: registry)
    monkeypatch.setattr(bs, "_pof_ids", lambda: set())
    monkeypatch.setattr(bs, "sms_permitted", lambda phone: False)
    stopped: set[str] = set()
    monkeypatch.setattr(bs, "_suppressed", lambda buyer, now: str(buyer.get("email") or buyer.get("phone")).lower() in stopped)
    texts: list[tuple[str, str]] = []
    monkeypatch.setattr(bs, "_send_text", lambda gw, deal, phone, body, key, now: texts.append((phone, body)) or "sent")

    class Desk:
        pass
    d = Desk()
    d.alerts, d.registry, d.stopped, d.texts = alerts, registry, stopped, texts

    def put(**over):
        deals = {KEY: _deal(**over)}
        desk_state.atomic(deal_ledger.path(), json.dumps({"deals": deals}))
        return deals[KEY]

    def get():
        return deal_ledger.doc()["deals"][KEY]
    d.put, d.get = put, get
    return d


# -- scoring -------------------------------------------------------------------------------------------------------------------------
def test_score_adds_every_component_and_every_reason_quotes_the_record():
    buyer = {**_buyer(1), "replied_before": True, "pof_on_file": True}
    points, reasons = bs.score(buyer, _deal(), NOW)
    assert points == 25 + 20 + 10 + 10 + 15 + 10 + 10 + 5 + 15 == 120      # + v6.6 verified cash buyer
    text = "; ".join(reasons)
    assert "same ZIP 43205" in text and "$135,000 inside their band $100,000-$180,000" in text
    assert "last purchase " + buyer["last_purchase"] in text and "30 days ago" in text


@pytest.mark.parametrize("over, expect", [
    ({"zips": [], "box": "single family rehab"}, 15),                                   # same city
    ({"zips": [], "market": "Columbus, OH", "box": ""}, 15),
])
def test_city_scores_15(over, expect):
    pts, reasons = bs.score(_buyer(1, **over, last_purchase=None, price_min=None, max_price=None, email=""), _deal(), NOW)
    assert any("same city Columbus (+15)" in r for r in reasons) and pts >= expect


def test_metro_partial_band_and_recency_tiers():
    deal = _deal(city="Bexley", market="Columbus, OH", zip="43209")
    buyer = _buyer(2, zips=[], market="Columbus, OH", box="", price_min=140000, max_price=180000,
                   last_purchase=(NOW - timedelta(days=150)).date().isoformat(), email="", email_verdict="")
    points, reasons = bs.score(buyer, deal, NOW)
    assert "same metro Columbus (+8)" in reasons[0]
    assert any("partial +10" in r for r in reasons) and any("(+8)" in r and "days ago" in r for r in reasons)
    assert points == 8 + 10 + 8 + 15                                     # + v6.6 verified (a recorded purchase)
    old = {**buyer, "last_purchase": (NOW - timedelta(days=300)).date().isoformat()}
    assert any("(+4)" in r for r in bs.score(old, deal, NOW)[1])
    far = {**buyer, "market": "Dayton, OH"}
    assert not any("days ago" in r for r in bs.score(far, deal, NOW)[1])     # recency counts only in this metro


@pytest.mark.parametrize("flag", ["passed", "suppressed", "do_not_contact", "do_not_cold_email", "signed"])
def test_each_exclusion_costs_100(flag):
    deal = _deal()
    buyer = _buyer(3)
    if flag == "passed":
        deal["buyers"] = {buyer["email"]: {"withdrawn": True}}
    elif flag == "signed":
        buyer["outreach_class"] = "SIGNED_DEALS_ONLY"
    else:
        buyer[flag] = True
    base = bs.score(_buyer(3), _deal(), NOW)[0]
    pts, reasons = bs.score(buyer, deal, NOW)
    assert pts == base - 100 and reasons[-1].endswith("(-100)")


def test_signed_deals_only_buyers_count_once_the_deal_is_under_contract():
    buyer = _buyer(4, outreach_class="SIGNED_DEALS_ONLY")
    assert bs.score(buyer, _deal(), NOW)[0] <= 0                         # never shortlisted (rank keeps points > 0 only)
    assert not bs.rank(_deal(), [{**buyer, "id": buyer["email"]}], NOW)
    assert bs.score(buyer, _deal(stage="UNDER_CONTRACT"), NOW)[0] > 0


# -- the warm shortlist ----------------------------------------------------------------------------------------------------------------
def test_a_warm_deal_stores_its_top_15_local_buyers_and_sends_nothing(desk):
    desk.registry.append(_buyer(99, market="Dayton, OH", zips=["45402"]))                # not local: never shortlisted
    desk.put()
    sl = bs.refresh(KEY, NOW)
    stored = desk.get()["shortlist"]
    assert len(stored["buyers"]) == 15 and stored == {**sl, **{k: v for k, v in stored.items() if k not in sl}}
    assert [b["points"] for b in stored["buyers"]] == sorted((b["points"] for b in stored["buyers"]), reverse=True)
    assert "buyer99@invest-example.com" not in {b["id"] for b in stored["buyers"]}
    assert not desk.get().get("actions") and not desk.texts and not desk.alerts


def test_a_cold_deal_gets_no_shortlist(desk):
    desk.put(stage="INQUIRY", facts={}, last_cash_offer=None, last_seller_at=NOW.isoformat())   # a plain reply is not warm
    assert bs.refresh(KEY, NOW) is None and "shortlist" not in desk.get()


def test_the_shortlist_is_rebuilt_after_12_hours_or_when_the_registry_changes(desk):
    desk.put()
    first = bs.refresh(KEY, NOW)
    assert bs.refresh(KEY, NOW + timedelta(hours=11))["built_at"] == first["built_at"]
    assert bs.refresh(KEY, NOW + timedelta(hours=12, minutes=1))["built_at"] != first["built_at"]
    later = NOW + timedelta(hours=13)
    desk.registry.append(_buyer(50, last_purchase=NOW.date().isoformat(), replied_before=True))
    assert bs.refresh(KEY, later)["built_at"] == later.isoformat()


# -- pre-warm ------------------------------------------------------------------------------------------------------------------------
def test_prewarm_asks_the_top_5_once_price_free_and_only_after_a_written_offer(desk):
    desk.put(last_cash_offer=None)
    bs.refresh(KEY, NOW)
    assert bs.prewarm(KEY, NOW) == 0                                       # no written offer: never
    desk.put()
    bs.refresh(KEY, NOW)
    assert bs.prewarm(KEY, NOW) == 5
    actions = list(desk.get()["actions"].values())
    assert len(actions) == 5 and {a["kind"] for a in actions} == {"pitch"} and {a["lane"] for a in actions} == {1}
    top5 = [b["id"] for b in desk.get()["shortlist"]["buyers"][:5]]
    assert sorted(a["to"] for a in actions) == sorted(top5)
    for a in actions:
        assert "single-family in Columbus in the $125K-$150K range" in a["body"]
        assert "Example" not in a["body"] and "43205" not in a["body"] and not re.search(r"\$\d{3},\d{3}", a["body"])
        assert "Pat" not in a["body"] and "brokerage-example" not in a["body"]
    assert bs.prewarm(KEY, NOW + timedelta(hours=1)) == 0                    # once per buyer per deal


def test_prewarm_texts_only_sms_permitted_buyers(desk, monkeypatch):
    for i, b in enumerate(desk.registry):                                   # phone-only buyers; two of them gave text consent
        b.update(email="", email_verdict="", phone=f"+161455503{i:02d}")
    monkeypatch.setattr(bs, "sms_permitted", lambda phone: phone in {"+16145550300", "+16145550301"})
    desk.put()
    bs.refresh(KEY, NOW)
    assert bs.prewarm(KEY, NOW) == 2
    assert {p for p, _ in desk.texts} == {"+16145550300", "+16145550301"}


def test_prewarm_skips_buyers_who_already_got_the_reply_teaser_for_this_deal(desk, monkeypatch):
    desk.put()
    bs.refresh(KEY, NOW)
    top = [b["id"] for b in desk.get()["shortlist"]["buyers"][:5]]
    by_id = {b["email"]: b for b in desk.registry}
    by_id[top[4]].update(email_verdict="CATCH_ALL", phone="+16145550377")    # reachable by text only, but teased by e-mail
    monkeypatch.setattr(bs, "sms_permitted", lambda phone: True)

    def teaser(to, status):
        return {"id": f"t-{to}", "kind": "metro_pitch", "to": to, "body": "teaser", "lane": 0, "thread": {}, "subject": "",
                "status": status, "trigger": "reply_teaser"}
    with desk_state.edit(deal_ledger.path(), {"deals": {}}) as doc:
        doc["deals"][KEY]["actions"] = {f"t-{to}": teaser(to, status) for to, status in
                                        ((top[0], "pending"), (top[1], "sent"), (top[2], "superseded"), (top[4], "sent"))}
        doc["deals"][KEY]["reply_teaser_at"] = NOW.isoformat()
    other = {**_deal(id="deal-other"), "actions": {"x": teaser(top[3], "sent")}}         # a teaser on ANOTHER deal does not count
    with desk_state.edit(deal_ledger.path(), {"deals": {}}) as doc:
        doc["deals"]["deal-other"] = other
    assert bs.prewarm(KEY, NOW) == 2                                          # top[2] (superseded teaser) and top[3]
    pitched = sorted(a["to"] for a in desk.get()["actions"].values() if a["trigger"] == "shortlist-prewarm")
    assert pitched == sorted([top[2], top[3]])
    assert not desk.texts                                                      # top[4] got the teaser: no text either
    assert set(desk.get()["shortlist"]["prewarmed"]) == {top[2], top[3]}


def test_michigan_and_alabama_buyers_get_buy_box_only(desk):
    for state, city in (("MI", "Detroit"), ("AL", "Birmingham")):
        for b in desk.registry:
            b.update(market=f"{city}, {state}", state=state, zips=["48205"])
        desk.put(state=state, city=city, market=f"{city}, {state}", zip="48205")
        bs.refresh(KEY, NOW, force=True)
        assert bs.prewarm(KEY, NOW) == 5
        bodies = {a["body"] for a in desk.get()["actions"].values()}
        assert all(f"still buying in {city}" in b and "$" not in b and "single-family" not in b for b in bodies)


def test_pennsylvania_and_blocked_states_are_never_marketed(desk):
    for state in ("PA", "NJ"):
        for b in desk.registry:
            b["state"] = state
        desk.put(state=state, accepted_at=NOW.isoformat())
        bs.refresh(KEY, NOW, force=True)
        assert bs.prewarm(KEY, NOW) == 0 and bs.blast(KEY, NOW) == 0
        assert not desk.get().get("actions")


def test_a_passed_buyer_never_hears_about_that_deal_again(desk):
    top = _buyer(1)["email"]
    desk.put(buyers={top: {"contact": top, "withdrawn": True}}, accepted_at=NOW.isoformat())
    bs.refresh(KEY, NOW)
    assert top not in {b["id"] for b in desk.get()["shortlist"]["buyers"]}
    bs.prewarm(KEY, NOW)
    bs.blast(KEY, NOW)
    assert all(a["to"] != top for a in desk.get()["actions"].values())


def test_signed_deals_only_buyers_hear_only_after_contract(desk):
    for b in desk.registry:
        b["outreach_class"] = "SIGNED_DEALS_ONLY"
    desk.put()
    bs.refresh(KEY, NOW)
    assert desk.get()["shortlist"]["buyers"] == [] and bs.prewarm(KEY, NOW) == 0
    desk.put(stage="UNDER_CONTRACT", signed_assignable_agreement_id="agr-1")
    assert len(bs.refresh(KEY, NOW, force=True)["buyers"]) == 15


# -- the acceptance blast -------------------------------------------------------------------------------------------------------------
def test_on_acceptance_the_shortlist_top_10_is_staged_at_once_best_first_ahead_of_everything(desk):
    desk.registry[19].update(replied_before=True, pof_on_file=True)                    # +20: first
    desk.registry[18].update(replied_before=True)                                      # +10: second
    desk.put()
    bs.refresh(KEY, NOW)
    with desk_state.edit(deal_ledger.path(), {"deals": {}}) as doc:
        deal_ledger.enqueue(doc["deals"][KEY], "pitch", "someone@invest-example.com", "an older pitch", "old", lane=0)
        doc["deals"][KEY]["accepted_at"] = (NOW + timedelta(minutes=1)).isoformat()
    out = bs.blast_due(NOW + timedelta(minutes=2))
    assert out == {"shortlist_blasts": 1, "shortlist_staged": 10}
    deal = desk.get()
    metro = [a for a in deal["actions"].values() if a["kind"] == "metro_pitch"]
    assert len(metro) == 10 and all(a["lane"] < 0 for a in metro)
    order = desk_dispatch.candidates({KEY: deal})
    first10 = [deal["actions"][aid]["to"] for *_x, aid in order[:10]]
    top10 = [b["id"] for b in deal["shortlist"]["buyers"][:10]]
    assert first10[:2] == top10[:2] == ["buyer20@invest-example.com", "buyer19@invest-example.com"]     # best points first
    assert set(first10) == set(top10) and deal["actions"][order[10][3]]["to"] == "someone@invest-example.com"   # before the old pitch
    assert all("Example" not in a["body"] and "43205" not in a["body"] for a in metro)
    assert bs.blast_due(NOW + timedelta(minutes=3)) == {"shortlist_blasts": 0, "shortlist_staged": 0}   # once per acceptance


def test_the_runner_stages_the_shortlist_before_its_metro_dispatch_in_the_same_cycle():
    from scripts import national_autopilot as na
    src = inspect.getsource(na.tick_priority_desk)
    assert src.index("buyer_shortlist.blast_due(now)") < src.index("metro_only=True")
    assert na.HOOKS["buyer_shortlist"]["regime"] == "business" and "engine/buyer_shortlist.py" in na.HOOK_MODULES


def test_acceptance_blast_skips_the_hourly_retry_when_a_shortlist_exists(desk, monkeypatch):
    monkeypatch.setattr(brain, "dispatch_metro_buyer_blast", lambda key, now, accepted=False: 0)
    desk.put(accepted_at=NOW.isoformat(), acceptance_blast_try=(NOW - timedelta(minutes=5)).isoformat())
    bs.refresh(KEY, NOW)
    out = acceptance_blast.blasts(KEY, desk.get(), NOW + timedelta(minutes=6))
    assert out["blasts"] == 1 and desk.get().get("acceptance_blast_at")
    assert sum(a["kind"] == "metro_pitch" for a in desk.get()["actions"].values()) == 10


def test_with_no_shortlist_the_hourly_retry_still_applies(desk, monkeypatch):
    calls = []
    monkeypatch.setattr(brain, "dispatch_metro_buyer_blast", lambda key, now, accepted=False: calls.append(now) or 0)
    desk.registry.clear()
    desk.put(accepted_at=NOW.isoformat(), acceptance_blast_try=(NOW - timedelta(minutes=5)).isoformat())
    assert acceptance_blast.blasts(KEY, desk.get(), NOW + timedelta(minutes=6))["blasts"] == 0 and not calls


def test_metro_blast_enabled_off_stops_the_shortlist_blast_and_the_prewarm(desk, monkeypatch):
    monkeypatch.setenv("METRO_BLAST_ENABLED", "off")
    desk.put(accepted_at=NOW.isoformat())
    bs.refresh(KEY, NOW)
    assert bs.blast(KEY, NOW) == 0 and bs.prewarm(KEY, NOW) == 0 and not desk.get().get("actions")


def test_michigan_acceptance_wave_is_buy_box_only(desk):
    for b in desk.registry:
        b.update(market="Detroit, MI", state="MI", zips=["48205"])
    desk.put(state="MI", city="Detroit", market="Detroit, MI", zip="48205", accepted_at=NOW.isoformat())
    bs.refresh(KEY, NOW)
    assert bs.blast(KEY, NOW) == 10
    acts = list(desk.get()["actions"].values())
    assert {a["kind"] for a in acts} == {"pitch"} and all("$" not in a["body"] for a in acts)


def test_no_cap_or_gap_is_raised_and_every_staged_send_is_a_cold_dispatch_kind(desk):
    assert desk_dispatch.METRO_SHARE == 3 and brain.METRO_BLAST_GAP == timedelta(hours=72)
    assert acceptance_blast.RETRY == timedelta(hours=1)
    desk.put(accepted_at=NOW.isoformat())
    bs.refresh(KEY, NOW)
    bs.prewarm(KEY, NOW)
    bs.blast(KEY, NOW)
    assert {a["kind"] for a in desk.get()["actions"].values()} <= {"pitch", "metro_pitch"}   # desk_dispatch's cold gates and caps


# -- SLA alerts ----------------------------------------------------------------------------------------------------------------------
def test_buyer_sla_at_24_hours_with_no_reply_and_48_hours_with_no_confirmed_buyer(desk, monkeypatch):
    from engine import buyer_targets
    monkeypatch.setattr(buyer_targets, "_inspection_days_left", lambda now: {KEY: 6})
    desk.put(accepted_at=NOW.isoformat())
    bs.refresh(KEY, NOW)
    assert bs.sla(NOW + timedelta(hours=23)) == {"sla_24": 0, "sla_48": 0}
    assert bs.sla(NOW + timedelta(hours=24, minutes=5)) == {"sla_24": 1, "sla_48": 0}
    assert bs.sla(NOW + timedelta(hours=30)) == {"sla_24": 0, "sla_48": 0}               # once
    kind, subject, body = desk.alerts[-1]
    assert kind == "BUYER-SLA" and "no buyer reply in 24 h" in subject and "6 inspection business day(s) left" in subject
    assert bs.sla(NOW + timedelta(hours=48, minutes=5)) == {"sla_24": 0, "sla_48": 1}
    kind, subject, body = desk.alerts[-1]
    assert "no confirmed buyer in 48 h" in subject and "6 inspection" in subject
    top3 = [b["id"] for b in desk.get()["shortlist"]["buyers"][:3]]
    assert all(t in body for t in top3) and "Call these three" in body


def test_no_sla_once_a_buyer_replied_or_confirmed(desk):
    who = _buyer(1)["email"]
    desk.put(accepted_at=NOW.isoformat(), buyers={who: {"contact": who, "interested": True, "replied_at": NOW.isoformat()}})
    assert bs.sla(NOW + timedelta(hours=25))["sla_24"] == 0
    desk.put(accepted_at=NOW.isoformat(), buyers={who: {"contact": who, "anti_circumvention_confirmed": True}})
    assert bs.sla(NOW + timedelta(hours=49)) == {"sla_24": 0, "sla_48": 0}


def test_a_buyer_reply_is_timestamped_by_the_ledger():
    deal = _deal()
    deal_ledger.apply_message(deal, who="buyer1@invest-example.com", role="buyer", text="Still buying, send it",
                              message_id="m1", now=NOW, thread={})
    assert deal["buyers"]["buyer1@invest-example.com"]["replied_at"] == NOW.isoformat()


# -- telemetry and the digest --------------------------------------------------------------------------------------------------------
def test_buyer_match_telemetry_records_minutes_without_names_or_addresses(desk):
    desk.put(accepted_at=NOW.isoformat())
    bs.refresh(KEY, NOW)
    bs.blast(KEY, NOW)
    first = desk.get()["shortlist"]["buyers"][0]["id"]
    with desk_state.edit(deal_ledger.path(), {"deals": {}}) as doc:
        deal = doc["deals"][KEY]
        for a in deal["actions"].values():
            if a["to"] == first:
                a.update(status="sent", updated=(NOW + timedelta(minutes=4)).isoformat())
        deal["buyers"][first].update(interested=True, replied_at=(NOW + timedelta(minutes=34)).isoformat())
    assert bs.track(NOW + timedelta(hours=1)) == 2
    assert bs.track(NOW + timedelta(hours=2)) == 0                                     # once each per acceptance
    con = sqlite3.connect(telemetry.db_path())
    rows = con.execute("SELECT event, deal_id, shortlist_size, minutes_to_first_contact, minutes_to_first_reply FROM buyer_match "
                       "WHERE event != 'shortlist_built' ORDER BY event").fetchall()
    assert rows == [("first_contacted", KEY, 15, 4.0, None), ("first_reply", KEY, 15, None, 34.0)]
    dump = json.dumps(con.execute("SELECT * FROM buyer_match").fetchall())
    assert "@" not in dump and "Example" not in dump and "555" not in dump


def test_the_digest_shows_each_active_deal_shortlist_progress(desk):
    from engine import digest_header
    desk.put(accepted_at=(NOW - timedelta(hours=5)).isoformat())
    bs.refresh(KEY, NOW)
    lines = bs.digest_lines(NOW)
    assert lines[0].startswith("Buyer shortlists") and "shortlist 15, contacted 0, replied 0, 5 h since acceptance" in lines[1]
    assert any("Buyer shortlists" in l for l in digest_header._buyers(NOW))


# -- CLI -----------------------------------------------------------------------------------------------------------------------------
def test_the_cli_is_dry_by_default(desk, capsys, monkeypatch):
    monkeypatch.setattr("core.config.load_dotenv", lambda *a, **k: None)
    desk.put(accepted_at=NOW.isoformat())
    assert bs.main(["--deal", "12 Example", "--json"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert len(out[KEY]["shortlist"]) == 15 and out[KEY]["shortlist"][0]["reasons"]
    assert "shortlist" not in desk.get() and not desk.get().get("actions")
    assert bs.main(["--refresh-all", "--json"]) == 0
    assert len(desk.get()["shortlist"]["buyers"]) == 15 and not desk.get().get("actions") and not desk.texts


# -- the redundant belts, tested on their own (the state gate and metro_blast_block cover them in production too) --------------------
def test_buyer_copy_never_carries_a_street_zip_agent_or_exact_price_before_confirmed():
    deal = _deal()
    assert bs.safe_for_buyer("I may have a single-family in Columbus in the $125K-$150K range soon.", deal)
    assert not bs.safe_for_buyer("A house in 43205, still buying?", deal)
    assert not bs.safe_for_buyer("Asking $135,000 cash, interested?", deal)
    assert not bs.safe_for_buyer("It's 12 Example Ave, interested?", deal)
    assert not bs.safe_for_buyer("Pat Agent has it listed.", deal)
    confirmed = {"anti_circumvention_confirmed": True, "confirmation_message_id": "m1"}
    assert bs.safe_for_buyer("It's in 43205 at $135,000.", deal, confirmed)


@pytest.mark.parametrize("state, expect", [("MI", "buy_box_only"), ("AL", "buy_box_only"), ("PA", "none"), ("OH", "allowed"), ("", "none")])
def test_marketing_forces_mi_al_buy_box_and_pa_none_whatever_the_gate_says(monkeypatch, state, expect):
    from engine import ai_negotiator
    monkeypatch.setattr(ai_negotiator, "state_info", lambda st, item=None: {"buyer_marketing": "allowed"})
    assert bs.marketing({"state": state}) == expect


def test_the_shortlist_blast_checks_the_kill_switch_itself(desk, monkeypatch):
    monkeypatch.setattr(brain, "metro_blast_block", lambda deal, now, accepted=False: "")     # even if the metro gate said yes
    monkeypatch.setenv("METRO_BLAST_ENABLED", "off")
    desk.put(accepted_at=NOW.isoformat())
    bs.refresh(KEY, NOW)
    assert bs.blast(KEY, NOW) == 0
