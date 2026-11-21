"""scripts/pipeline_health_audit.py: the one-command diagnostic passes on the current repo, and every check can FAIL.

The audit builds its own throwaway world from invented data (no Gmail, no network, nothing written to the repository), so
these tests run it in-process. Each injected-failure test breaks exactly one thing (a template that prints the seller price,
an entrypoint with no gate, a cap below the plan, ...) and asserts the matching check reports it.
"""
from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
from contextlib import contextmanager

import pytest

from core.config import settings
from scripts import pipeline_health_audit as audit

PASS, WARN, FAIL = audit.PASS, audit.WARN, audit.FAIL

# Gaps the audit found on the repo as it stands (reported, not hidden). A key here may be WARN instead of PASS, never FAIL.
# `can_contact`: agent_outreach.deliver, gmail_autopilot.drip_openers and pick_cards gate with hand-rolled checks (quiet hours,
# bounces, dead domains, status flags, dead leads, human-only in the picker) but never call contact_guard.can_contact, so a
# pass / do_not_cold_email / hand-handled-thread flag on the contact is not read on the listing-agent path. When someone wires
# can_contact into them this test fails on purpose: delete the entry so the check has to PASS from then on.
KNOWN_GAPS = {"can_contact": ("no can_contact: gmail_autopilot::pick_cards",)}     # deliver (its gate) and the drip are wired


@pytest.fixture()
def world():
    with audit.open_world() as w:
        yield w


@contextmanager
def live(**sections):
    """The committed rules (whatever conftest pinned), then `settings()[key].update(value)` for each section given."""
    with audit.live_rules():
        for key, value in sections.items():
            settings()[key] = {**dict(settings().get(key) or {}), **value}
        yield


def status_of(results, key):
    return next(r for r in results if r.check == key)


# -- 1. the repo as it stands -----------------------------------------------------------------------------------------------
def test_every_check_passes_on_the_current_repo_except_the_documented_gap(world):
    results = audit.run(world=world)
    assert [r.check for r in results] == list(audit.CHECKS)
    for r in results:
        assert r.status != FAIL, f"{r.check}: {r.evidence}"
        if r.check in KNOWN_GAPS:
            assert r.status == WARN, f"{r.check} now passes: remove it from KNOWN_GAPS ({r.evidence})"
            assert all(name in r.evidence for name in KNOWN_GAPS[r.check]), r.evidence
        else:
            assert r.status == PASS, f"{r.check}: {r.evidence}"


