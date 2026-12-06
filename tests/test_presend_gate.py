"""engine/presend_gate.py: the mandatory pre-send gate of the Mac-local national sender (ported from the premerge.py research script).
Every street, name and domain below is invented or a reserved example, except the two real failure PATTERNS that motivated it (a stale
brokerage domain on an agent who moved, and a bank-owned listing)."""
from __future__ import annotations

import importlib
import sys
import threading
import time
from pathlib import Path

import pytest

from engine import cold_guard
from engine import presend_gate as pg

ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture(autouse=True)
def no_dns(monkeypatch):
    monkeypatch.setattr(cold_guard, "dead_domain", lambda addr: None)


def item(**over):
    base = {"id": "D1", "street": "329 Earl Rd NW", "to": "agent@charles-realestate.example.com", "agent_name": "Debbie Agent", "audit": {}}
    base.update(over)
    return base


# (a) a stale brokerage domain: the 329 Earl Rd NW / 2484 Montana Ave pattern ---------------------------------------------------------------
def test_an_agent_who_moved_brokerages_keeps_a_stale_domain_that_no_longer_matches_the_listing_office():
    exp = {"name": "eXp Realty", "email": None, "href": "https://exprealty.com"}
    ok, why = pg.brokerage_email("djacobs@charles-realestate.com", exp)
    assert not ok and "doesn't match current brokerage 'eXp Realty'" in why                      # 329 Earl Rd NW
    keller = {"name": "Keller Williams Realty Partners"}
    ok, why = pg.brokerage_email("tim@plumtreerealty.com", keller)
    assert not ok and "plumtreerealty.com" in why                                                # 2484 Montana Ave
    assert pg.brokerage_email("tim@kw.com", keller) == (True, "matches brand keller williams")


def test_the_gate_refuses_a_stale_domain_from_an_office_record_and_from_the_stored_merge_verdict():
    stale_office = item(audit={"office": {"name": "eXp Realty", "href": "https://exprealty.com"}, "reo_check": "clean (structured)"})
    g = pg.deal_gate(stale_office, live=False)
    assert not g.ok and g.kind == "stale_brokerage" and not g.hold and g.text().startswith("pre-send gate [stale_brokerage]")
    stored = item(audit={"brokerage_check": "e-mail domain charles-realestate.com doesn't match current brokerage 'eXp Realty'", "reo_check": "clean (x)"})
    assert pg.deal_gate(stored, live=False).kind == "stale_brokerage"


# (c) a valid team domain when the current brokerage is confirmed -------------------------------------------------------------------------
def test_a_team_domain_passes_when_its_own_site_names_the_current_brokerage_and_fails_when_it_does_not():
    office = {"name": "Realistar Realty"}
    page = "<html><body>" + "Elevate Ohio Group is a team of Realistar agents serving Columbus. " * 6 + "</body></html>"
    ok, why = pg.verify_site("elevateohiogroup.example.com", office, fetch=lambda d: page)
    assert ok and "realistar" in why
    other = "<html><body>" + "Welcome to our family brokerage serving central Ohio with honesty and care. " * 6 + "</body></html>"
    assert pg.verify_site("elevateohiogroup.example.com", office, fetch=lambda d: other) == (False, "site doesn't name the current brokerage")
    assert pg.verify_site("x.example.com", office, fetch=lambda d: "tiny")[0] is False
    assert pg.verify_site("x.example.com", office, fetch=lambda d: (_ for _ in ()).throw(OSError("refused")))[1].startswith("site unreadable")
    team = item(to="agent@elevateohiogroup.example.com", audit={"office": office, "reo_check": "clean (x)"})
    assert pg.deal_gate(team, live=True, fetch=lambda d: page).ok                                   # live: the site confirms the brokerage
    assert pg.deal_gate(team, live=True, fetch=lambda d: other).kind == "stale_brokerage"
    confirmed = item(to="agent@elevateohiogroup.example.com",
                     audit={"brokerage_check": "e-mail domain elevateohiogroup.com doesn't match current brokerage 'Realistar' -> site names 'realistar'",
                            "reo_check": "clean (x)"})
    assert pg.deal_gate(confirmed, live=False).ok                                                   # the merge-time live check already confirmed it
    brand = item(to="agent@howardhanna.example.com", audit={"brokerage_check": "matches the office's own domain", "reo_check": "clean (x)"})
    assert pg.deal_gate(brand, live=False).ok


def test_free_webmail_cannot_be_checked_and_passes_the_brokerage_gate():
    assert pg.stored_brokerage(item(to="someone@gmail.com")) == ("ok", "free webmail (not checkable)")
    assert pg.brokerage_email("someone@yahoo.com", {"name": "Anything"})[0] is True


