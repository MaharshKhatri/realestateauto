"""The supported evidence path: the gates' fields are written only by validated, attributable records."""
import json
from datetime import datetime, timedelta, timezone

import pytest

from engine import deal_controls, deal_ledger
from scripts import record_deal_evidence as rec

NOW = datetime(2026, 12, 21, 14, tzinfo=timezone.utc)


@pytest.fixture(autouse=True)
def state(tmp_path, monkeypatch):
    monkeypatch.setenv("DESK_STATE_DIR", str(tmp_path))
    monkeypatch.setenv("CEO_STATE_DIR", str(tmp_path))
    return tmp_path


def make_deal(**extra):
    comps = [{"address": f"{i} Comp St", "zip": "43201", "sold_price": 200_000,
              "sale_date": (NOW - timedelta(days=30)).isoformat(), "source_url": f"https://example.org/c{i}"} for i in range(1, 4)]
    return deal_ledger.upsert("5 Example St", "OH", NOW, city="Columbus", zip="43201", contract_price=80_000, buyer_price=100_000,
                              underwriting={"arv": 200_000, "rehab": 20_000, "comps": comps}, **extra)


def marketing_evidence(**over):
    data = {k: True for k in deal_controls.MARKETING_FLAGS}
    data.update({k: f"https://example.org/{k}" for k in deal_controls.MARKETING_URLS})
    data.update(reviewer="Reviewer", cancel_before=(NOW + timedelta(days=14)).isoformat(),
                buyer_costs_including_resale=25_000, assignment_costs=1_000)
    data.update(over)
    return data


def offer_evidence(**over):
    data = {"assignment_allowed": True, "assignment_authority_url": "https://example.org/assignment",
            "assignment_costs": 1_000, "unrestricted_cash": 5_000, "cash_source_url": "https://example.org/cash",
            "emd_required": 0,
            "buyers": [{"email": "b@example.com", "committed_price": 101_000, "pof_verified": True,
                        "pof_evidence_url": "https://example.org/pof", "commitment_message_id": "<m1>",
                        "anti_circumvention_confirmed": True}]}
    data.update(over)
    return data


def test_marketing_record_enables_the_gate_and_is_attributable():
    key = make_deal(contract_executed=True)
    assert deal_controls.marketing_hold(deal_ledger.doc()["deals"][key], now=NOW) == "missing_deal_review"
    out = rec.record(deal_id=key, kind="marketing", evidence=marketing_evidence(), reviewer="A. Reviewer", now=NOW)
    assert out["ok"] and not out["dry_run"]
    deal = deal_ledger.doc()["deals"][key]
    assert deal["marketing_evidence_reviewer"] == "A. Reviewer"
    assert deal["marketing_review"]["deal_id"] == key
    assert deal_controls.marketing_hold(deal, now=NOW) == ""


def test_marketing_record_supplies_the_contract_the_gate_reads():
    key = make_deal()
    assert deal_controls.marketing_hold(deal_ledger.doc()["deals"][key], now=NOW) == "no_active_contract"
    rec.record(deal_id=key, kind="marketing", evidence=marketing_evidence(), reviewer="R", now=NOW)
    deal = deal_ledger.doc()["deals"][key]
    assert deal["contract_executed"] is True
    assert deal_controls.marketing_hold(deal, now=NOW) == ""


def test_marketing_record_refuses_missing_source_or_flag_and_writes_nothing():
    key = make_deal(contract_executed=True)
    with pytest.raises(ValueError):
        rec.record(deal_id=key, kind="marketing", evidence=marketing_evidence(executed_contract=False), reviewer="R", now=NOW)
    evidence = marketing_evidence()
    evidence.pop("title_evidence_url")
    with pytest.raises(ValueError):
        rec.record(deal_id=key, kind="marketing", evidence=evidence, reviewer="R", now=NOW)
    assert deal_ledger.doc()["deals"][key].get("marketing_review") is None


def test_dry_run_validates_but_does_not_write():
    key = make_deal(contract_executed=True)
    out = rec.record(deal_id=key, kind="marketing", evidence=marketing_evidence(), reviewer="R", dry_run=True, now=NOW)
    assert out["dry_run"]
    assert deal_ledger.doc()["deals"][key].get("marketing_review") is None


def test_offer_record_stamps_expiry_and_enables_a_funded_number():
    key = make_deal()
    rec.record(deal_id=key, kind="offer", evidence=offer_evidence(), reviewer="R", now=NOW)
    deal = deal_ledger.doc()["deals"][key]
    assert deal["offer_evidence_reviewer"] == "R"
    assert deal_controls.offer_hold(deal, 95_000, now=NOW) == ""
    assert deal_controls.offer_hold(deal, 95_000, now=NOW + timedelta(days=8)) == "cash_evidence_expired"


def test_offer_record_refuses_an_unfunded_buyer():
    key = make_deal()
    with pytest.raises(ValueError):
        rec.record(deal_id=key, kind="offer", evidence=offer_evidence(buyers=[]), reviewer="R", now=NOW)


def test_unknown_deal_and_missing_reviewer_are_refused():
    with pytest.raises(LookupError):
        rec.record(deal_id="nope", kind="marketing", evidence=marketing_evidence(), reviewer="R", now=NOW)
    key = make_deal(contract_executed=True)
    with pytest.raises(ValueError):
        rec.record(deal_id=key, kind="marketing", evidence=marketing_evidence(), reviewer="  ", now=NOW)


def test_cli_exit_codes_and_json_output(tmp_path, capsys):
    key = make_deal(contract_executed=True)
    path = tmp_path / "review.json"
    path.write_text(json.dumps(marketing_evidence()))
    assert rec.main(["--id", key, "--kind", "marketing", "--evidence", str(path), "--reviewer", "R"]) == 0
    assert json.loads(capsys.readouterr().out)["ok"] is True
    assert rec.main(["--id", "missing", "--evidence", str(path), "--reviewer", "R"]) == 3
    bad = tmp_path / "bad.json"
    bad.write_text(json.dumps({"assignment_allowed": False}))
    assert rec.main(["--id", key, "--kind", "offer", "--evidence", str(bad), "--reviewer", "R"]) == 2