def test_the_main_command_prints_a_table_and_exits_by_the_worst_status(capsys, monkeypatch):
    assert audit.main(["--only", "internal_mail,caps"]) == 0
    out = capsys.readouterr().out
    assert "check" in out and "status" in out and "(i) self-mails" in out and "0 FAIL" in out
    assert audit.main(["--json", "--only", "i"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["summary"] == {"PASS": 1, "WARN": 0, "FAIL": 0} and data["results"][0]["check"] == "internal_mail"
    monkeypatch.setattr(audit, "check_internal_mail", lambda: (FAIL, "broken on purpose"))
    assert audit.main(["--only", "internal_mail"]) == 1
    assert "broken on purpose" in capsys.readouterr().out
    assert audit.main(["--only", "nonsense"]) == 2
    assert audit.main(["--only", "caps", "--db", "/no/such/file.db"]) == 2


def test_a_crashed_check_is_a_failed_check_and_does_not_stop_the_others(monkeypatch):
    def boom():
        raise RuntimeError("boom")

    monkeypatch.setattr(audit, "check_internal_mail", boom)
    results = audit.run(["internal_mail", "caps"])
    assert status_of(results, "internal_mail").status == FAIL and "boom" in status_of(results, "internal_mail").evidence
    assert status_of(results, "caps").status == PASS


def test_the_audit_touches_no_network_and_leaves_nothing_behind(monkeypatch):
    import db.database as database
    from engine import contracts
    attempts: list[str] = []

    def refuse(name):
        def fn(*a, **k):
            attempts.append(name)
            raise OSError("the audit must not use the network")
        return fn

    for name in ("connect", "connect_ex", "sendto"):
        monkeypatch.setattr(socket.socket, name, refuse(name))
    monkeypatch.setattr(socket, "getaddrinfo", refuse("getaddrinfo"))
    monkeypatch.setattr(socket, "create_connection", refuse("create_connection"))
    env_before, engine_before, deals_before = dict(os.environ), database._engine, contracts.DEALS_DIR
    settings_before = {k: id(v) for k, v in settings().items()}
    with audit.open_world() as w:
        tmp = w.tmp
        results = audit.run(world=w)
    assert not attempts, attempts
    assert not any(r.status == FAIL for r in results)
    assert not tmp.exists()                                           # the temp world is deleted
    assert dict(os.environ) == env_before and database._engine is engine_before and contracts.DEALS_DIR == deals_before
    assert {k: id(v) for k, v in settings().items()} == settings_before        # the pins are put back exactly


def test_the_checks_name_and_the_letters_resolve():
    assert audit.resolve_only(None) == list(audit.CHECKS)
    assert audit.resolve_only(["a", "C", "states", "c"]) == ["caps", "seller_leak", "states"]
    with pytest.raises(ValueError):
        audit.resolve_only(["z"])


# -- (a) daily caps ------------------------------------------------------------------------------------------------------------
def test_caps_pass_on_the_live_config_even_when_a_test_pinned_throughput_off():
    with live():
        status, ev = audit.check_caps()
    # 2026-11-20: NJ openers are off for good (desk.yml DAILY_OPENERS "0"); the cloud desk's plan is the 30 partner / buyer notes
    assert status == PASS and "openers 0/0 (desk.yml)" in ev and "partners 30/30" in ev, ev


OLD_PLAN = {"openers": 80, "partners": 30, "total": 110}      # the 2026-11-14 scale-up the checks below were written against


def test_the_plan_is_the_partner_notes_only_now_that_nj_openers_are_off():
    assert audit.PLAN == {"openers": 0, "partners": 30, "total": 30}


def test_caps_fail_when_the_openers_are_set_below_the_plan(monkeypatch):
    monkeypatch.setattr(audit, "PLAN", OLD_PLAN)
    monkeypatch.setenv("DAILY_OPENERS", "30")
    with live():
        status, ev = audit.check_caps()
    assert status == FAIL and "openers cap 30 < plan 80" in ev and "(env)" in ev


def test_caps_fail_when_the_partner_ramp_is_below_the_plan():
    with live(research_firm={"ramp": [10]}):
        status, ev = audit.check_caps()
    assert status == FAIL and "partner notes cap 10 < plan 30" in ev


def test_caps_fail_when_the_cold_clock_cannot_reach_110_in_the_window(monkeypatch):
    monkeypatch.setattr(audit, "PLAN", OLD_PLAN)
    monkeypatch.setenv("DAILY_OPENERS", "80")
    # the pre-2026-11-19 state: no gap scaling, a 5.5-minute mean gap over a 10-hour window sends at most 109
    with live(throughput={"enabled": False}):
        status, ev = audit.check_caps()
    assert status == FAIL and "cold clock capacity 109 < plan 110" in ev
    with live(contact_guard={"quiet_window": ["10:00", "12:00"]}):
        status, ev = audit.check_caps()
    assert status == FAIL and "cold clock capacity" in ev


def test_caps_warn_within_ten_percent_of_the_plan(monkeypatch):
    monkeypatch.setattr(audit, "PLAN", OLD_PLAN)
    monkeypatch.setenv("DAILY_OPENERS", "80")
    with live(throughput={"gmail_ceiling_max": 115}):
        status, ev = audit.check_caps()
    assert status == WARN and "Gmail ceiling 115 is within 10% of plan 110" in ev
    with live(throughput={"gmail_ceiling_max": 105}):
        assert audit.check_caps()[0] == FAIL


def test_openers_come_from_the_environment_then_desk_yml(monkeypatch):
    monkeypatch.setenv("DAILY_OPENERS", "61")
    assert audit.effective_openers() == (61, "env")
    monkeypatch.delenv("DAILY_OPENERS")
    n, src = audit.effective_openers()
    assert (n, src) == (0, "desk.yml")                                 # .github/workflows/desk.yml sets DAILY_OPENERS "0" (2026-11-20)


# -- (b) can_contact coverage --------------------------------------------------------------------------------------------------
def fake_read(**overrides):
    def read(rel):
        return overrides[rel] if rel in overrides else audit._read_source(rel)
    return read


GATED = "def send(x):\n    cg.can_contact(s, x)\n    smtp.send_message(m)\n"
QUIET_ONLY = "def send(x):\n    contact_guard.quiet(now)\n    cold_guard.risky_address(x)\n    smtp.send_message(m)\n"
NO_GATE = "def send(x):\n    smtp.send_message(m)\n"
FAKE = "engine/fake_sender.py"


@pytest.fixture()
def fake_entry(monkeypatch):
    def install(source, **kw):
        entry = audit.Entry(f"{FAKE}::send", "a fake sender", **kw)
        monkeypatch.setattr(audit, "ENTRYPOINTS", (entry,))
        monkeypatch.setattr(audit, "SELF_MAILS", ())
        monkeypatch.setattr(audit, "TRANSPORTS", {})
        return fake_read(**{FAKE: source}), [FAKE]
    return install


def test_the_real_entrypoints_are_all_mapped_and_the_gated_ones_pass():
    status, ev = audit.check_can_contact()
    assert status in (PASS, WARN), ev
    for gated in ("firm_outbox::send_due", "gv_bridge::queue_or_send_gv_reply", "sms_launchpad::build_rows",
                  "partner_blast::queue>send_due", "partner_blast::auto_run>send_due"):
        assert gated in ev, ev


def test_an_entrypoint_with_can_contact_passes(fake_entry):
    read, files = fake_entry(GATED)
    assert audit.check_can_contact(read, files)[0] == PASS


def test_an_entrypoint_with_only_inline_gates_is_a_warning_and_with_none_a_failure(fake_entry):
    read, files = fake_entry(QUIET_ONLY)
    status, ev = audit.check_can_contact(read, files)
    assert status == WARN and "fake_sender::send" in ev and "quiet" in ev and "risky_address" in ev
    read, files = fake_entry(NO_GATE)
    status, ev = audit.check_can_contact(read, files)
    assert status == FAIL and "fake_sender::send: no can_contact and no usable inline gate" in ev


def test_removing_the_gate_from_the_real_send_due_is_noticed():
    src = audit._read_source("engine/firm_outbox.py").replace("can_contact(", "may_contact(")
    status, ev = audit.check_can_contact(fake_read(**{"engine/firm_outbox.py": src}))
    assert status == FAIL and "firm_outbox::send_due" not in ev.split("|")[-1], ev     # no longer listed as gated
    assert "partner_blast::queue" in ev and "consumer has no can_contact" in ev


def test_a_queue_only_entrypoint_must_enqueue_and_not_send(fake_entry, monkeypatch):
    consumer = "engine/fake_consumer.py::drain"
    queueing = "def send(x):\n    fo.enqueue(s, x)\n"
    read = fake_read(**{FAKE: queueing, "engine/fake_consumer.py": "def drain():\n    cg.can_contact(s, t)\n"})
    monkeypatch.setattr(audit, "ENTRYPOINTS", (audit.Entry(f"{FAKE}::send", "queues", queues_to=consumer),))
    monkeypatch.setattr(audit, "SELF_MAILS", ())
    monkeypatch.setattr(audit, "TRANSPORTS", {})
    assert audit.check_can_contact(read, [FAKE])[0] == PASS
    read = fake_read(**{FAKE: "def send(x):\n    fo.enqueue(s, x)\n    smtp.send_message(m)\n",
                        "engine/fake_consumer.py": "def drain():\n    cg.can_contact(s, t)\n"})
    status, ev = audit.check_can_contact(read, [FAKE])
    assert status == FAIL and "sends directly" in ev
    read = fake_read(**{FAKE: queueing, "engine/fake_consumer.py": "def drain():\n    pass\n"})
    assert audit.check_can_contact(read, [FAKE])[0] == FAIL


def test_a_new_send_site_nobody_mapped_fails(fake_entry):
    read, files = fake_entry(GATED)
    rogue = "engine/rogue_mailer.py"
    read = fake_read(**{FAKE: GATED, rogue: "def blast():\n    with smtp() as s:\n        s.send_message(m)\n"})
    status, ev = audit.check_can_contact(read, [FAKE, rogue])
    assert status == FAIL and f"unmapped send site {rogue}::blast" in ev
    pool = fake_read(**{FAKE: GATED, "engine/rogue_pool.py": "def go():\n    sp.pick_sender(s, 'cold')\n"})
    assert audit.check_can_contact(pool, [FAKE, "engine/rogue_pool.py"])[0] == FAIL


def test_a_missing_or_renamed_entrypoint_fails_loudly():
    src = audit._read_source("engine/gv_bridge.py").replace("def queue_or_send_gv_reply", "def queue_or_send_reply")
    status, ev = audit.check_can_contact(fake_read(**{"engine/gv_bridge.py": src}))
    assert status == FAIL and "queue_or_send_gv_reply not found" in ev


# -- (c) seller price and fee never in buyer copy ------------------------------------------------------------------------------
def test_amount_forms_cover_commas_thousands_and_abbreviations():
    for text in ("price 473,900", "473900", "about $474K", "$473.9K", "473K", "474,000", "$473,000"):
        assert audit.find_amount(text, 473_900), text
    for text in ("$1,473,900", "$4739", "range $425K-$500K", "ARV ~$780,000", "(~19% net return)"):
        assert not audit.find_amount(text, 473_900), text
    assert audit.find_amount("a $20K fee", 20_000) and audit.find_amount("fee: 20,000", 20_000)
    assert not audit.find_amount("$120,000 and $520K and 4,200", 20_000)


def test_the_buyer_copy_check_passes_and_renders_every_template_family(world):
    status, ev = audit.check_seller_leak(world)
    assert status == PASS and "buyer texts across 4 fee tiers" in ev, ev
    labels = set(audit.render_buyer_copy(world, 20_000).texts) | set(audit.render_queue_paths(world).texts)
    for family in ("teaser@20000", "memo-waterfall@20000", "launchpad-buyer", "queued-memo-price", "queued-memo-corridor",
                   "jv-hold-locked"):
        assert any(family in label for label in labels), (family, sorted(labels))


def test_a_teaser_that_prints_the_seller_price_fails(world, monkeypatch):
    from engine import partner_blast as pb
    real = pb.teaser_line
    monkeypatch.setattr(pb, "teaser_line", lambda lead: real(lead) + f" Seller contract ${lead.offer_amount:,.0f}.")
    status, ev = audit.check_seller_leak(world)
    assert status == FAIL and "seller price '473,900' in teaser@" in ev


def test_a_thousands_abbreviation_of_the_price_in_a_launchpad_text_fails(world, monkeypatch):
    from scripts import sms_launchpad as sl
    real = sl.build_text
    monkeypatch.setattr(sl, "build_text", lambda *a, **k: real(*a, **k).replace("Want the address", "Seller at 474K. Want the address"))
    status, ev = audit.check_seller_leak(world)
    assert status == FAIL and "launchpad-buyer" in ev and "474K" in ev


def test_a_memo_that_prints_the_fee_fails(world, monkeypatch):
    from engine import firm_outbox as fo
    real = fo.waterfall_memo
    monkeypatch.setattr(fo, "waterfall_memo", lambda *a, **k: (real(*a, **k) or "") + "\nMy fee is $20,000.")
    status, ev = audit.check_seller_leak(world)
    assert status == FAIL and "fee '20,000' in memo-" in ev


def test_a_queued_price_memo_that_prints_the_seller_price_fails(world, monkeypatch):
    from engine import firm_outbox as fo
    real = fo.waterfall_memo
    monkeypatch.setattr(fo, "waterfall_memo", lambda *a, **k: (real(*a, **k) or "") + "\nSeller is at $473,900.")
    texts = audit.render_queue_paths(world).texts
    assert any("Seller is at $473,900" in text for label, text in texts.items() if label.startswith("queued-memo"))
    assert audit.check_seller_leak(world)[0] == FAIL


def test_the_database_scan_is_read_only_and_finds_a_leak_in_a_real_deal(world, monkeypatch):
    from sqlalchemy import text
    from sqlalchemy.exc import OperationalError
    world.session.commit()
    path = world.tmp / "audit.db"
    with audit.readonly_deals(path) as real:
        with pytest.raises(OperationalError):
            real.session.execute(text("DELETE FROM leads"))
        assert len(real.deals()) >= 1
    results = audit.run(["seller_leak", "attendance"], real_db=path, world=world)
    assert all(r.status == PASS for r in results) and all("real DB:" in r.evidence for r in results)
    from engine import partner_blast as pb
    real_line = pb.teaser_line
    monkeypatch.setattr(pb, "teaser_line", lambda lead: real_line(lead) + f" At ${lead.offer_amount:,.0f}.")
    results = audit.run(["seller_leak"], real_db=path, world=world)
    assert results[0].status == FAIL and "real deal: deal #" in results[0].evidence
    assert "473" not in results[0].evidence.split("real deal:")[1].split("|")[0]      # a real price never reaches the output


# -- (d) physical-walkthrough wording --------------------------------------------------------------------------------------------
def test_attendance_passes_and_covers_buyer_agent_call_and_contract_templates(world):
    status, ev = audit.check_attendance(world)
    assert status == PASS, ev
    labels = set()
    for r in (audit.render_buyer_copy(world, 20_000), audit.render_queue_paths(world), audit.render_agent_copy(world)):
        labels |= set(r.texts)
    for needed in ("opener", "nudge", "touch2", "showing", "walk-tenants", "walk-anytime", "call-brief0", "block-script",
                   "battle-card-agent", "loi", "jv-hold-locked", "queued-memo-price"):
        assert any(label.startswith(needed) for label in labels), (needed, sorted(labels))


def test_a_buyer_text_that_says_the_operator_walks_it_fails(world, monkeypatch):
    from engine import human_copy as hc
    monkeypatch.setattr(hc, "buyer_walk_line", lambda when: f"I'll walk it {when}.")
    status, ev = audit.check_attendance(world)
    assert status == FAIL and "launchpad-buyer" in ev and "I'll walk" in ev


def test_an_agent_opener_that_says_the_operator_meets_them_fails(world, monkeypatch):
    from engine import agent_outreach as ao
    real = ao.build_opener

    def opener(lead, *a, **k):
        p = real(lead, *a, **k)
        p.email_body += "\n\nI'll meet you there Thursday."
        return p

    monkeypatch.setattr(ao, "build_opener", opener)
    status, ev = audit.check_attendance(world)
    assert status == FAIL and "opener" in ev and "I'll meet" in ev


# -- (e) blocked and unverified states -----------------------------------------------------------------------------------------
def test_states_pass_and_refuse_il_ok_sc_in_every_entry_point(world):
    status, ev = audit.check_states(world)
    assert status == PASS and "blocked IL/OK/SC" in ev and "NJ NY PA FL TX GA OH IN" in ev, ev


def test_a_guard_that_lets_a_blocked_state_through_fails(world, monkeypatch):
    from engine import state_rules
    monkeypatch.setattr(state_rules, "check_state", lambda state: (True, ""))
    status, ev = audit.check_states(world)
    assert status == FAIL and "did not refuse" in ev


def test_a_changed_blocked_list_fails(world, monkeypatch):
    from engine import state_rules
    monkeypatch.setattr(state_rules, "blocked_states", lambda: ["IL", "OK"])
    status, ev = audit.check_states(world)
    assert status == FAIL and "blocked_states ['IL', 'OK']" in ev


def test_a_changed_supported_list_fails(world, monkeypatch):
    from engine import state_rules
    monkeypatch.setattr(state_rules, "supported_states", lambda: ["NJ", "NY", "PA", "FL", "TX", "GA", "OH", "IN", "IL"])
    assert audit.check_states(world)[0] == FAIL


def test_a_live_profile_without_sources_or_a_contract_type_fails(world, monkeypatch):
    from dataclasses import replace

    from engine import state_rules
    profiles = dict(state_rules._profiles())
    profiles["TX"] = replace(profiles["TX"], sources=[], contract_type="")
    monkeypatch.setattr(state_rules, "_profiles", lambda: profiles)
    status, ev = audit.check_states(world)
    assert status == FAIL and "live profiles without sources or a contract type: ['TX']" in ev


# -- (f) JV PDF accuracy -------------------------------------------------------------------------------------------------------
def test_the_jv_pdf_prints_the_exact_fee_contract_and_all_in_for_every_tier_and_partner(world):
    status, ev = audit.check_jv_pdf(world)
    assert status == PASS and "6 PDFs read" in ev, ev
    assert audit.jv_amounts("fee $10,000 and $473,900; all-in $483,900.") == [10_000, 473_900, 483_900]


def test_a_pdf_that_prints_the_wrong_fee_fails(world, monkeypatch):
    from engine import contracts
    real = contracts.build_partner_buyout_agreement

    def wrong(addr, county, state, name, entity, contract, fee, all_in, *a, **k):
        return real(addr, county, state, name, entity, contract, fee + 5_000, all_in + 5_000, *a, **k)

    monkeypatch.setattr(contracts, "build_partner_buyout_agreement", wrong)
    status, ev = audit.check_jv_pdf(world)
    assert status == FAIL and "not printed" in ev


def test_a_locked_partner_who_is_shown_the_default_fee_fails(world, monkeypatch):
    from engine import partner_blast as pb
    real = pb.deal_economics
    monkeypatch.setattr(pb, "deal_economics", lambda lead, partner_email=None: real(lead))      # ignores the quote
    status, ev = audit.check_jv_pdf(world)
    assert status == FAIL and "locked partner" in ev


# -- (g) public docs and private folders ---------------------------------------------------------------------------------------
def test_the_tracked_public_files_are_clean_and_the_private_folders_are_ignored():
    status, ev = audit.check_public_docs()
    assert status == PASS and "ignored and untracked" in ev, ev


def test_a_fee_ladder_or_a_maximum_offer_in_a_public_file_fails():
    status, ev = audit.check_public_docs(files={"docs/x.md": "locked $480,000, default $490,000"})
    assert status == FAIL and "docs/x.md:1 fee ladder" in ev
    status, ev = audit.check_public_docs(files={"config/y.yaml": "# Max seller offer $415,000-$425,000"})
    assert status == FAIL and "config/y.yaml:1 max-offer" in ev
    assert audit.check_public_docs(files={"docs/z.md": "the walk-away is buyer max minus $10,000"})[0] == PASS


def test_a_private_folder_that_is_not_git_ignored_fails(tmp_path):
    def git(*args):
        subprocess.run(["git", *args], cwd=tmp_path, check=True, capture_output=True)

    git("init", "-q")
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "a.md").write_text("plain text\n")
    status, ev = audit.check_public_docs(root=tmp_path)
    assert status == FAIL and "data/overnight_drops/ is not git-ignored" in ev and "output/ is not git-ignored" in ev
    (tmp_path / ".gitignore").write_text("data/overnight_drops/\noutput/\n")
    assert audit.check_public_docs(root=tmp_path)[0] == PASS
    (tmp_path / "output").mkdir()
    (tmp_path / "output" / "x.txt").write_text("phones\n")
    git("add", "-f", "output/x.txt")
    status, ev = audit.check_public_docs(root=tmp_path)
    assert status == FAIL and "output/ has tracked files" in ev


# -- (h) sender pool, (i) self-mails ----------------------------------------------------------------------------------------------
def test_the_sender_pool_is_a_no_op_with_one_mailbox(world):
    status, ev = audit.check_sender_pool(world)
    assert status == PASS and "pool inactive" in ev, ev


def test_a_pool_that_activates_with_one_mailbox_fails(world, monkeypatch):
    from engine import sender_pool as sp
    monkeypatch.setattr(sp, "pool_active", lambda accounts=None: True)
    status, ev = audit.check_sender_pool(world)
    assert status == FAIL and "pool_active is true" in ev


def test_self_mails_are_not_external_sends():
    status, ev = audit.check_internal_mail()
    assert status == PASS and "8 cases" in ev


def test_a_counter_that_counts_a_self_mail_as_external_fails(monkeypatch):
    from engine import throughput as tp
    monkeypatch.setattr(tp, "is_external_send", lambda row: True)
    status, ev = audit.check_internal_mail()
    assert status == FAIL and "[njw-brief]" in ev


def test_the_script_is_a_runnable_command():
    p = subprocess.run([sys.executable, "scripts/pipeline_health_audit.py", "--only", "internal_mail", "--json"],
                       cwd=audit.ROOT, capture_output=True, text=True, timeout=120)
    assert p.returncode == 0, p.stderr
    assert json.loads(p.stdout)["summary"]["FAIL"] == 0