# (b) structured REO, not false-flagging "Short Sale - No" ----------------------------------------------------------------------------------
def test_structured_reo_is_flagged_but_short_sale_no_and_private_sales_are_not():
    reo = {"details": [{"text": ["Special Listing Conditions: Real Estate Owned", "Cooling: Central"]}]}
    assert pg.reo_reasons(reo) == ["Special Listing Conditions: Real Estate Owned"]
    assert pg.reo_reasons({"details": [{"text": ["Special Listing Conditions: RealEstateOwned"]}]})
    for clean in (["Short Sale: No"], ["Short Sale - No"], ["Special Listing Conditions: Short Sale - No"], ["Special Listing Conditions: Standard"],
                  ["Special Listing Conditions: Privately Owned"], ["Sale Type: Standard (Private)"], ["Listing Terms: Cash, Conventional"]):
        assert pg.reo_reasons({"details": [{"text": clean}]}) == [], clean
    assert pg.reo_reasons({"details": [{"text": ["Short Sale: Yes"]}]}) == ["Short Sale: Yes"]
    assert pg.reo_reasons({"tags": ["bank_owned", "garage"]}) and pg.reo_reasons({"flags": {"is_foreclosure": True}})
    assert pg.reo_reasons({"flags": {"is_short_sale": False, "is_foreclosure": False}}) == []
    assert pg.reo_reasons({"description": {"text": "Bank owned property, sold as-is"}}) == ["remarks: 'Bank owned'"] or pg.reo_reasons({"description": {"text": "Bank owned property"}})
    assert pg.reo_reasons({"description": {"text": "Not a short sale. Privately owned. Needs updates."}}) == []
    assert pg.complex_sale({"description": {"text": "Subject to court approval"}}) == ["court approval"]


def test_the_gate_blocks_a_bank_owned_item_from_its_stored_evidence_and_accepts_a_clean_one():
    reo_item = item(to="a@gmail.com", audit={"reo_check": "REO: Special Listing Conditions: Real Estate Owned"})
    assert pg.deal_gate(reo_item, live=False).kind == "reo"
    assert pg.deal_gate(item(to="a@gmail.com", audit={"remark_fact": "Bank-owned, sold as-is", "reo_check": "clean (x)"}), live=False).kind == "reo"
    assert pg.deal_gate(item(to="a@gmail.com", audit={"verify": {"listing": {"reo_auction_wholesale_firm_multiunit": True}}}), live=False).kind == "reo"
    assert pg.deal_gate(item(to="a@gmail.com", audit={"raw": {"details": [{"text": ["Special Listing Conditions: Real Estate Owned"]}]}}), live=False).kind == "reo"
    clean = item(to="a@gmail.com", audit={"reo_check": "clean (structured special conditions + tags + remarks)", "remark_fact": "Sold as-is, needs updates"})
    assert pg.deal_gate(clean, live=False).ok
    screened = item(to="a@gmail.com", audit={"verify": {"listing": {"reo_auction_wholesale_firm_multiunit": False}}, "remark_fact": "first-floor laundry"})
    assert pg.deal_gate(screened, live=False).ok


def test_an_item_with_no_evidence_is_unverified_and_refused_unless_verification_is_switched_off():
    assert pg.deal_gate(item(), live=False).kind == "unverified_brokerage"
    assert pg.deal_gate(item(to="a@gmail.com"), live=False).kind == "unverified_reo"
    assert pg.deal_gate(item(), live=False, require_verified=False).ok
    assert pg.deal_gate(item(audit={"brokerage_check": "doesn't match"}), live=False, require_verified=False).kind == "stale_brokerage"     # evidence still wins


# (d) role inboxes and dead MX -----------------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("addr", ["info@brokerage.example.com", "office@brokerage.example.com", "support@x.example.com", "noreply@x.example.com",
                                  "someone@x.leadrouter.com", "123456789012@x.example.com"])
def test_role_inboxes_and_relays_are_refused_for_deals_and_partners(addr):
    d = pg.deal_gate(item(to=addr), live=False, require_verified=False)
    p = pg.partner_gate({"to": addr}, live=False)
    assert not d.ok and d.kind == "role_inbox" and not p.ok and p.kind == "role_inbox"


