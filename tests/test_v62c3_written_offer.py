"""v6.2c-3 (b): a written-offer request with no ceiling starts comps-only underwriting at once (no model) and the agent gets a price-free
"photos / video first, the written offer follows" answer. The priced offer stays with the operator. Invented streets and names only."""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest

from engine import desk_alerts, human_copy as hc, offer_ladder, offer_letter, walkthrough_policy as wp, written_offer as wo

from test_ai_negotiator import ai  # noqa: E402,F401  (fixture)
from test_auto_negotiator import hub  # noqa: E402,F401

NOW = datetime(2026, 12, 10, 15, 0, tzinfo=timezone.utc)
DEAL = {"id": "d-w1", "street": "14 Example Ave", "city": "Dayton", "state": "OH", "zip": "45405", "ask": 89_000, "sqft": 1_200,
        "lat": 39.78, "lon": -84.2, "stage": "NEGOTIATING"}


@pytest.fixture()
def desk(tmp_path, monkeypatch, _no_written_offer_process):
    monkeypatch.setenv("DESK_STATE_DIR", str(tmp_path))
    monkeypatch.delenv("NATIONAL_AUTOPILOT_STATE_DIR", raising=False)
    monkeypatch.setenv("CEO_STATE_DIR", str(tmp_path))
    (tmp_path / "deals_ledger.json").write_text(json.dumps({"deals": {DEAL["id"]: dict(DEAL)}}))
    alerts: list[tuple[str, str, str]] = []
    monkeypatch.setattr(desk_alerts, "emit", lambda kind, entity, body, **kw: alerts.append((kind, entity, body)) or True)
    return type("Desk", (), {"alerts": alerts, "launched": _no_written_offer_process, "path": tmp_path})


def test_no_ceiling_starts_one_underwrite_and_answers_without_a_number(desk):
    out = offer_letter.route_written(dict(DEAL), "Please send a formal offer so I can present it.", None, NOW)
    assert out == "underwriting" and desk.launched == [DEAL["id"]]
    assert not desk.alerts                                                     # the comps result carries the one alert
    assert offer_letter.route_written(dict(DEAL), "Please send a formal offer so I can present it.", None, NOW + timedelta(hours=1)) == "underwriting"
    assert desk.launched == [DEAL["id"]]                                       # once per DEDUPE_HOURS
    offer_letter.route_written(dict(DEAL), "Please send a formal offer so I can present it.", None, NOW + timedelta(hours=wo.DEDUPE_HOURS, minutes=1))
    assert desk.launched == [DEAL["id"], DEAL["id"]]


def test_a_deal_with_a_ceiling_keeps_the_approve_contract_path(desk, monkeypatch):
    monkeypatch.delenv("AUTO_LOI_ENABLED", raising=False)
    priced = {**DEAL, "underwriting": {"flip_max": 70_000}}
    assert offer_ladder.compute(priced).ok
    out = offer_letter.route_written(priced, "Please send a formal offer so I can present it.", None, NOW)
    assert out != "underwriting" and not desk.launched
    assert desk.alerts and desk.alerts[0][0] == "APPROVE-CONTRACT"


@pytest.mark.parametrize("media", [False, True])
def test_the_answers_are_price_free_and_never_in_person(media):
    body = wo.reply_body("Pat", has_media=media)
    for text in (body, wo.sms_body()):
        assert "$" not in text and not any(ch.isdigit() for ch in text)
        assert "written offer will follow" in text
        assert not wp.problems(text)
    assert body.startswith("Hi Pat,") and not hc.lint(body)
    assert wo.reply_body("").startswith("Hi there,")


def _uw(verdict, **over):
    uw = {"arv": 150_000, "rehab": 30_000, "flip_buyer_max": 72_000, "rental_buyer_max": 61_000, "buyer_max": 72_000,
          "arv_source": "renovated_comps", "arv_comps_count": 5,
          "arv_nearest_comps": [{"street": "16 Example Ave", "price": 152_000, "sqft": 1_150, "sold_date": "2026-10-01", "distance_mi": 0.2}]}
    return verdict, {**uw, **over}


