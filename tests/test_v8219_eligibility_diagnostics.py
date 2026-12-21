"""v8.2.19: the read-only eligibility diagnostic groups the sender's own refusals and never guesses at a lead's state."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from scripts import explain_eligibility as ee


def test_a_passing_item_is_eligible_and_a_time_of_day_hold_still_counts_as_eligible():
    assert ee.classify(None) == "eligible"
    assert ee.classify(("hold", "FL recipients wait until 8:30 AM ET")) == "eligible_soft_hold"
    assert ee.classify(("hold", "pre-send gate [mx_unavailable]: the mail exchanger did not answer")) == "eligible_soft_hold"


def test_stale_listing_evidence_is_its_own_bucket():
    assert ee.classify(("hold", ee.FRESHNESS_REASON)) == "freshness_hold"


def test_each_known_refusal_text_maps_to_its_bucket():
    cases = {
        ("hold", "held by the operator (--release to let it go)"): "held",
        ("hold", "hand-only, the operator sends it: routine: human-only deal (human_only)"): "hand_only",
        ("permanent", "on the do-not-contact list"): "suppressed",
        ("permanent", "that address already bounced"): "suppressed",
        ("permanent", "already written to (address or street found in sent mail)"): "suppressed",
        ("permanent", "listing agent on an active deal: no partner or buyer note"): "suppressed",
        ("hold", "the address is not verified safe to e-mail (UNVERIFIED_ROUTINE)"): "unverified_address",
        ("hold", "their mailbox is full: nothing before Mon Dec 21"): "mailbox_full",
        ("hold", "an earlier send to them or about this house is unconfirmed (checking Gmail Sent)"): "unconfirmed_send",
        ("permanent", "copy: the body names a price"): "state_block",
    }
    for why, bucket in cases.items():
        assert ee.classify(why) == bucket, why


def test_an_unrecognised_refusal_is_reported_by_kind_not_forced_into_a_known_bucket():
    assert ee.classify(("permanent", "no recipient address")) == "permanent_other"
    assert ee.classify(("hold", "something new the sender learned to say")) == "hold_other"


def test_explain_counts_buckets_and_lists_only_the_non_freshness_blockers():
    items = [{"id": "A", "street": "1 First St"}, {"id": "B", "street": "2 Second St"}, {"id": "C", "street": "3 Third St"},
             {"id": "D", "street": "4 Fourth St"}]
    answers = {"A": None, "B": ("hold", ee.FRESHNESS_REASON), "C": ("permanent", "that address already bounced"),
               "D": ("hold", "FL recipients wait until 8:30 AM ET")}

    def checker(its):
        return [(i, answers[i["id"]]) for i in its]

    report = ee.explain(items, checker=checker)
    assert report["total"] == 4 and report["eligible"] == 2
    assert report["buckets"] == {"eligible": 1, "eligible_soft_hold": 1, "freshness_hold": 1, "suppressed": 1}
    assert report["reasons"] == {ee.FRESHNESS_REASON: 1, "that address already bounced": 1}
    assert [r["id"] for r in report["non_freshness_ineligible"]] == ["C"]


def test_load_items_reads_the_sender_shape_and_a_bare_list_and_refuses_anything_else(tmp_path: Path):
    shaped = tmp_path / "queue.json"
    shaped.write_text(json.dumps({"items": [{"id": "A"}, "not-an-object"], "freshness_required_on": "2026-12-19"}))
    assert ee.load_items(shaped) == [{"id": "A"}]
    bare = tmp_path / "bare.json"
    bare.write_text(json.dumps([{"id": "B"}]))
    assert ee.load_items(bare) == [{"id": "B"}]
    bad = tmp_path / "bad.json"
    bad.write_text(json.dumps({"deals": []}))
    with pytest.raises(ValueError):
        ee.load_items(bad)


def test_the_cli_reads_a_queue_and_writes_nothing(tmp_path: Path, capsys):
    path = tmp_path / "queue.json"
    path.write_text(json.dumps({"items": []}))
    before = path.read_bytes()
    assert ee.main(["--queue", str(path), "--json"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["total"] == 0 and report["eligible"] == 0
    assert path.read_bytes() == before


def test_a_missing_queue_is_a_clean_error_not_a_traceback(tmp_path: Path, capsys):
    assert ee.main(["--queue", str(tmp_path / "nope.json")]) == 2
    assert "cannot read queue" in capsys.readouterr().err