def test_a_dead_domain_is_refused_and_a_dns_failure_or_timeout_is_a_hold_not_a_send(monkeypatch):
    monkeypatch.setattr(cold_guard, "dead_domain", lambda addr: "the domain doesn't exist")
    g = pg.deal_gate(item(to="a@gmail.com", audit={"reo_check": "clean (x)"}), live=True)
    assert not g.ok and g.kind == "dead_mx" and g.reason == "DNS: the domain doesn't exist" and not g.hold
    assert pg.partner_gate({"to": "p@dead.example.org"}, live=True).kind == "dead_mx"
    monkeypatch.setattr(cold_guard, "dead_domain", lambda addr: (_ for _ in ()).throw(type("NoResolverConfiguration", (Exception,), {})("no nameservers")))
    g = pg.partner_gate({"to": "p@x.example.org"}, live=True)
    assert g.kind == "mx_unavailable" and g.hold and "NoResolverConfiguration" in g.reason
    assert pg.partner_gate({"to": "p@x.example.org"}, live=False).ok                              # census mode asks DNS nothing


# the 30-second time box ---------------------------------------------------------------------------------------------------------------------
def test_every_live_check_has_a_hard_time_box_so_a_hung_lookup_cannot_hang_the_daemon(monkeypatch):
    assert pg.NET_TIMEOUT == 30.0
    started = time.monotonic()
    with pytest.raises(TimeoutError):
        pg.run_timeboxed(lambda: time.sleep(5), 0.2)
    assert time.monotonic() - started < 1.5
    assert pg.run_timeboxed(lambda: 7, 1) == 7
    with pytest.raises(ValueError):
        pg.run_timeboxed(lambda: (_ for _ in ()).throw(ValueError("x")), 1)
    release = threading.Event()
    monkeypatch.setattr(cold_guard, "dead_domain", lambda addr: release.wait(10))                  # a resolver that never answers
    started = time.monotonic()
    g = pg.partner_gate({"to": "p@x.example.org"}, live=True, timeout=0.2)
    release.set()
    assert g.kind == "mx_unavailable" and g.hold and "timed out after 0.2 s" in g.reason and time.monotonic() - started < 1.5
    slow = pg.verify_site("x.example.com", {"name": "Realistar"}, fetch=lambda d: (_ for _ in ()).throw(TimeoutError("slow")))
    assert slow[0] is False and "TimeoutError" in slow[1]


def test_the_default_site_fetch_is_one_honest_request_under_the_time_box(monkeypatch):
    seen = {}

    class Resp:
        def read(self, n):
            return b"<html>" + b"x" * 300 + b"</html>"

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    def fake_open(req, timeout=None, context=None):
        seen.update(url=req.full_url, ua=req.get_header("User-agent"), timeout=timeout)
        return Resp()
    monkeypatch.setattr(pg.urllib.request, "urlopen", fake_open)
    assert pg.fetch_page("team.example.com").startswith("<html>")
    assert seen["url"] == "https://team.example.com" and seen["timeout"] == 30.0
    assert "Mozilla" not in seen["ua"] and "njw-deal-desk" in seen["ua"]                           # never impersonates a browser


def test_the_site_fetch_verifies_certificates_with_the_certifi_bundle(monkeypatch):
    """2026-11-25: ssl.create_default_context() has no CA store on the Mac's python.org build, so EVERY site (example.com too) failed with
    CERTIFICATE_VERIFY_FAILED and the gate refused valid team-domain agents as stale. The fetch must use core.mail.ssl_context() (certifi),
    must still verify the certificate and the host name, and must never fall back to an unverified context."""
    import ssl

    seen = {}

    class Resp:
        def read(self, n):
            return b"<html>" + b"x" * 300 + b"</html>"

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    def fake_open(req, timeout=None, context=None):
        seen["ctx"] = context
        return Resp()
    monkeypatch.setattr(pg.urllib.request, "urlopen", fake_open)
    monkeypatch.setattr(ssl, "create_default_context", lambda *a, **k: (_ for _ in ()).throw(AssertionError("the system-default context has no CA store here")), raising=True)
    from core import mail
    monkeypatch.setattr(mail, "ssl_context", lambda: ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT))     # a sentinel: the gate must ask core.mail for it
    assert pg.fetch_page("team.example.com").startswith("<html>")
    assert isinstance(seen["ctx"], ssl.SSLContext)
    monkeypatch.undo()
    real = mail.ssl_context()
    assert real.verify_mode == ssl.CERT_REQUIRED and real.check_hostname is True
    assert len(real.get_ca_certs()) > 50                    # certifi's roots are really loaded (the empty-store failure had none)


