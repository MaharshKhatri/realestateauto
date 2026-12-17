"""v8.2.3 (operator 2026-12-17): a per-deal operator flag (`reveal_address_pre_confirm`) lets buyer e-mails on that ONE deal name its street
in the first touch. It never applies in a buy-box-only state (MI, AL, no_property_marketing), an inquiry-only or blocked state, a deal with no
state, or when the flag is anything but the boolean True. The listing agent's contacts stay protected whatever the flag says."""
from __future__ import annotations

import json

import pytest

from engine import outreach_policy

BODY = "Hi Pat,\n\nI have 14 Example Ave in Columbus under contract, a 3 bed rental. Want the numbers?\n\nThanks,\nMaharsh"


def _deal(state="OH", **kw):
    d = {"id": "d_reveal", "street": "14 Example Ave", "city": "Columbus", "state": state, "zip": "43211", "stage": "UNDER_CONTRACT",
         "agent_email": "listing.agent@example.com", "agent_phone": "6145550100", "agent_name": "Lee Listing"}
    d.update(kw)
    return d


def test_without_the_flag_the_street_is_protected_until_confirmed():
    with pytest.raises(ValueError, match="property identity"):
        outreach_policy.anti_circumvention_guard(BODY, _deal())


def test_the_operator_flag_lets_the_first_touch_name_the_street_in_a_cleared_state():
    # fails on v8.2.2: the guard had no per-deal flag, so this raised "property identity is protected"
    assert outreach_policy.anti_circumvention_guard(BODY, _deal(reveal_address_pre_confirm=True))


@pytest.mark.parametrize("state", ["MI", "AL"])
def test_the_flag_never_applies_in_buy_box_only_states(state):
    deal = _deal(state=state, reveal_address_pre_confirm=True)
    assert outreach_policy.reveal_address_ok(deal) is False
    with pytest.raises(ValueError, match="property identity"):
        outreach_policy.anti_circumvention_guard(BODY.replace("Columbus", "Detroit"), deal)


def test_the_flag_never_applies_in_any_state_whose_gate_forbids_property_marketing():
    from engine import send_state_gate as ssg
    rules = ssg.load_rules()
    gated = sorted({s for s, e in rules.entries.items() if e.no_property_marketing or e.status != "allowed"}
                   | set(rules.not_cleared) | set(rules.blocked) | set(outreach_policy.HARD_BLOCK))
    assert {"MI"} <= set(gated)
    for st in gated:
        deal = _deal(state=st, reveal_address_pre_confirm=True)
        assert outreach_policy.reveal_address_ok(deal) is False, st
        with pytest.raises(ValueError):
            outreach_policy.anti_circumvention_guard(BODY, deal)


@pytest.mark.parametrize("value", ["true", 1, "yes", "on", {"x": 1}])
def test_only_the_boolean_true_counts(value):
    deal = _deal(reveal_address_pre_confirm=value)
    assert outreach_policy.reveal_address_ok(deal) is False
    with pytest.raises(ValueError):
        outreach_policy.anti_circumvention_guard(BODY, deal)


@pytest.mark.parametrize("state", ["", "US", None])
def test_no_real_state_never_reveals(state):
    assert outreach_policy.reveal_address_ok(_deal(state=state, reveal_address_pre_confirm=True)) is False


def test_an_unreadable_state_rule_file_never_reveals(monkeypatch):
    from engine import send_state_gate as ssg
    monkeypatch.setattr(ssg, "load_rules", lambda *a, **k: ssg.Rules())          # readable=False: fail closed
    assert outreach_policy.reveal_address_ok(_deal(reveal_address_pre_confirm=True)) is False


def test_the_switch_off_restores_the_old_rule(monkeypatch):
    monkeypatch.setattr(outreach_policy, "REVEAL_ADDRESS_FLAG", False)
    with pytest.raises(ValueError):
        outreach_policy.anti_circumvention_guard(BODY, _deal(reveal_address_pre_confirm=True))


@pytest.mark.parametrize("leak", ["listing.agent@example.com", "614-555-0100", "Lee Listing"])
def test_listing_agent_contacts_stay_protected_with_the_flag(leak):
    with pytest.raises(ValueError, match="listing contact"):
        outreach_policy.anti_circumvention_guard(BODY + "\nCall the agent: " + leak, _deal(reveal_address_pre_confirm=True))


def test_another_deal_without_the_flag_stays_gated():
    flagged, other = _deal(reveal_address_pre_confirm=True), _deal(id="d_other", street="22 Sample Rd")
    assert outreach_policy.anti_circumvention_guard(BODY, flagged)
    with pytest.raises(ValueError):
        outreach_policy.anti_circumvention_guard("Hi Pat, 22 Sample Rd is a 3 bed rental. Want the numbers?", other)


# --- the operator's setter -----------------------------------------------------------------------------------------------------------

@pytest.fixture
def ledger(tmp_path, monkeypatch):
    from engine import deal_ledger
    path = tmp_path / "deal_ledger.json"
    deals = {"d_oh": _deal(), "d_mi": _deal(state="MI", id="d_mi", street="9 Sample St", city="Detroit", zip="48205")}
    path.write_text(json.dumps({"deals": deals}))
    monkeypatch.setattr(deal_ledger, "path", lambda: path)
    monkeypatch.setattr(deal_ledger, "doc", lambda: json.loads(path.read_text()))
    return path


def test_setter_turns_the_flag_on_and_off_for_one_deal(ledger):
    from scripts import pin_buyer_price
    assert pin_buyer_price.main(["--street", "14 Example Ave", "--state", "OH", "--reveal-address", "on"]) == 0
    row = json.loads(ledger.read_text())["deals"]["d_oh"]
    assert row["reveal_address_pre_confirm"] is True and row["reveal_address_set_by"] == "operator"
    assert "reveal_address_pre_confirm" not in json.loads(ledger.read_text())["deals"]["d_mi"]
    assert pin_buyer_price.main(["--street", "14 Example Ave", "--state", "OH", "--reveal-address", "off"]) == 0
    assert "reveal_address_pre_confirm" not in json.loads(ledger.read_text())["deals"]["d_oh"]


def test_setter_refuses_a_buy_box_only_state(ledger):
    from scripts import pin_buyer_price
    assert pin_buyer_price.main(["--street", "9 Sample St", "--state", "MI", "--reveal-address", "on"]) == 4
    assert "reveal_address_pre_confirm" not in json.loads(ledger.read_text())["deals"]["d_mi"]


def test_nothing_but_the_setter_writes_the_flag():
    import pathlib
    root = pathlib.Path(__file__).resolve().parents[1]
    writers = [p for p in [*root.glob("engine/*.py"), *root.glob("scripts/*.py")]
               if "reveal_address_pre_confirm\"] =" in p.read_text(errors="ignore") or "reveal_address_pre_confirm=" in p.read_text(errors="ignore")]
    assert [p.name for p in writers] == ["pin_buyer_price.py"]