def test_the_underwrite_writes_the_ceiling_and_alerts_once(desk, monkeypatch):
    from engine import deal_ledger, free_lead_sourcing as fls
    seen = {}
    monkeypatch.setattr(fls, "_underwrite", lambda c, pdata, sold=None, today=None: seen.update(c=c, sold=sold) or _uw("ok"))
    out = wo.underwrite(DEAL["id"], NOW, sold=object(), enrich=lambda rec, secs: {"geo": None})
    under = deal_ledger.doc()["deals"][DEAL["id"]]["underwriting"]
    assert under["flip_max"] == 72_000 and under["rental_max"] == 61_000 and under["comps_only"]["source"] == "comps_only"
    assert seen["c"]["sqft"] == 1_200 and seen["c"]["state"] == "OH"
    lad = offer_ladder.compute(deal_ledger.doc()["deals"][DEAL["id"]])
    assert lad.ok and out["ceiling"] == lad.ceiling
    assert len(desk.alerts) == 1 and desk.alerts[0][0] == "APPROVE-CONTRACT" and f"ceiling ${lad.ceiling:,}" in desk.alerts[0][2]
    assert "no AI" in desk.alerts[0][2]
    assert json.loads((desk.path / "written_offer_jobs.json").read_text())[DEAL["id"]]["status"] == "ok"


def test_an_existing_underwriting_is_never_overwritten(desk, monkeypatch):
    from engine import deal_ledger, desk_state, free_lead_sourcing as fls
    with desk_state.edit(deal_ledger.path(), {"deals": {}}) as doc:
        doc["deals"][DEAL["id"]]["underwriting"] = {"flip_max": 55_000}
    monkeypatch.setattr(fls, "_underwrite", lambda c, pdata, sold=None, today=None: _uw("ok"))
    wo.underwrite(DEAL["id"], NOW, sold=object(), enrich=lambda rec, secs: None)
    assert deal_ledger.doc()["deals"][DEAL["id"]]["underwriting"]["flip_max"] == 55_000


def test_a_house_the_comps_cannot_value_tells_the_operator_and_writes_no_number(desk, monkeypatch):
    from engine import deal_ledger, free_lead_sourcing as fls
    monkeypatch.setattr(fls, "_underwrite", lambda c, pdata, sold=None, today=None: ("needs_comps", None))
    out = wo.underwrite(DEAL["id"], NOW, sold=object(), enrich=lambda rec, secs: None)
    assert out["status"] == "needs_comps"
    assert not (deal_ledger.doc()["deals"][DEAL["id"]].get("underwriting") or {}).get("flip_max")
    assert len(desk.alerts) == 1 and "Price it by hand" in desk.alerts[0][2]


def test_an_email_asking_for_a_written_offer_gets_the_note_by_itself(ai, monkeypatch):  # noqa: F811
    from test_ai_negotiator import pending, run, setup
    from engine import deal_ledger
    launched: list[str] = []
    monkeypatch.setattr(wo, "LAUNCH", launched.append)
    monkeypatch.setattr(deal_ledger, "doc", lambda: {"deals": {}})        # the thread's deal (no underwriting) is read from the ledger
    api, io = setup(ai, "Please send a formal offer so I can present it to the seller.")
    real = ai.mod._deliver

    def with_deal(c, *a, **k):
        c.deal = {**DEAL, "id": "d-e2e"}
        return real(c, *a, **k)
    monkeypatch.setattr(ai.mod, "_deliver", with_deal)
    out = run(ai, io)
    rows = list(pending(ai).values())
    assert launched == ["d-e2e"], out                                      # the reply reached the written-offer route
    assert len(rows) == 1 and rows[0]["numbers"] == [] and "written offer will follow" in rows[0]["body"], (out, rows)
    assert io.sent == [] and all("$" not in r["body"] for r in rows)