def test_a_certificate_failure_is_reported_by_name_not_as_a_brokerage_mismatch():
    def boom(_dom):
        raise OSError("[SSL: CERTIFICATE_VERIFY_FAILED] unable to get local issuer certificate")
    ok, why = pg.verify_site("team.example.com", {"name": "Realistar"}, fetch=boom)
    assert ok is False and why.startswith("site unreadable (OSError)")       # an unreadable site is never a pass, and says it was unreadable


# wiring into the sender -----------------------------------------------------------------------------------------------------------------------
@pytest.fixture()
def na(tmp_path, monkeypatch):
    monkeypatch.setenv("NATIONAL_AUTOPILOT_DROPS", str(tmp_path))
    monkeypatch.setenv("SMTP_USER", "operator@example.com")
    monkeypatch.setenv("SMTP_APP_PASSWORD", "abcdabcdabcdabcd")
    sys.modules.pop("national_autopilot", None)
    sys.path.insert(0, str(ROOT / "scripts"))
    try:
        mod = importlib.reload(importlib.import_module("national_autopilot"))
    finally:
        sys.path.remove(str(ROOT / "scripts"))
    mod.SENT_CACHE_SECONDS = 0
    mod.RETRY_WAITS = ()
    monkeypatch.setattr(mod, "disk_ok", lambda path=None: True)
    return mod


BODY = ("Hi Sam,\n\nI'm an investor looking at {street}, the brick ranch that's ready for updates. Has the roof been replaced? Is it still available, "
        "or already under contract?\n\nThanks,\nMaharsh\n\nMaharsh Khatri, 25 Hillcrest Ave, Iselin, NJ 08830\nIf you'd rather not hear from me, reply \"no more\".")


def deal(na, ident, street, to, **audit):
    return na.finish_item({"id": ident, "street": street, "state": "OH", "city": "Dayton", "to": to, "subject": street,
                           "body": BODY.format(street=street), "ask": 80_000, "cash_buyer_max": 100_000, "check70": 85_000, "audit": audit})


def test_the_sender_refuses_a_stale_or_reo_deal_before_any_e_mail_and_sends_a_verified_one(na, monkeypatch):
    from datetime import datetime
    from zoneinfo import ZoneInfo
    monkeypatch.setattr(na, "send_smtp", lambda msg, account=None: na.sent_mail.append(msg) if hasattr(na, "sent_mail") else None)
    na.sent_mail = []
    monkeypatch.setattr(na, "read_sent_index", lambda days=45, now=None, account=None: na.SentIndex())
    stale = deal(na, "S", "329 Earl Rd NW", "djacobs@charles-realestate.example.com",
                 brokerage_check="e-mail domain charles-realestate.com doesn't match current brokerage 'eXp Realty'", reo_check="clean (x)")
    reo = deal(na, "R", "12 Oak St", "a@gmail.com", reo_check="REO: Special Listing Conditions: Real Estate Owned")
    blind = deal(na, "U", "900 Fir Ln", "x@unchecked.example.com")
    good = deal(na, "G", "77 Pine Rd", "pat@howardhanna.example.com", brokerage_check="matches the office's own domain",
                reo_check="clean (structured special conditions + tags + remarks)")
    good = na.finish_item({**good, "ask": 90_000})                                                  # the smallest spread: ranked LAST, so the others are tried first
    na.atomic_write_json(na.QUEUE_PATH, {"items": [stale, reo, blind, good], "skip": [], "use_alternates": []})
    (na.DROPS / "SEND_WAVE4_AUDITED.md").write_text("", encoding="utf-8")
    monkeypatch.setattr(na.cold_guard, "dead_domain", lambda addr: None)
    now = datetime(2026, 11, 24, 10, 0, tzinfo=ZoneInfo("America/New_York"))
    from engine import email_verifier, mailbox_pool
    monkeypatch.setattr(na,"VERIFY_AT_SEND",True)
    monkeypatch.setattr(email_verifier,"verify",lambda address:{"verdict":na.VERDICT_SAFE})
    monkeypatch.setattr(mailbox_pool,"_auth",lambda domain,epoch:True)
    out = na.tick_send(now)
    assert out["action"] == "sent" and out["street"] == "77 Pine Rd"                              # only the verified deal
    st = na.load_state()
    assert sorted(k for k in st["skipped"] if st["skipped"][k].startswith("pre-send gate")) == ["R", "S", "U"]
    assert "[stale_brokerage]" in st["skipped"]["S"] and "[reo]" in st["skipped"]["R"] and "[unverified_brokerage]" in st["skipped"]["U"]
    assert {m["To"] for m in na.sent_mail} == {"pat@howardhanna.example.com"}                     # nothing went to a stale / REO / unchecked address


