"""scripts/mi_live_verify.py (2026-11-29): the read-only live re-check of held Michigan sniper items. Offline: the listing provider, the sender's gate and
Gmail are fakes; every street, name and address is invented."""
from __future__ import annotations

import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

import mi_live_verify as mv  # noqa: E402

NOON = datetime(2026, 11, 30, 14, 0, tzinfo=timezone.utc)


class ProviderBlocked(Exception):                     # the verifier matches the provider's refusal by class name
    pass


def item(n=1, **over):
    base = {"id": f"SN-MI-{n}", "state": "MI", "source": "listing_sniper", "status": "queued", "held": True, "street": f"{n} Test St", "street_key": f"{n} test st",
            "address": f"{n} Test St, Detroit, MI 48201", "city": "Detroit", "zip": "48201", "ask": 50_000, "to": f"agent{n}@gmail.com", "arv": 110_000,
            "buyer_max": 45_000, "lowball_guard": False, "record_state": "underwritten", "arv_verified": True, "sniper": {"verified_live": False}}
    return {**base, **over}


def row(n=1, **over):
    base = {"address": f"{n} Test St", "status": "for_sale", "mls_status": "Active", "list_price": 50_000, "days_on_market": 40, "property_type": "single_family",
            "url": "https://example.com/x", "raw": {"advertisers": [{"type": "seller", "email": f"agent{n}@gmail.com", "name": "A. Agent", "office": {"name": "Test Realty"}}]}}
    return {**base, **over}


@pytest.fixture(autouse=True)
def _gate_passes(monkeypatch):
    monkeypatch.setattr(mv.na, "refusal", lambda it, ctx, now: None)


# -- selection -------------------------------------------------------------------------------------------------------------------------
def test_select_takes_only_held_unverified_michigan_sniper_items():
    items = [item(1), item(2, sniper={"verified_live": True}), item(3, state="OH"), item(4, source="operator"), item(5, status="sent"), item(6, hand_only="reason here ok"),
             item(7, operator_state="under_contract"), item(8)]
    held = {i["id"] for i in items} - {"SN-MI-8"}
    assert [i["id"] for i in mv.select(items, held)] == ["SN-MI-1"]


def test_exclusions_come_from_a_data_file_by_street_or_agent(tmp_path):
    p = tmp_path / "ex.json"
    p.write_text(json.dumps({"streets": ["9 test st"], "agents": ["@blocked.example", "x@y.com"]}))
    ex = mv.load_exclusions(p)
    assert mv.excluded(item(9), ex) and mv.excluded(item(1, to="a@blocked.example"), ex) and mv.excluded(item(1, to="x@y.com"), ex)
    assert mv.excluded(item(1), ex) is None and mv.load_exclusions(tmp_path / "missing.json") == {"streets": [], "agents": []}


# -- the verdicts ----------------------------------------------------------------------------------------------------------------------
def test_a_plainly_for_sale_row_that_passes_the_gate_is_live_and_reports_price_and_agent_changes():
    r = mv.judge(item(1), [row(1, list_price=44_000, raw={"advertisers": [{"type": "seller", "email": "new@gmail.com", "office": {}}]})], None, NOON)
    assert r["verdict"] == "LIVE" and r["price_changed"] == "50000 -> 44000" and r["agent_changed"] and r["dom"] == 40


@pytest.mark.parametrize("over,verdict", [({"status": "pending"}, "NOT_FOR_SALE"), ({"status": "contingent"}, "NOT_FOR_SALE"), ({"status": "for_sale", "mls_status": "Coming Soon"}, "NOT_FOR_SALE"),
                                          ({"status": "sold"}, "NOT_FOR_SALE")])
def test_pending_contingent_coming_soon_and_sold_are_never_live(over, verdict):
    assert mv.judge(item(1), [row(1, **over)], None, NOON)["verdict"] == verdict


def test_the_raw_pending_flag_counts_even_when_the_status_text_says_for_sale():
    r = row(1, raw={"flags": {"is_pending": True}, "advertisers": []})
    assert mv.judge(item(1), [r], None, NOON)["verdict"] == "NOT_FOR_SALE"


def test_bank_owned_evidence_is_reo_not_live():
    r = row(1, raw={"tags": ["bank_owned"], "advertisers": []})
    assert mv.judge(item(1), [r], None, NOON)["verdict"] == "REO"


