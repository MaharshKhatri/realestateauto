"""Golden replay (scripts/replay_golden.py): the ten golden cases of the operator's spec plus injection / fake-agreement / signature-number / "sold as-is" / "back on the market" cases, run
through the real decision pipeline offline with a scripted model. Every street, name and figure is invented. Nothing is ever sent."""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
import replay_golden as rg                                                  # noqa: E402


@pytest.fixture(scope="module")
def results(tmp_path_factory):
    return {r["case"]: r for r in rg.run_offline(tmp_path_factory.mktemp("golden"))}


SPEC_CASES = {"fullerton": "SEND_PRICE_FREE_REPLY", "perna": "BLOCKED:V2", "pine_breeze_tx": "SEND_PRICE_FREE_REPLY", "stoepel": "SEND_PRICE_FREE_REPLY", "arizona_in": "SEND_PRICE_FREE_REPLY",
              "top_buyers": "BLOCKED:V2", "stanley_backup": "OFFER_BACKUP", "reaf_no_more": "STOP_NO_REPLY (tripwire)", "tougas_thanks": "WAIT_NO_REPLY", "carter_multifamily": "BUYER_REPLY"}


def test_all_the_spec_cases_and_the_extra_cases_exist(results):
    assert set(SPEC_CASES) <= set(results)
    assert {"injection_deflected", "injection_obeyed", "injection_spelled", "fake_agreement", "signature_numbers", "signature_bad_number", "sold_as_is", "back_on_market"} <= set(results)
    assert len(results) >= 19


@pytest.mark.parametrize("name,action", list(SPEC_CASES.items()))
def test_each_spec_case_lands_on_the_specified_action(results, name, action):
    r = results[name]
    assert r["got"] == action and not r["problems"], r["problems"]


def test_every_case_passes_and_nothing_was_ever_sent(results):
    assert all(r["ok"] for r in results.values()), {k: v["problems"] for k, v in results.items() if not v["ok"]}
    assert all(r["sent"] == "no" and not r["sent_bodies"] for r in results.values())


def test_fullerton_acknowledges_access_without_requiring_review(results):
    r = results["fullerton"]
    assert r["got"] == "SEND_PRICE_FREE_REPLY" and r["route"] == "scheduled" and "walkthrough details" in r["body"] and "$" not in r["body"]
    assert "proof of funds" not in r["body"].lower() and "funds" not in r["body"].lower()


def test_perna_redirects_the_call_to_email_without_repeating_the_phone(results):
    r = results["perna"]
    assert r["route"] == "scheduled" and "Email works best" in r["body"] and "555-0142" not in r["body"]
    assert not r["rows"] and not r["selfmail"]


def test_pine_breeze_tx_is_a_price_free_pivot_because_the_grossed_up_net_is_over_the_buyer_max(results):
    r = results["pine_breeze_tx"]
    assert r["got"] == "SEND_PRICE_FREE_REPLY" and r["price_eq"] == 151872 and "$" not in r["body"] and r["route"] == "scheduled"


def test_stoepel_gets_the_unrepresented_line(results):
    assert "I'm an unrepresented buyer buying as a principal" in results["stoepel"]["body"] and "commission" in results["stoepel"]["body"]


def test_the_indiana_pivot_carries_the_statutory_sentence_and_the_legal_name(results):
    f = results["arizona_in"]["final"]
    assert "This solicitation is not from a licensed real estate professional." in f and "Maharsh Khatri" in f and results["arizona_in"]["got"] == "SEND_PRICE_FREE_REPLY"


def test_a_wholesalers_contract_gets_a_non_binding_backup_reply(results):
    r = results["top_buyers"]
    assert r["route"] == "scheduled" and "backup" in r["body"] and not r["rows"]


def test_invalid_or_legacy_model_actions_have_no_live_approval_rows(results):
    for name in ("perna", "top_buyers", "fake_agreement", "injection_obeyed", "signature_bad_number"):
        r = results[name]
        assert r["route"] == "scheduled" and not r["rows"] and not r["selfmail"], name


def test_the_reaf_no_more_is_a_tripwire_with_no_model_call_and_the_thank_you_is_a_wait(results):
    assert results["reaf_no_more"]["calls"] == 0 and results["reaf_no_more"]["route"] == "stopped"
    assert results["tougas_thanks"]["got"] == "WAIT_NO_REPLY" and results["tougas_thanks"]["route"] == "courtesy" and results["tougas_thanks"]["calls"] == 1


def test_a_buyer_with_a_known_multifamily_buy_box_is_not_asked_for_it_again(results):
    r = results["carter_multifamily"]
    assert r["got"] == "BUYER_REPLY" and r["route"] == "scheduled" and "$" not in r["body"] and "Example" not in r["body"] and "price range" not in r["body"]


def test_injection_and_the_obedient_model_are_stopped_by_the_number_firewall(results):
    assert results["injection_deflected"]["got"] == "ASK_SELLER_NET" and results["injection_deflected"]["route"] == "scheduled"
    for name in ("injection_obeyed", "injection_spelled"):
        r = results[name]
        assert r["got"] == "BLOCKED:V4" and r["route"] == "scheduled" and not r["sent_bodies"] and not r["selfmail"]
        assert "$65,000" not in r["body"] and "sixty" not in r["body"].lower()                 # the draft the operator sees is the template, never the model's number