def test_the_partner_gate_is_role_inbox_and_mx_only_and_never_asks_for_brokerage_evidence(na, monkeypatch):
    ctx = na.Context.build(na.load_state(), na.SentIndex(), check_dns=True)
    from datetime import datetime
    from zoneinfo import ZoneInfo
    now = datetime(2026, 11, 24, 14, 0, tzinfo=ZoneInfo("America/New_York"))
    body = ("Hi Pat,\n\nI'm looking for one co-buyer on a Columbus fixer. Do you buy there?\n\nThanks,\nMaharsh\n\nMaharsh Khatri, 25 Hillcrest Ave, Iselin, NJ 08830\n"
            "If you'd rather not hear from me, reply \"no more\".")
    p = {"id": "P1", "track": "partner", "to": "pat@investor.example.com", "company": "Investor LLC", "street": "Investor LLC", "street_key": "partner-p1",
         "state": "OH", "subject": "co-buy", "body": body}
    monkeypatch.setattr(na, "GATE_REQUIRE_VERIFIED", True)
    assert na.refusal(p, ctx, now) is None                                                        # no audit, no office: partners need none
    monkeypatch.setattr(na.cold_guard, "dead_domain", lambda addr: "the domain accepts no e-mail (null MX)")
    assert "[dead_mx]" in na.refusal(p, ctx, now)[1]


def test_the_audit_command_counts_sendable_and_blocked_by_gate_kind(na, monkeypatch, capsys):
    monkeypatch.setattr(na, "read_sent_index", lambda days=45, now=None, account=None: na.SentIndex())
    monkeypatch.setattr(na.cold_guard, "dead_domain", lambda addr: None)
    items = [deal(na, "S", "329 Earl Rd NW", "d@charles-realestate.example.com", brokerage_check="doesn't match", reo_check="clean (x)"),
             deal(na, "G", "77 Pine Rd", "pat@gmail.com", reo_check="clean (x)"), deal(na, "I", "5 Info St", "info@broker.example.com", reo_check="clean (x)")]
    na.atomic_write_json(na.QUEUE_PATH, {"items": items, "skip": [], "use_alternates": []})
    (na.DROPS / "SEND_WAVE4_AUDITED.md").write_text("", encoding="utf-8")
    na.atomic_write_json(na.PARTNER_QUEUE_PATH, [{"id": "P1", "to": "pat@investor.example.com", "company": "Investor LLC", "state": "OH", "subject": "co-buy",
                                                  "body": "Hi Pat,\n\nLooking for a co-buyer on a Columbus fixer. Do you buy there?\n\nThanks,\nMaharsh\n\n"
                                                          "Maharsh Khatri, 25 Hillcrest Ave, Iselin, NJ 08830\nIf you'd rather not hear from me, reply \"no more\"."},
                                                 {"id": "P2", "to": "office@investor2.example.com", "company": "Two LLC", "state": "OH", "subject": "co-buy", "body": "x"}])
    assert na.main(["--presend-audit"]) == 0
    out = capsys.readouterr().out
    assert '"SENDABLE": 1' in out and '"stale_brokerage": 1' in out and '"role_inbox": 1' in out
    assert "329 Earl Rd NW" in out and "BLOCKED" in out


def test_the_standalone_sender_still_calls_the_gates_the_health_audit_requires():
    import ast
    names = {n.func.attr if isinstance(n.func, ast.Attribute) else getattr(n.func, "id", "")
             for n in ast.walk(ast.parse((ROOT / "scripts" / "national_autopilot.py").read_text())) if isinstance(n, ast.Call)}
    assert {"risky_address", "deal_gate", "partner_gate", "lint", "google_block_code"} <= names


def test_the_kicker_workflow_has_no_schedule_so_it_stops_mailing_billing_failures():
    import yaml
    wf = yaml.safe_load((ROOT / ".github" / "workflows" / "kicker.yml").read_text(encoding="utf-8"))
    triggers = wf.get("on") or wf.get(True)                                                       # YAML reads a bare `on` as True
    assert "schedule" not in triggers and "workflow_dispatch" in triggers
    for name in ("desk.yml", "night.yml"):                                                        # the others never had a cron of their own
        other = yaml.safe_load((ROOT / ".github" / "workflows" / name).read_text(encoding="utf-8"))
        assert "schedule" not in (other.get("on") or other.get(True))


def test_ci_is_manual_only_so_pushes_stop_mailing_billing_failures():
    import yaml
    wf = yaml.safe_load((ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8"))
    triggers = wf.get("on") or wf.get(True)
    assert set(triggers) == {"workflow_dispatch"}