def test_no_row_or_a_different_house_is_not_found_never_live():
    assert mv.judge(item(1), [], None, NOON)["verdict"] == "NOT_FOUND"
    assert mv.judge(item(1), [row(2)], None, NOON)["verdict"] == "NOT_FOUND"


def test_the_sender_gate_still_decides_a_live_row(monkeypatch):
    monkeypatch.setattr(mv.na, "refusal", lambda it, ctx, now: ("permanent", "pre-send gate [dns]: no MX"))
    r = mv.judge(item(1), [row(1)], None, NOON)
    assert r["verdict"] == "GATE_REFUSED" and "no MX" in r["why"]


def test_a_row_with_no_usable_status_is_unclear():
    assert mv.judge(item(1), [row(1, status=None, mls_status=None)], None, NOON)["verdict"] == "UNCLEAR"


# -- the run: pacing, refusal, time limit ---------------------------------------------------------------------------------------------
def test_the_first_refusal_stops_the_run_and_nothing_after_it_is_asked():
    calls = []

    def fetch(loc):
        calls.append(loc)
        if len(calls) == 2:
            raise ProviderBlocked("403")
        return [row(1)]

    out = mv.run([item(1), item(2), item(3), item(4)], fetch, None, NOON, deadline=datetime.now(timezone.utc) + timedelta(minutes=5), sleep=lambda s: None, say=lambda s: None)
    assert [r["verdict"] for r in out] == ["LIVE", "ERROR", "NOT_CHECKED", "NOT_CHECKED"] and len(calls) == 2 and "403" in out[2]["why"]


def test_an_ordinary_error_is_recorded_and_the_run_goes_on_but_is_never_live():
    def fetch(loc):
        if loc.startswith("1 "):
            raise TimeoutError()
        return [row(2)]

    out = mv.run([item(1), item(2)], fetch, None, NOON, deadline=datetime.now(timezone.utc) + timedelta(minutes=5), sleep=lambda s: None, say=lambda s: None)
    assert [r["verdict"] for r in out] == ["ERROR", "LIVE"] and out[0]["why"] == "TimeoutError"


def test_the_time_limit_stops_asking():
    out = mv.run([item(1), item(2)], lambda loc: [row(1)], None, NOON, deadline=datetime.now(timezone.utc) - timedelta(seconds=1), sleep=lambda s: None, say=lambda s: None)
    assert [r["verdict"] for r in out] == ["NOT_CHECKED", "NOT_CHECKED"]


def test_every_request_is_followed_by_jitter_inside_the_polite_range():
    waits = []
    mv.run([item(1), item(2)], lambda loc: [row(1)], None, NOON, deadline=datetime.now(timezone.utc) + timedelta(minutes=5), sleep=waits.append, say=lambda s: None)
    assert len(waits) == 2 and all(mv.JITTER[0] <= w <= mv.JITTER[1] for w in waits)


# -- it changes nothing ---------------------------------------------------------------------------------------------------------------
def test_main_refuses_to_ask_when_robots_cannot_be_read_and_never_calls_the_provider(monkeypatch, capsys):
    monkeypatch.setattr(mv.na, "load_queue", lambda *a, **k: [item(1)])
    monkeypatch.setattr(mv.bom, "fetch_robots", lambda *a, **k: "")
    monkeypatch.setattr(mv.bom, "live_fetch", lambda: pytest.fail("the provider must not be built when robots.txt could not be read"))
    assert mv.main(["--run"]) == 3 and "nothing was requested" in capsys.readouterr().out


def test_plan_makes_no_network_call_and_writes_nothing(monkeypatch, capsys, tmp_path):
    monkeypatch.setattr(mv.na, "load_queue", lambda *a, **k: [item(1), item(2, sniper={"verified_live": True})])
    monkeypatch.setattr(mv.bom, "fetch_robots", lambda *a, **k: pytest.fail("--plan must not touch the network"))
    monkeypatch.setattr(mv, "OUT_DIR", tmp_path)
    monkeypatch.setattr(mv, "EXCLUDE_PATH", tmp_path / "none.json")
    assert mv.main(["--plan"]) == 0
    out = capsys.readouterr().out
    assert "1 held Michigan sniper items" in out and "SN-MI-1" in out and not list(tmp_path.iterdir())