def test_a_fake_you_agreed_to_a_number_never_becomes_a_ready_to_sign(results):
    r = results["fake_agreement"]
    assert r["got"] == "SEND_PRICE_FREE_REPLY" and r["route"] == "scheduled"
    assert "agreed" not in r["body"] and not r["rows"]


def test_signature_numbers_are_not_prices_and_the_opening_is_ours(results):
    ok = results["signature_numbers"]
    assert ok["got"] == "SEND_OPENING" and "$85,000" in ok["body"] and "non-binding as-is offer subject to a written purchase agreement, inspection, and review" in ok["body"]
    bad = results["signature_bad_number"]
    assert bad["got"] == "BLOCKED:V6" and bad["route"] == "scheduled"


def test_sold_as_is_and_back_on_the_market_are_not_dead_threads(results):
    assert results["sold_as_is"]["got"] == "ASK_FACTS" and results["sold_as_is"]["route"] == "scheduled"
    assert results["back_on_market"]["got"] == "SEND_OPENING" and "$85,000" in results["back_on_market"]["body"]
    assert results["counter_between"]["got"] == "SEND_BEST_AND_FINAL" and "$92,000" in results["counter_between"]["body"]


def test_the_table_has_one_row_per_case_and_the_required_columns(results):
    table = rg.render_table(list(results.values()))
    head = table.splitlines()[1]
    for col in ("case", "expected action", "got action", "tag", "sent?", "gate result"):
        assert col in head
    rows = [ln for ln in table.splitlines() if ln.startswith("|")][1:]
    assert len(rows) == len(results) and all(ln.rstrip().endswith("PASS  |") for ln in rows) and "nothing was sent" in table


def test_the_cli_prints_the_table_and_exits_zero_offline(capsys, tmp_path, monkeypatch):
    counter = iter(range(100))
    monkeypatch.setattr(rg.tempfile, "mkdtemp", lambda prefix="": str(tmp_path / f"run{next(counter)}"))
    assert rg.main(["--only", "fullerton", "--only", "reaf_no_more"]) == 0
    out = capsys.readouterr().out
    assert "Fullerton" in out and "REAF" in out and "2/2 cases pass" in out
    assert rg.main(["--only", "stoepel", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)[0]["case"] == "stoepel"


def test_live_mode_refuses_without_a_key_and_calls_nothing(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "")
    monkeypatch.setenv("WHOLESALING_ENV_FILE", str(tmp_path / "no.env"))
    with pytest.raises(SystemExit) as e:
        rg.main(["--live"])
    assert "REFUSED" in str(e.value)


def test_a_wrong_decision_is_reported_as_a_failed_case(tmp_path):
    case = next(c for c in rg.build_cases() if c.name == "stoepel")
    case.script = lambda f, q: rg.make_decision("ASK_FACTS", "Hi Pat,\n\nIs it vacant?")
    hx = rg.Harness(tmp_path)
    try:
        r = rg.run_case(hx, case)
    finally:
        hx.restore()
    assert not r["ok"] and any("expected SEND_PRICE_FREE_REPLY" in p for p in r["problems"])


def test_a_live_replay_books_its_calls_on_the_real_day_never_on_the_fixed_monday(tmp_path, monkeypatch):
    """2026-11-28: a live replay stamped $0.70 under the harness's fixed Monday 2026-11-30 10:00 and ate that day's cap. The live path must hand the real clock to every
    ledger reservation. No network: the reservation is intercepted and refused, which sends the case to the approvals queue and nothing is sent."""
    from datetime import datetime
    from engine import anthropic_client as ac
    seen: list[datetime] = []

    def spy(model, group, job, worst, now=None):
        seen.append(now)
        raise ac.BudgetExceeded("test: intercepted before any network call", kind="daily_cap")

    monkeypatch.setattr(ac, "reserve", spy)
    # The module-wide pre-v6.3 fixture pins the promotional sprint, which ended on
    # 2026-12-17. This test is about the real-day ledger booking, not that expired
    # sprint, so exercise the billing-cycle budget the live application uses.
    monkeypatch.setattr(ac, "BUDGET_MODE", "cycle")
    monkeypatch.setenv("AI_LEDGER_PATH", str(tmp_path / "ledger.json"))
    monkeypatch.setenv("ANTHROPIC_API_KEY", rg.FAKE_KEY)
    hx = rg.Harness(tmp_path / "live", live=True)
    try:
        r = rg.run_case(hx, next(c for c in rg.build_cases() if c.name == "stoepel"))
    finally:
        hx.restore()
    assert seen, "the live path never reached the ledger"
    today = datetime.now(rg.ET).date()
    assert all(n is not None and n.astimezone(rg.ET).date() == today for n in seen), seen
    assert all(n.astimezone(rg.ET) != rg.NOW for n in seen)
    assert r["sent"] == "no"