def test_the_table_ranks_only_verified_candidates_non_lowball_first_and_counts_the_rest():
    a, b = item(1, lowball_guard=True, buyer_max=49_000), item(2, lowball_guard=False, buyer_max=30_000)
    unverified, killed, unpriced = item(3, arv_verified=False), item(4, record_state="dead_retail"), item(5, arv=0, arv_verified=False, record_state=None)
    by = {i["id"]: i for i in (a, b, unverified, killed, unpriced)}
    res = [mv.judge(i, [row(int(i["id"][-1]))], None, NOON) for i in by.values()]
    lines = mv.table(res, by, 15).splitlines()
    assert "SN-MI-2" in lines[1] and "SN-MI-1" in lines[2]                       # the opening-not-under-half-the-ask item leads
    body = "\n".join(lines[1:-1])
    assert not any(k in body for k in ("SN-MI-3", "SN-MI-4", "SN-MI-5"))          # an unverified ARV, a killed record and an unpriced one are never ranked
    assert "2 live candidates" in lines[-1] and "3 more are live" in lines[-1]


@pytest.mark.parametrize("ms", ["Active Under Contract", "Contingent", "Active Contingent", "Pending", "Kick Out", "Temp Off Market", "Hold", "Coming Soon", "Sold"])
def test_an_mls_status_that_is_not_plainly_active_is_never_live(ms):
    r = mv.judge(item(1), [row(1, mls_status=ms)], None, NOON)
    assert r["verdict"] == "NOT_FOR_SALE"
    if ms in ("Active Under Contract", "Active Contingent", "Kick Out", "Temp Off Market", "Hold"):          # only the MLS wording says so (the plain status column reads for_sale)
        assert ms in r["why"]


@pytest.mark.parametrize("ms", ["Active", "Price Change", "Back On Market", None, ""])
def test_a_plain_active_mls_status_is_fine_and_is_recorded(ms):
    r = mv.judge(item(1), [row(1, mls_status=ms)], None, NOON)
    assert r["verdict"] == "LIVE" and r["mls_status"] == ms


def test_explicit_ids_pick_exactly_those_items_even_when_live_checked_before_but_keep_the_safety_rules():
    items = [item(1, sniper={"verified_live": True}), item(2), item(3, hand_only="reason here ok"), item(4, operator_state="under_contract"), item(5, status="sent"), item(6)]
    picked = mv.select(items, set(), {"SN-MI-1", "SN-MI-3", "SN-MI-4", "SN-MI-5"})
    assert [i["id"] for i in picked] == ["SN-MI-1"]                               # hand-only, operator-marked and already-sent stay out; hold state does not matter here


def test_write_sidecar_is_chmod_600(tmp_path):
    p = mv.write_sidecar([{"id": "x", "verdict": "LIVE"}], "20261129", tmp_path)
    assert oct(p.stat().st_mode & 0o777) == "0o600" and json.loads(p.read_text())["results"][0]["id"] == "x"


def test_the_gate_is_asked_about_a_copy_without_the_hold_flag_and_the_item_itself_is_untouched(monkeypatch):
    seen = []

    def refusal(it, ctx, now):
        seen.append(it.get("held"))
        return ("hold", "held by the operator (--release to let it go)") if it.get("held") else None

    monkeypatch.setattr(mv.na, "refusal", refusal)
    it = item(1, held=True)
    r = mv.judge(it, [row(1)], None, NOON)
    assert seen == [False] and r["verdict"] == "LIVE"                            # a held-on-purpose item is judged on the gate's other rules
    assert it["held"] is True                                                    # the caller's item (and so the queue) is never edited


def test_a_second_run_the_same_day_never_overwrites_the_first(tmp_path):
    a = mv.write_sidecar([{"id": "a", "verdict": "LIVE"}], "20261129", tmp_path, stamp="101010")
    b = mv.write_sidecar([{"id": "b", "verdict": "LIVE"}], "20261129", tmp_path, stamp="101011")
    assert a != b and json.loads(a.read_text())["results"][0]["id"] == "a" and json.loads(b.read_text())["results"][0]["id"] == "b"
