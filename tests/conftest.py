"""Test configuration: every test gets an isolated SQLite database."""
from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))
FIXTURES = Path(__file__).parent / "fixtures"
import net_isolation  # noqa: E402  (tests/net_isolation.py: deterministic network isolation)
# No test may reach a real Google Calendar, even on a laptop where setup-calendar has run: the OAuth files point
# at paths that never exist (tests/test_gcal.py swaps in its own token and a fake Google service).
os.environ["WHOLESALING_GCAL_TOKEN"] = str(ROOT / "tests" / ".no-calendar-token.json")
os.environ["WHOLESALING_GCAL_CREDENTIALS"] = str(ROOT / "tests" / ".no-calendar-credentials.json")
# ... and a Mac that handed the desk to the cloud (data/runtime_cloud.json) still runs the calendar tests.
os.environ["WHOLESALING_HANDOFF_FLAG"] = str(ROOT / "tests" / ".no-handoff-flag.json")
# ... and no test may open the operator's Gmail: IMAP goes to a closed local port (tests/test_gmail_autopilot.py
# serves its messages from a fake connection instead).
os.environ["WHOLESALING_IMAP_HOST"] = "127.0.0.1"
os.environ["WHOLESALING_IMAP_PORT"] = "9"
os.environ["SUPPLY_RESERVE_TARGET"] = "0"   # v8.2.17: older supply tests (parametrized at import) predate the 1,200 reserve
# ... and no test may read the laptop's own operator settings or .env: CI has neither, and a Mac that ran My Setup
# (config/settings.local.yaml, .env) used to fail six tests that the clean CI run passes. These point at paths that never
# exist, so settings are config/settings.yaml alone on every machine (tests that need operator details set them
# themselves). Must be set before core.config is imported (it reads them at import time).
os.environ["WHOLESALING_LOCAL_SETTINGS"] = str(ROOT / "tests" / ".no-local-settings.yaml")
os.environ["WHOLESALING_ENV_FILE"] = str(ROOT / "tests" / ".no-env-file")
os.environ["WHOLESALE_SERVICE_ENV_FILE"] = str(ROOT / "tests" / ".no-service-env-file")     # v7.3: never the VM's /etc file either
# ... and no test may write the real event ledger (data/telemetry.sqlite): every test session gets its own scratch file (tests/test_telemetry.py points it
# at a per-test file of its own).
import tempfile  # noqa: E402
os.environ["WHOLESALE_TELEMETRY_DB"] = str(Path(tempfile.mkdtemp(prefix="njw-telemetry-")) / "telemetry.sqlite")
os.environ["ORCHESTRATOR_STATUS_PATH"] = str(Path(tempfile.mkdtemp(prefix="njw-orch-")) / "orchestrator_status.json")   # v8.2.18: a test once wrote the VM's real status file
# ... and no test may see this laptop's ownership markers (data/CLOUD_ACTIVE), take the real writer lock, send a phone push or ping the real health check.
_SCRATCH_RUNTIME = Path(tempfile.mkdtemp(prefix="njw-runtime-"))
os.environ["DESK_STATE_DIR"] = str(_SCRATCH_RUNTIME / "state")
os.environ["NATIONAL_AUTOPILOT_OWNER_DIR"] = str(_SCRATCH_RUNTIME / "owner")
os.environ["WHOLESALE_PUSH_LEDGER"] = str(_SCRATCH_RUNTIME / "push_ledger.sqlite")
os.environ["NATIONAL_AUTOPILOT_HIGHWATER"] = "off"          # the send-history mark; its own tests point it at a scratch file
os.environ["NATIONAL_AUTOPILOT_VERIFY"] = "off"             # no live address checks; the gate has its own tests
os.environ["WHOLESALE_PUSH"] = "off"
os.environ["SMS_CARRIER_LOOKUP"] = "off"                     # no paid Telnyx lookup; tests/test_v70h_carrier_lookup.py turns it on
# ... and no test may write the real AI spend ledger (data/brain/api_ledger.json) or read the real golden replays: a test that never set
# AI_LEDGER_PATH used to book its fake calls there, and a router breaker flag written by one run skipped Claude in the next (v6.4).
os.environ["AI_LEDGER_PATH"] = str(_SCRATCH_RUNTIME / "api_ledger.json")
os.environ["LLM_GOLDEN_DIR"] = str(_SCRATCH_RUNTIME / "golden")
for _name in ("NTFY_TOPIC", "HEALTHCHECKS_PING_URL"):
    os.environ.pop(_name, None)


@pytest.fixture(autouse=True)
def _isolate_external_network(monkeypatch):
    """No test may reach a real external service.

    Production code really sends Gmail SMTP/IMAP, Telnyx and paid model API
    requests. Before this guard, a test that reached `desk_alerts.emit` opened
    a real `smtp.gmail.com:465` connection and hung for the production timeout.
    Every non-loopback socket and SMTP connection now raises
    `net_isolation.ExternalNetworkBlocked` immediately, with the host and port
    in the message. Tests that need the send path use `smtp_outbox` to record
    messages deterministically; `external_network` exposes what was blocked.
    """
    guard = net_isolation.install(monkeypatch)
    yield guard


@pytest.fixture
def external_network(_isolate_external_network):
    """The blocked-attempt recorder for this test (`.attempts`, `.targets()`)."""
    return _isolate_external_network


@pytest.fixture
def smtp_outbox(_isolate_external_network, monkeypatch):
    """Deterministic SMTP: messages are recorded, never sent.

    Returns an Outbox with `.messages` (envelope, subject, body, raw bytes),
    `.subjects()`, `.to(address)` and `.assert_sent_to(address)`.
    """
    return net_isolation.install_smtp_recorder(monkeypatch, _isolate_external_network)


@pytest.fixture(autouse=True)
def _classic_offer_gates(monkeypatch, request):
    """The shared fixtures (a $360K listing with a $285K walk-away and a $228.8K anchor) were written for the 75%
    gate and the plain 12% anchor. Production moved to 80% / a 75%-of-ask opening floor on 2026-11-03; those rules
    have their own tests (marked `production_gates`), which skip this pin."""
    if request.node.get_closest_marker("production_gates"):
        return
    from core.config import settings
    monkeypatch.setitem(settings()["deal"], "striking_distance_pct", 0.75)
    monkeypatch.setitem(settings()["outreach"], "min_list_to_mao_75", 0.75)
    monkeypatch.setitem(settings()["outreach"], "min_open_pct_of_ask", 0)
    monkeypatch.setitem(settings()["outreach"], "ask_first_min_reach", 0.75)
    monkeypatch.setitem(settings(), "firm", {**dict(settings().get("firm") or {}), "enforce": False})
    # the shared fixtures give every listing the same agent e-mail: the one-new-e-mail-per-agent rule has its own test
    monkeypatch.setitem(settings(), "gmail_autopilot", {**dict(settings().get("gmail_autopilot") or {}),
                                                         "agent_cold_gap_hours": 0, "short_deck_cards": 0})


@pytest.fixture(autouse=True)
def _pre_ceo_engine(monkeypatch):
    """The deck, outbox and stream tests were written before the 2026-11-14 CEO re-architecture (clone-only cold
    openers, frozen subscription streams, the 14-a-day partner ramp, automatic partner notes); those have their own
    tests, which set the live values themselves."""
    from core.config import settings
    monkeypatch.setitem(settings(), "clone", {**(settings().get("clone") or {}), "enabled": False})
    monkeypatch.setitem(settings(), "partner_auto", {**(settings().get("partner_auto") or {}), "enabled": False})
    monkeypatch.setitem(settings(), "research_firm", {**settings()["research_firm"], "frozen_streams": [],
                                                      "ramp": [30], "waterfall_memo": False, "dispatch_since": ""})
    # the 2026-11-14 master fixes (conversational replies, warm-thread hold, 75% floor, polite close) have their own tests
    monkeypatch.setitem(settings(), "outreach", {**settings()["outreach"], "conversational_replies": False,
                                                    "signature_brand": "",
                                                 "shared_cold_clock": False, "nudge_days": [],
                                                 "daily_email_limit": 40, "reply_daily_limit": 150,
                                                 "email_only_until": ""})
    monkeypatch.setitem(settings(), "clone", {**settings()["clone"], "enabled": False, "tiers": False})
    monkeypatch.setitem(settings(), "partner_auto", {**settings()["partner_auto"], "enabled": False,
                                                     "daily_sweep": False, "pof_priority": False,
                                                     "teaser_economics": False,
                                                     # Prompt 4 gate / dynamic fee: tests/test_partner_disposition_1118.py
                                                     "economics_gate": False, "dynamic_fee": False})
    monkeypatch.setitem(settings(), "deal_locks", {**(settings().get("deal_locks") or {}), "warm_human_only": False})
    # the 2026-11-18 quiet hours (8:30 AM - 6:30 PM) have their own tests; old fixtures send at any hour of the real clock
    monkeypatch.setitem(settings(), "contact_guard", {**(settings().get("contact_guard") or {}), "quiet_hours": False})
    monkeypatch.setitem(settings(), "firm", {**(settings().get("firm") or {}), "min_offer_to_ask": 0})
    from engine import quant_pricing as qp
    monkeypatch.setitem(qp.costs(), "negotiation", {**(qp.costs().get("negotiation") or {}), "polite_close_at_ask": False,
                                                    # the 2026-11-17 hard pass and below-floor ballpark: test_hard_pass.py
                                                    "hard_pass": False, "ballpark_math": False,
                                                    # the 2026-11-18 counter-inquiry: test_seller_copy_1118.py
                                                    "counter_inquiry": False})
    monkeypatch.setitem(settings(), "outreach", {**settings()["outreach"], "net_to_seller": False})


@pytest.fixture(autouse=True)
def _full_calendar(monkeypatch):
    """The calendar tests were written for the full event set; the 2026-11-09 clean "firm" mode has its own tests."""
    from core.config import settings
    monkeypatch.setitem(settings()["calendar"], "mode", "")


@pytest.fixture()
def db(tmp_path, monkeypatch):
    """A fresh database; yields a session."""
    monkeypatch.setenv("WHOLESALING_DATABASE_URL", f"sqlite:///{tmp_path / 'test.db'}")
    import db.database as database
    monkeypatch.setattr(database, "_engine", None)
    monkeypatch.setattr(database, "_SessionFactory", None)
    database.init_db()
    with database.session_scope() as session:
        yield session


@pytest.fixture(autouse=True)
def _no_written_offer_process(monkeypatch):
    """v6.2c-3: a test never spawns the detached comps-only underwrite (engine.written_offer.LAUNCH records instead)."""
    from engine import written_offer
    launched: list[str] = []
    monkeypatch.setattr(written_offer, "LAUNCH", launched.append)
    return launched


@pytest.fixture(autouse=True)
def _scratch_routine_coverage(monkeypatch, tmp_path):
    """v6.2c-3: each test gets its own [ROUTINE-*] coverage file, so a routine ingest in one test never blocks research in another."""
    monkeypatch.setenv("ROUTINE_COVERAGE_PATH", str(tmp_path / "routine_coverage.json"))


@pytest.fixture(autouse=True)
def _no_real_wisconsin_counter(monkeypatch, tmp_path):
    """A test never reads the operator's real Wisconsin principal-deal counter (data/overnight_drops/wi_principal_deals.json)."""
    from engine import wi_deal_counter
    monkeypatch.setattr(wi_deal_counter, "COUNTER_PATH", tmp_path / "wi_principal_deals.json")


@pytest.fixture(autouse=True)
def _not_on_github(monkeypatch):
    """CI runs on GitHub Actions, where the cloud desk's behavior switches on (GITHUB_ACTIONS: no dashboard links,
    'by the cloud desk'). Tests run the same everywhere; the cloud-desk tests set it themselves."""
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)


@pytest.fixture(autouse=True)
def _no_real_waits(monkeypatch):
    """SMTP retries and the gap between offers in one inbox run wait in real seconds on the laptop; tests don't."""
    import engine.agent_outreach as ao
    import engine.gmail_autopilot as gm
    monkeypatch.setattr(ao, "_sleep", lambda s: None)
    monkeypatch.setattr(gm, "_sleep", lambda s: None)


@pytest.fixture(autouse=True)
def _pre_throughput(monkeypatch, request):
    """The 2026-11-19 throughput rules (cold limit = openers + nudge room, a higher Gmail ceiling, a scaled cold gap, six
    follow-ups per drip run, deck-pick reuse, the in-run cold drain) are off for the older fixtures, which were written for
    the plain limits; tests/test_throughput_1119.py (marked `live_throughput`) runs them live. The skip counters, the
    external-only accounting and the backfill are always on."""
    from core.config import settings
    from engine import gmail_autopilot
    gmail_autopilot.reset_pick_cache()
    if request.node.get_closest_marker("live_throughput"):
        return
    monkeypatch.setitem(settings(), "throughput", {**(settings().get("throughput") or {}), "enabled": False})


@pytest.fixture(autouse=True, scope="module")
def _pre_v60_defaults(request):
    """v6.0: METRO_BLAST_ENABLED defaults on, AUTO_LOI_ENABLED turns on by itself after 24 clean hours, and v6.1 puts a header on every digest.
    Older fixtures were written for the v5.9 defaults (both off, no header); tests/test_v60_* and test_v61_* run the live rules."""
    if request.module.__name__.rpartition(".")[2].startswith(("test_v60_", "test_v61_")):
        yield
        return
    from engine import digest_header, kill_switches
    mp = pytest.MonkeyPatch()
    mp.setattr(kill_switches, "DEFAULT_ON", set())
    mp.setattr(kill_switches, "TRACK", False)
    mp.setattr(digest_header, "ENABLED", False)
    yield
    mp.undo()


@pytest.fixture(autouse=True, scope="module")
def _pre_v62_defaults(request):
    """v6.2 rules that change what older fixtures do on purpose (several texts to one number): tests/test_v62_* run them live."""
    if request.module.__name__.rpartition(".")[2].startswith("test_v62_"):
        yield
        return
    from engine import offer_ladder, sms_gateway
    mp = pytest.MonkeyPatch()
    mp.setattr(sms_gateway, "DUPLICATE_GUARD", False)
    mp.setattr(offer_ladder, "NEXT_RUNG_CHECK", False)
    yield
    mp.undo()


@pytest.fixture(autouse=True, scope="module")
def _pre_buyer_first(request):
    """v5.6 buyer-first pricing (no written seller number above the best confirmed buyer number less $5K) is live in production. The older SMS,
    negotiator and golden-case fixtures were written before it and test the offer mechanics; every tests/test_v56_*.py module (or a module with
    `pytestmark = pytest.mark.live_buyer_first`) runs it live. Module-scoped so module-scoped fixtures (the golden replay) see it too."""
    marks = getattr(request.module, "pytestmark", [])
    marks = marks if isinstance(marks, list) else [marks]
    if (request.module.__name__.rpartition(".")[2].startswith("test_v56_")
            or request.module.__name__.rpartition(".")[2] in {"test_acquisition_controls", "test_deal_evidence_recorder"}
            or any(m.name == "live_buyer_first" for m in marks)):
        yield
        return
    from engine import deal_ledger
    mp = pytest.MonkeyPatch()
    mp.setattr(deal_ledger, "BUYER_FIRST", False)
    yield
    mp.undo()


@pytest.fixture(autouse=True, scope="module")
def _pre_v83_marketing_evidence(request):
    """v8.3.0: marketing a deal now needs a recorded review, fresh underwriting and current price evidence. Fixtures written
    before that gate carry no review record and test dispatch mechanics, not marketing eligibility; they run with the gate
    relaxed. tests/test_acquisition_controls.py, tests/test_deal_evidence_recorder.py and tests/test_v830_stress.py (or a
    module marked `live_v83_marketing`) exercise the gate itself."""
    marks = getattr(request.module, "pytestmark", [])
    marks = marks if isinstance(marks, list) else [marks]
    name = request.module.__name__.rpartition(".")[2]
    if name in {"test_acquisition_controls", "test_deal_evidence_recorder", "test_release_health", "test_v830_stress"} or any(
            m.name == "live_v83_marketing" for m in marks):
        yield
        return
    from engine import deal_controls
    mp = pytest.MonkeyPatch()
    mp.setattr(deal_controls, "marketing_hold", lambda *a, **k: "")
    yield
    mp.undo()


@pytest.fixture(autouse=True, scope="module")
def _pre_national_dnc(request):
    """v5.6 item 24: automated texts to a listing agent's cell need fresh National DNC data (engine/national_dnc). The older SMS fixtures load
    none; they run with the scrub off. tests/test_v56_national_dnc.py (or a module marked `live_dnc_scrub`) runs it live."""
    marks = getattr(request.module, "pytestmark", [])
    marks = marks if isinstance(marks, list) else [marks]
    if request.module.__name__.rpartition(".")[2] == "test_v56_national_dnc" or any(m.name == "live_dnc_scrub" for m in marks):
        yield
        return
    from engine import national_dnc
    mp = pytest.MonkeyPatch()
    mp.setattr(national_dnc, "SCRUB", False)
    yield
    mp.undo()


@pytest.fixture(autouse=True, scope="module")
def _pre_walker_rule(request):
    """v5.7: no in-person walkthrough time is proposed without a walker (engine/walkthroughs.walk_ask). The older SMS / e-mail fixtures
    assert the "Thursday at 2 PM" wording; every tests/test_v57_*.py module runs the rule live."""
    if request.module.__name__.rpartition(".")[2].startswith("test_v57_"):
        yield
        return
    from engine import walkthroughs
    mp = pytest.MonkeyPatch()
    mp.setattr(walkthroughs, "RULE", False)
    yield
    mp.undo()


@pytest.fixture(autouse=True, scope="module")
def _pre_reply_brain(request):
    """v5.8: agent e-mail replies are drafted through Claude and pass reply_brain's hard gates (clean greeting, no re-ask, no walkthrough
    time without a walker, no walkthrough ask in answer to a number). The older negotiator fixtures assert the pre-v5.8 wording; every
    tests/test_v58_*.py module runs it live."""
    if request.module.__name__.rpartition(".")[2].startswith("test_v58_"):
        yield
        return
    from engine import reply_brain
    mp = pytest.MonkeyPatch()
    mp.setattr(reply_brain, "ENABLED", False)
    yield
    mp.undo()


@pytest.fixture(autouse=True, scope="module")
def _pre_v63_budget(request):
    """v6.3 / v6.4 (operator approved 2026-12-10): the billing-cycle budget (60 / 25 / 15 shares), the lean model policy (Haiku first) and the
    template-first replies. Every test written before them assumes the promotional-credit sprint, the per-job models and model-written replies;
    they run with those pinned. tests/test_v63_* and tests/test_v64_* run the live rules."""
    if request.module.__name__.rpartition(".")[2].startswith(("test_v63_", "test_v64_", "test_v67_", "test_v77_")):
        yield
        return
    from engine import anthropic_client, llm_router, reply_templates
    mp = pytest.MonkeyPatch()
    mp.setattr(anthropic_client, "BUDGET_MODE", "sprint")
    mp.setattr(anthropic_client, "POLICY_PIN", "normal")
    mp.setattr(reply_templates, "ENABLED", False)
    mp.setattr(llm_router, "SPEND_ALERT", False)
    yield
    mp.undo()


@pytest.fixture(autouse=True)
def _fresh_llm_breaker():
    """v6.4: the router's circuit breaker lives in the process and in the ledger; one test's deliberate failures must not skip a provider in the
    next test. Every test starts on an empty session scratch ledger (a test that wants its own sets AI_LEDGER_PATH itself)."""
    from engine import llm_router
    llm_router._BREAK.clear()
    ledger = Path(os.environ.get("AI_LEDGER_PATH") or "")
    if ledger.parent.name.startswith("njw-runtime-"):              # only a session scratch ledger (a test module may import conftest again, which
        for name in (ledger.name, ledger.with_suffix(".lock").name):  # makes a new scratch folder: clear whichever one is current)
            (ledger.parent / name).unlink(missing_ok=True)
    yield
    llm_router._BREAK.clear()


@pytest.fixture(autouse=True)
def _never_self_update_the_real_checkout(monkeypatch):
    """2026-12-09: tests/test_claude_autopilot.py ran `manage.py autopilot-daemon --once`, whose self-update stashed the developer's
    uncommitted edits and rebased this checkout onto the remote. A test may run self_update() on a scratch repository (test_mac_desk), never
    on the real one."""
    from engine import mac_desk
    real = mac_desk.self_update

    def guarded(root=mac_desk.ROOT, **kwargs):
        if Path(root).resolve() == mac_desk.ROOT.resolve():
            return {"updated": False, "commits": 0, "reason": "up to date"}
        return real(root, **kwargs)

    monkeypatch.setattr(mac_desk, "self_update", guarded)


@pytest.fixture(autouse=True)
def _scratch_conversations(tmp_path, monkeypatch):
    """v6.6: every test gets its own conversation store (state/conversations.db is never touched)."""
    monkeypatch.setenv("WHOLESALE_CONVERSATIONS_DB", str(tmp_path / "conversations.db"))


@pytest.fixture(autouse=True, scope="module")
def _pre_v66_defaults(request):
    """v6.6 conversation memory + the may_send gate + the salvage job change what older fixtures send on purpose (a second bump to an
    agent who replied elsewhere, a re-asked question, "Hi there"). tests/test_v66_* run them live."""
    if request.module.__name__.rpartition(".")[2].startswith(("test_v66_", "test_v67_")):
        yield
        return
    from engine import ai_negotiator, conversation, free_lead_sourcing, salvage, sms_safe
    mp = pytest.MonkeyPatch()
    mp.setattr(free_lead_sourcing, "TOUCH1_SHORT", False)
    mp.setattr(salvage, "ENABLED", False)
    mp.setattr(conversation, "ENABLED", False)
    mp.setattr(sms_safe, "ENABLED", False)
    mp.setattr(ai_negotiator, "NEVER_SILENT", False)
    yield
    mp.undo()


@pytest.fixture(autouse=True, scope="module")
def _pre_v68_defaults(request):
    """v6.8 (the 2026-12-10 alert audit) tightens what older fixtures produce on purpose: a walkthrough is booked only with the agent's
    own confirmation, direct questions are answered first, comps are not offers, [SMS-REPLY] is batched, the malformed-database alert
    goes once a day, any mailbox's Sent counts as an answer. tests/test_v68_* run them live."""
    if request.module.__name__.rpartition(".")[2].startswith("test_v68_"):
        yield
        return
    from engine import (ai_negotiator, buyer_first, desk_dispatch, offer_ladder, redraft, reply_sla, sms_gateway, sms_negotiator,
                        sms_reply_digest, text_rules, unanswered, walkthrough_policy, walkthroughs)
    mp = pytest.MonkeyPatch()
    mp.setattr(buyer_first, "ENABLED", False)          # v6.8: buyer-first READY trigger / follow-ups / coverage alarm
    mp.setattr(desk_dispatch, "SKIP_WRITES", False)
    mp.setattr(redraft, "ENABLED", False)              # v6.8: no AI redraft loop / 10-minute SLA watchdog for the older fixtures
    mp.setattr(sms_negotiator, "REDRAFT", False)
    mp.setattr(ai_negotiator, "REDRAFT", False)
    mp.setattr(reply_sla, "ENABLED", False)
    mp.setattr(text_rules, "STRICT_BOOKED", False)
    mp.setattr(sms_negotiator, "ANSWER_FIRST", False)
    mp.setattr(walkthroughs, "STRICT", False)
    mp.setattr(walkthrough_policy, "STRICT", False)
    mp.setattr(ai_negotiator, "ANSWER_FIRST", False)
    mp.setattr(unanswered, "ANY_MAILBOX", False)
    mp.setattr(offer_ladder, "OFFER_CONTEXT", False)
    mp.setattr(sms_gateway, "MALFORMED_ONCE_A_DAY", False)
    mp.setattr(sms_reply_digest, "ENABLED", False)
    from engine import sms_safe
    mp.setattr(sms_safe, "AUTO_PRICED", False)          # v6.8c: older fixtures keep the [APPROVE-REPLY] priced draft
    from engine import money_safety
    mp.setattr(money_safety, "QUIET_UNTIL_ACCEPTED", False)   # v6.8: the double-close mail waits for an acceptance
    mp.setattr(text_rules, "ACK_FALLBACK", False)             # v6.8: a promise gets a short ack first
    yield
    mp.undo()


@pytest.fixture(autouse=True, scope="module")
def _pre_v69_defaults(request):
    """v6.9 (2026-12-11 audit): ask-only ceilings are capped, buyer-first pricing opens on evidence (comps + 5 real metro buyers), and the
    deadline-aware dispo ladder runs. Older fixtures keep the v6.8 numbers; tests/test_v69_* run the rules live."""
    if request.module.__name__.rpartition(".")[2].startswith("test_v69_"):
        yield
        return
    from engine import deal_ledger, dispo_ladder, offer_ladder
    mp = pytest.MonkeyPatch()
    mp.setattr(offer_ladder, "EVIDENCE_CAP", False)
    mp.setattr(deal_ledger, "BUYER_FIRST_MODE", "strict")
    mp.setattr(dispo_ladder, "ENABLED", False)
    yield
    mp.undo()


@pytest.fixture(autouse=True, scope="module")
def _pre_v70b_defaults(request):
    """v7.0b: the e-mail verifier's free syntax + DNS precheck. Older fixtures use invented domains a live DNS look would call dead;
    tests/test_v70b_* run it live (with DNS stubbed); same for the free office-roster read."""
    if request.module.__name__.rpartition(".")[2].startswith(("test_v70b_", "test_v70c_")):
        yield
        return
    from engine import contact_enrichment, email_verifier, routine_ingest
    mp = pytest.MonkeyPatch()
    mp.setattr(routine_ingest, "TO_REGISTRY", False)
    mp.setattr(email_verifier, "PRECHECK", False)
    mp.setattr(contact_enrichment, "ROSTER_FREE", False)
    yield
    mp.undo()


@pytest.fixture(autouse=True, scope="module")
def _pre_v70c_defaults(request):
    """v7.0c: the spillover reserve and rotation, the free contact fallback, retired unsendable buyer pitches, the shortlist re-blast and the
    staging fit check. Older fixtures pin the v7.0b behavior; tests/test_v70c_* run the new rules."""
    if request.module.__name__.rpartition(".")[2].startswith("test_v70c_"):
        yield
        return
    from engine import anthropic_dispo_brain, buyer_shortlist, desk_dispatch, free_lead_sourcing
    mp = pytest.MonkeyPatch()
    mp.setattr(free_lead_sourcing, "SPILLOVER_RESERVE", 0.0)
    mp.setattr(free_lead_sourcing, "SPILLOVER_ROTATE", False)
    mp.setattr(free_lead_sourcing, "FREE_CONTACT_FALLBACK", False)
    mp.setattr(desk_dispatch, "RETIRE_UNSENDABLE", False)
    mp.setattr(buyer_shortlist, "REBLAST", False)
    mp.setattr(buyer_shortlist, "FIT_VERSION", 0)
    mp.setattr(anthropic_dispo_brain, "STAGE_FIT_CHECK", False)
    mp.delenv("SPILLOVER_RESERVE", raising=False)
    yield
    mp.undo()


@pytest.fixture(autouse=True, scope="module")
def _pre_v70d_defaults(request):
    """v7.0d: the spillover hold inside the rolling provider window, spillover-first on alternate runs, duplicate-heavy ZIPs skipped and the
    priority buyer round. Older fixtures pin the v7.0c behavior; tests/test_v70d_* run the new rules."""
    if request.module.__name__.rpartition(".")[2].startswith("test_v70d_"):
        yield
        return
    from engine import free_lead_sourcing
    mp = pytest.MonkeyPatch()
    mp.setattr(free_lead_sourcing, "SPILLOVER_DAY_SHARE", 0.0)
    mp.setattr(free_lead_sourcing, "SPILLOVER_ALTERNATE", False)
    mp.setattr(free_lead_sourcing, "DUP_SKIP", False)
    mp.delenv("SPILLOVER_DAY_SHARE", raising=False)
    yield
    mp.undo()


@pytest.fixture(autouse=True, scope="module")
def _pre_v70e_defaults(request):
    """v7.0e: open negotiations count toward buyer priority, deals group under their pilot market, approval-queue replies count, and a
    lower-priority buyer round runs for seller-sourcing metros. Older fixtures pin v7.0d; tests/test_v70e_* run the new rules."""
    if request.module.__name__.rpartition(".")[2].startswith("test_v70e_"):
        yield
        return
    from engine import buyer_targets
    mp = pytest.MonkeyPatch()
    mp.setattr(buyer_targets, "METRO_BY_MARKET", False)
    mp.setattr(buyer_targets, "NEGOTIATION_SIGNALS", False)
    mp.setattr(buyer_targets, "APPROVAL_DEALS", False)
    try:
        import importlib
        import sys
        from pathlib import Path
        scripts = str(Path(__file__).resolve().parents[1] / "scripts")
        if scripts not in sys.path:
            sys.path.insert(0, scripts)
        mp.setattr(importlib.import_module("capacity_orchestrator"), "SOURCING_ROUND", False)
    except Exception:                                                # noqa: BLE001 - a module that can't load has nothing to pin
        pass
    yield
    mp.undo()


@pytest.fixture(autouse=True, scope="module")
def _pre_v71_defaults(request):
    """v7.1 reverse wholesaling: stated buy boxes, the buyer check-in cadence, locked-box markets and ZIPs first, the locked-buyer
    score, the lined-up-buyer cap and READY trigger, and the $1,000 fee floor. Older fixtures pin v7.0e (the $5,000 floor, all off);
    tests/test_v71_* run the new rules."""
    if request.module.__name__.rpartition(".")[2].startswith("test_v71_"):
        yield
        return
    mp = pytest.MonkeyPatch()
    from engine import (buyer_first, buyer_relationships, close_probability, deal_ledger, dispo_ladder, free_lead_sourcing,
                        offer_ladder, offer_math, reverse_wholesale, state_rules)
    mp.setattr(buyer_relationships, "ENABLED", False)
    mp.setattr(reverse_wholesale, "ENABLED", False)
    mp.setattr(free_lead_sourcing, "REVERSE_MARKETS", False)
    mp.setattr(free_lead_sourcing, "LOCKED_ZIPS_FIRST", False)
    mp.setattr(close_probability, "LOCKED_BUYER_POINTS", 0)
    mp.setattr(offer_ladder, "REVERSE_CAP", False)
    mp.setattr(buyer_first, "REVERSE_READY", False)
    mp.setattr(offer_ladder, "FEE_FLOOR", 5_000)
    mp.setattr(deal_ledger, "FEE_FLOOR", 5_000)
    mp.setattr(dispo_ladder, "FEE_FLOOR", 5_000)
    mp.setattr(offer_math, "MIN_BUYOUT_FEE", 5_000)
    mp.setattr(state_rules, "MIN_FEE_OVERRIDE", 5_000)
    try:
        import importlib
        import sys
        from pathlib import Path
        scripts = str(Path(__file__).resolve().parents[1] / "scripts")
        if scripts not in sys.path:
            sys.path.insert(0, scripts)
        mp.setattr(importlib.import_module("national_autopilot"), "RELATIONSHIP_SLOT", False)
    except Exception:                                                # noqa: BLE001 - a module that can't load has nothing to pin
        pass
    yield
    mp.undo()


@pytest.fixture(autouse=True, scope="module")
def _pre_v67_defaults(request):
    """v6.7: no photo / video ask when the listing already shows photos (engine/listing_media). Older fixtures are listed houses whose expected
    replies still ask for photos or a recorded video; tests/test_v67_* run the rule live."""
    if request.module.__name__.rpartition(".")[2].startswith("test_v67_"):
        yield
        return
    from engine import listing_media
    mp = pytest.MonkeyPatch()
    mp.setattr(listing_media, "ENABLED", False)
    yield
    mp.undo()


@pytest.fixture(autouse=True)
def _no_alert_throttle(request, monkeypatch):
    """2026-12-11: status alerts are throttled to one per kind per 6 h in production; every test except the throttle's own sends each
    alert it emits (older tests count alerts)."""
    if "alert_throttle" in request.node.name:
        return
    from engine import buyer_shortlist, desk_alerts
    monkeypatch.setattr(desk_alerts, "THROTTLE_HOURS", 0)
    monkeypatch.setattr(buyer_shortlist, "SKIP_TEXT_DEAD", False)          # 2026-12-12: no SMS ledger lookups in older shortlist fixtures


@pytest.fixture(autouse=True)
def _pre_fee_floor_1211(request):
    """2026-12-11 (operator: any positive fee counts): the fee floor dropped from $5,000 to $1,000 (deal_ledger / offer_ladder /
    dispo_ladder FEE_FLOOR, state_profiles deal_floors.min_spread and fee_ladder, the ingester default). Older fixtures pin the
    $5,000 floor; tests/test_v70f_* and every later version run the new one."""
    if request.module.__name__.rpartition(".")[2].startswith(("test_v70f_", "test_v71", "test_v72", "test_v73", "test_v74")):
        yield
        return
    from engine import deal_ledger, dispo_ladder, offer_ladder, state_rules
    mp = pytest.MonkeyPatch()
    for mod in (deal_ledger, offer_ladder, dispo_ladder):
        mp.setattr(mod, "FEE_FLOOR", 5_000)
    mp.setattr(state_rules, "DEFAULT_FEE_LADDER", (25000.0, 20000.0, 15000.0, 10000.0, 5000.0))
    from engine import supply
    mp.setattr(supply, "ALARM_DAYS", 1.0)
    mp.setattr(supply, "BUYER_ALARM", False)
    cached = state_rules._raw()
    floors = dict(cached.get("deal_floors") or {})
    floors["min_spread"] = 5000
    if floors.get("fee_ladder"):
        floors["fee_ladder"] = [f for f in floors["fee_ladder"] if float(f) >= 5000]
    mp.setitem(cached, "deal_floors", floors)
    from engine import free_lead_sourcing
    mp.setattr(free_lead_sourcing, "FALLBACK_MIN_SPREAD", 5000)
    try:
        import importlib
        import sys
        from pathlib import Path
        scripts = str(Path(__file__).resolve().parents[1] / "scripts")
        if scripts not in sys.path:
            sys.path.insert(0, scripts)
        mp.setattr(importlib.import_module("ingest_scout_batch"), "DEFAULT_MIN_SPREAD", 5000.0)
    except Exception:                                                # noqa: BLE001
        pass
    yield
    mp.undo()


@pytest.fixture(autouse=True, scope="module")
def _pre_v74_defaults(request):
    """v7.4 (2026-12-12): a confirmed buyer who texts an e-mail gets the packet + a confirmation, a casual "Sure thing" gets one "Confirmed"
    ask, a text the reservation refuses becomes [SMS-STUCK] (never an unhandled error), a cancelled scheduled reply records its decision and
    orphans go back to the approval queue, ZeroBounce + the 85% free-quota caps + a permanent verifier cache, Hunter only for Columbus /
    Detroit buyer companies, and the warm-deal listing / caller-name hooks. Older fixtures pin v7.3; tests/test_v74_* run the new rules."""
    if request.module.__name__.rpartition(".")[2].startswith("test_v74_"):
        yield
        return
    from engine import (ai_negotiator, caller_name, contact_enrichment, email_verifier, listing_intel, sms_negotiator, unanswered)
    from engine import anthropic_dispo_brain
    mp = pytest.MonkeyPatch()
    mp.setattr(sms_negotiator, "PACKET_ON_EMAIL", False)
    mp.setattr(sms_negotiator, "CONFIRM_NUDGE", False)
    mp.setattr(sms_negotiator, "CONVERSATION_PRECHECK", False)
    mp.setattr(ai_negotiator, "CANCEL_DECIDES", False)
    mp.setattr(unanswered, "REQUEUE_ORPHANS", False)
    mp.setattr(email_verifier, "QUOTA_CAPS", False)
    mp.setattr(email_verifier, "TTL_SECONDS", 30 * 86400)
    mp.setattr(email_verifier, "PROVIDERS", [p for p in email_verifier.PROVIDERS if p[0] != "zerobounce"])
    mp.setattr(contact_enrichment, "HUNTER_BUYERS_ONLY", False)
    mp.setattr(listing_intel, "ENABLED", False)
    mp.setattr(caller_name, "ENABLED", False)
    mp.setattr(anthropic_dispo_brain, "FMR_IN_TEASER", False)
    mp.setattr(anthropic_dispo_brain, "TARGET_FLOOR_GUARD", False)
    from engine import hot_reply_alerts
    mp.setattr(hot_reply_alerts, "CONDITIONAL_ACCEPT", False)
    try:
        import importlib
        from pathlib import Path
        scripts = str(Path(__file__).resolve().parents[1] / "scripts")
        if scripts not in sys.path:
            sys.path.insert(0, scripts)
        mp.setattr(importlib.import_module("national_autopilot"), "WARM_LEDGER_CHECK", False)
    except Exception:                                                # noqa: BLE001
        pass
    yield
    mp.undo()


@pytest.fixture(autouse=True, scope="module")
def _pre_v75_defaults(request):
    """v7.5: the contract blast (uncapped e-mail + text buyer outreach on a signed deal, its own lane), the 25-buyer shortlist, the whole
    shortlist in an accepted / BUYER_HUNT deal's first wave and the warm-reply reserve. Older fixtures pin the v7.4 behavior;
    tests/test_v75_* run the new rules."""
    if request.module.__name__.rpartition(".")[2].startswith(("test_v75_", "test_v76_", "test_v77_", "test_v78_", "test_v80_")):
        yield
        return
    from engine import buyer_shortlist, contract_blast
    mp = pytest.MonkeyPatch()
    mp.setattr(contract_blast, "ENABLED", False)
    mp.setattr(contract_blast, "REPLY_RESERVE", 0)
    mp.setattr(buyer_shortlist, "SHORTLIST_SIZE", 15)
    mp.setattr(buyer_shortlist, "BLAST_WHOLE_SHORTLIST", False)
    yield
    mp.undo()


@pytest.fixture(autouse=True, scope="module")
def _pre_v76_defaults(request):
    """v7.6: pin pre-v76 constants on older test modules while letting tests/test_v76_* verify all v7.6 behaviors."""
    import sys
    from datetime import timedelta
    from scripts import national_autopilot as na
    if request.module.__name__.rpartition(".")[2].startswith("test_v76_"):
        mp = pytest.MonkeyPatch()
        mp.delenv("AUTO_NEG_EVERY_SECONDS", raising=False)
        mp.setattr(na, "AUTO_NEG_EVERY", timedelta(seconds=60))
        if "national_autopilot" in sys.modules:
            mp.setattr(sys.modules["national_autopilot"], "AUTO_NEG_EVERY", timedelta(seconds=60))
        yield
        mp.undo()
        return
    if request.module.__name__.rpartition(".")[2].startswith(("test_v77_", "test_v78_", "test_v80_")):
        yield
        return
    from engine import (
        ai_negotiator, auto_negotiator, contract_blast, conversation,
        human_copy, llm_router, routine_replies, sms_gateway, sms_negotiator,
    )
    from scripts import capacity_orchestrator
    mp = pytest.MonkeyPatch()
    if contract_blast.REPLY_RESERVE == 8:
        mp.setattr(contract_blast, "REPLY_RESERVE", 2)
        mp.setattr(contract_blast, "RESERVE_UNTIL_HOUR", 16)
    mp.setenv("AUTO_NEG_EVERY_SECONDS", "180")
    mp.setattr(na, "AUTO_NEG_EVERY", timedelta(minutes=3))
    if "national_autopilot" in sys.modules:
        mp.setattr(sys.modules["national_autopilot"], "AUTO_NEG_EVERY", timedelta(minutes=3))
    mp.setattr(ai_negotiator, "INVITED_OFFER_ROUTE", False)
    mp.setattr(human_copy, "MAILBOX_SIGNATURES", False)
    mp.setattr(auto_negotiator, "P0_P1_FAST_LANE", False)
    mp.setattr(conversation, "LIVE_SESSION_FAST_LANE", False)
    mp.setattr(conversation, "ACTIVE_DEAL_BUYER_EXEMPT", False)
    mp.setattr(routine_replies, "LIVE_FAST_LANE", False)
    mp.setattr(ai_negotiator, "LIVE_SESSION_MODE", False)
    mp.setattr(llm_router, "FREE_FIRST_NORMAL", False)
    mp.setattr(capacity_orchestrator, "REFILL_TRIGGER_DAYS", 0.0)
    mp.setattr(sms_gateway, "LIVE_SESSION_FAST_LANE", False, raising=False)
    mp.setattr(sms_negotiator, "SAFE_CONTEXT_FALLBACK", False)
    mp.setattr(sms_negotiator, "STUCK_BUYER_FALLBACK", False)
    yield
    mp.undo()


@pytest.fixture(autouse=True, scope="module")
def _pre_v77_defaults(request):
    """v7.7: pin new fallback/tier-1/drain/launch switches off for pre-v77 test suites; test_v77_* exercise them live."""
    if request.module.__name__.rpartition(".")[2].startswith(("test_v77_", "test_v78_", "test_v80_")):
        yield
        return
    from engine import (
        ai_negotiator, auto_negotiator, ceo_negotiator, contact_enrichment, deal_ledger,
        dispo_launch, email_verifier, free_lead_sourcing, llm_router,
        public_data_enricher, unsent_drafts,
    )
    mp = pytest.MonkeyPatch()
    mp.setattr(ai_negotiator, "CLOSING_FEWSHOTS_IN_MEMORY", False)
    mp.setattr(email_verifier, "LOCAL_MX_FALLBACK", False)
    mp.setattr(llm_router, "PAID_TIER1_ALIAS", False)
    mp.setattr(llm_router, "PAID_TIER1_NONCLOSING_ROUTES", False)
    mp.setattr(contact_enrichment, "GEMINI_SEARCH_FALLBACK", False)
    mp.setattr(contact_enrichment, "DIRECT_HTTPX_FALLBACK", False)
    mp.setattr(public_data_enricher, "FLOOD_LIVING_ATLAS_ENABLED", False)
    mp.setattr(auto_negotiator, "WAKE_HOLD_BYPASS_WARM", False)
    mp.setattr(ceo_negotiator, "CEO_AUTOSEND_IN_LIVE", False)
    mp.setattr(unsent_drafts, "AUTO_DRAIN_SAFE_HOLDS", False)
    mp.setattr(deal_ledger, "PORTFOLIO_GOLD_ENABLED", False)
    mp.setattr(free_lead_sourcing, "BATCH_UW_COMPS_FALLBACK", False)
    mp.setattr(dispo_launch, "ENABLED", False)
    yield
    mp.undo()


@pytest.fixture(autouse=True, scope="module")
def _pre_v78_defaults(request):
    """v7.8: pin conversion-engine, shortlist priority, anti-circumvention, comps clamp, creative pivot & salvage switches off for pre-v78 suites."""
    import sys
    mod_name = request.module.__name__.rpartition(".")[2]
    if mod_name.startswith(("test_v78_", "test_v80_")):
        from scripts import national_autopilot as na
        mp = pytest.MonkeyPatch()
        mp.setenv("TOUCH3_CONVERSION_V78", "on")
        mp.setattr(na, "TOUCH3_CONVERSION_V78", True)
        mp.setattr(na, "BUYER_PRIORITY_V78", True)
        yield
        mp.undo()
        return
    from engine import (
        agent_network, ai_negotiator, auto_negotiator, buyer_shortlist, deal_ledger,
        deal_underwriting, free_lead_sourcing, outreach_policy, photo_packer,
        salvage, sms_gateway, sms_negotiator, sms_transport,
    )
    from scripts import national_autopilot as na
    mp = pytest.MonkeyPatch()
    mp.setattr(buyer_shortlist, "CLEAR_SHORTLISTS_24H", False)
    mp.setattr(sms_transport, "BUYER_SMS_PRIORITY_V78", False)
    mp.setattr(na, "BUYER_PRIORITY_V78", False)
    mp.setattr(na, "PITCHES_PER_CYCLE", 5)
    mp.setenv("TOUCH3_CONVERSION_V78", "off")
    mp.setattr(na, "TOUCH3_CONVERSION_V78", False)
    if "national_autopilot" in sys.modules:
        mod_na = sys.modules["national_autopilot"]
        mp.setattr(mod_na, "BUYER_PRIORITY_V78", False)
        mp.setattr(mod_na, "PITCHES_PER_CYCLE", 5)
        mp.setattr(mod_na, "TOUCH3_CONVERSION_V78", False)
    mp.setattr(outreach_policy, "INDIANA_BELOW_SIGNATURE", False)
    mp.setattr(outreach_policy, "MLS_SPEC_GUARD_V78", False)
    mp.setattr(photo_packer, "HIDE_UNCONTRACTED_SPECS_V78", False)
    mp.setattr(free_lead_sourcing, "TOUCH1_CONVERSION_V78", False)
    mp.setattr(free_lead_sourcing, "DEFAULT_CONTACT_LOOKUPS", 12)
    mp.setattr(free_lead_sourcing, "GEMINI_CONTACT_LOOKUPS_V78", False)
    mp.setattr(sms_gateway, "BUYER_OPTIN_V78", False)
    mp.setattr(sms_negotiator, "CONTRACT_COPY_V78", False)
    mp.setattr(sms_negotiator, "BUYER_OPTIN_V78", False)
    mp.setattr(sms_negotiator, "WALKTHROUGH_NO_GHOST_V78", False)
    mp.setattr(sms_negotiator, "MLS_ANTI_CIRC_V78", False)
    mp.setattr(sms_negotiator, "CREATIVE_NOVATION_PIVOT_V78", False)
    mp.setattr(ai_negotiator, "CREATIVE_NOVATION_PIVOT_V78", False)
    mp.setattr(ai_negotiator, "WALKTHROUGH_NO_GHOST_V78", False)
    mp.setattr(deal_underwriting, "COMPS_CLAMP_V78", False)
    mp.setattr(deal_ledger, "COMPS_CLAMP_V78", False)
    mp.setattr(auto_negotiator, "SALVAGE_DRAIN_V78", False)
    mp.setattr(salvage, "SALVAGE_NEXT_STEP_V78", False)
    mp.setattr(agent_network, "ENABLED", False)
    yield
    mp.undo()


@pytest.fixture(autouse=True, scope="module")
def _pre_v80_defaults(request):
    """v8.0: keep legacy v7.0h/v7.8 test assertions intact on older suites while test_v80_* run all v8.0 behaviors."""
    mod_name = request.module.__name__.rpartition(".")[2]
    if mod_name.startswith("test_v80_"):
        yield
        return
    from engine import ai_negotiator, buyer_shortlist, reply_brain, sms_transport
    mp = pytest.MonkeyPatch()
    mp.setattr(sms_transport, "VOIP_PERMANENT_V80", False)
    mp.setattr(sms_transport, "COLD_SMS_SPILLOVER_V80", False)
    mp.setattr(ai_negotiator, "CALIBRATED_V3_V80", False)
    mp.setattr(reply_brain, "ATTRIBUTION_V80", False)
    mp.setattr(buyer_shortlist, "REAP_STALE_PITCHES_V80", False)
    yield
    mp.undo()


@pytest.fixture(autouse=True, scope="module")
def _pre_v81_defaults(request):
    """v8.1: polite passes, the SMS rewrite pass, the no-raise ladder, cross-deal routing, SMS tiers, the cold-metro whitelist and the primary
    desk cap. Older fixtures pin the v8.0.1 behavior; tests/test_v81_* run the new rules."""
    mod_name = request.module.__name__.rpartition(".")[2]
    if mod_name.startswith(("test_v81_", "test_v811_")):
        yield
        return
    import importlib
    mp = pytest.MonkeyPatch()
    import sys
    from pathlib import Path
    scripts_dir = str(Path(__file__).resolve().parents[1] / "scripts")
    if scripts_dir not in sys.path:
        sys.path.insert(0, scripts_dir)
    mp.setenv("PRIMARY_DESK_CAP", "off")                            # a sender module loaded later (script_loader) reads these at import
    mp.setenv("COLD_METRO_WHITELIST", "off")
    for module, name, value in V81_SWITCHES:
        mp.setattr(importlib.import_module(module), name, value)
        if module == "scripts.national_autopilot":                  # the sender is also imported by its bare name (core/script_loader)
            mp.setattr(importlib.import_module("national_autopilot"), name, value)
    yield
    mp.undo()


V81_SWITCHES: list[tuple[str, str, object]] = [
    ("engine.text_rules", "POLITE_PASS", False),
    ("engine.sms_negotiator", "REWRITE_PASS", False),
]
V81_SWITCHES.append(("engine.offer_ladder", "NO_RAISE_WITHOUT_COUNTER", False))
V81_SWITCHES.append(("engine.anthropic_dispo_brain", "CANONICAL_BUYER_PRICE", False))
V81_SWITCHES.append(("engine.deal_routing", "ENABLED", False))
V81_SWITCHES.append(("engine.sms_transport", "SMS_TIERS", False))
V81_SWITCHES.append(("engine.conversation", "WARM_DEAL_PITCH", False))
V81_SWITCHES.append(("engine.sms_transport", "STATE_DISCLOSURE_TEXTS", False))
V81_SWITCHES.append(("engine.deal_ledger", "LADDER_IS_CANONICAL", False))
V81_SWITCHES.append(("engine.sms_transport", "CANONICAL_PITCH_PRICE", False))
V81_SWITCHES.append(("engine.sms_negotiator", "PACKET_SNAPSHOT", False))
V81_SWITCHES.append(("scripts.national_autopilot", "PRIMARY_DESK_CAP", None))
V81_SWITCHES.append(("scripts.national_autopilot", "COLD_METRO_WHITELIST", ()))
V81_SWITCHES.append(("engine.offer_letter", "DUPLICATE_GUARD", False))
V81_SWITCHES.append(("engine.auto_negotiator", "VENDOR_NOTICES", False))
V81_SWITCHES.append(("engine.deal_ledger", "COUNTER_PARSE", False))
V81_SWITCHES.append(("engine.zero_reask", "LISTING_AWARE", False))
V81_SWITCHES.append(("engine.deal_ledger", "AUTO_CLOSE", False))
V81_SWITCHES.append(("engine.ai_negotiator", "COMPETING_REPLY", False))
V81_SWITCHES.append(("engine.sms_negotiator", "COMPETING_TEXT", False))
V81_SWITCHES.append(("engine.offer_letter", "WRITTEN_OFFER_OUT", False))


@pytest.fixture(autouse=True, scope="module")
def _pre_v811_defaults(request):
    """v8.1.1: the number screen in front of Telnyx, the SMS human handoff, buyer anchoring after "Confirmed", the honest buyer price,
    the pool fallback for hunt pitches and the fleet status line. Older fixtures (invented 555 numbers fail the number's own checks)
    pin them off; tests/test_v811_* run the new rules."""
    mod_name = request.module.__name__.rpartition(".")[2]
    if mod_name.startswith("test_v811_"):
        yield
        return
    import importlib
    mp = pytest.MonkeyPatch()
    for module, name, value in V811_SWITCHES:
        mp.setattr(importlib.import_module(module), name, value)
        if module == "scripts.national_autopilot":
            import sys
            from pathlib import Path
            scripts_dir = str(Path(__file__).resolve().parents[1] / "scripts")
            if scripts_dir not in sys.path:
                sys.path.insert(0, scripts_dir)
            mp.setattr(importlib.import_module("national_autopilot"), name, value)
    yield
    mp.undo()


V811_SWITCHES: list[tuple[str, str, object]] = [
    ("engine.number_screen", "SCREEN", False),
    ("engine.sms_handoff", "ENABLED", False),
    ("engine.sms_negotiator", "ANCHOR_AFTER_CONFIRM", False),
    ("engine.sms_negotiator", "HONEST_BUYER_PRICE", False),
    ("engine.desk_dispatch", "POOL_FALLBACK", False),
    ("scripts.national_autopilot", "FLEET_STATUS", False),
]


@pytest.fixture(autouse=True, scope="module")
def _pre_v82_defaults(request):
    """v8.2: active-deal buyer pitches exempt from the cross-deal cold cap, the pool roll and pending-pitch revival, the seller hold, the
    per-deal buyer price pin, distinct refusal counts, the one stop list for texts, the fact ledger, strict buyer verification and 40012 as
    a bad number (not a carrier strike). Older fixtures pin the pre-v8.2 behavior; tests/test_v82_* run the new rules."""
    mod_name = request.module.__name__.rpartition(".")[2]
    if mod_name.startswith("test_v82_"):
        yield
        return
    import importlib
    mp = pytest.MonkeyPatch()
    for module, name, value in V82_SWITCHES:
        mp.setattr(importlib.import_module(module), name, value)
        if module == "scripts.national_autopilot":
            import sys
            from pathlib import Path
            scripts_dir = str(Path(__file__).resolve().parents[1] / "scripts")
            if scripts_dir not in sys.path:
                sys.path.insert(0, scripts_dir)
            mp.setattr(importlib.import_module("national_autopilot"), name, value)
    yield
    mp.undo()


V82_SWITCHES: list[tuple[str, str, object]] = [
    ("engine.conversation", "ACTIVE_DEALS_V82", False),
    ("engine.conversation", "DISTINCT_REFUSALS", False),
    ("engine.desk_dispatch", "ACTIVE_PITCHES_V82", False),
    ("engine.desk_dispatch", "POOL_ROLL", False),
    ("engine.desk_dispatch", "REVIVE_V82", False),
    ("engine.buyer_shortlist", "KEEP_PENDING_V82", False),
    ("engine.deal_ledger", "PIN_PRICE", False),
    ("engine.dnc", "SELF_HEAL", False),
    ("engine.fact_ledger", "ENABLED", False),
    ("engine.offer_ladder", "STRICT_COMMIT", False),
    ("engine.sms_transport", "CARRIER_REJECT", {"40002", "40300", "40008", "40012", "40003"}),
    ("scripts.national_autopilot", "BUYER_PITCHES_HOLD_SELLERS", False),
]


@pytest.fixture(autouse=True, scope="module")
def _pre_v822_defaults(request):
    """v8.2.2: the primary / seller-side send lockdown, 1-segment cold buyer texts and cold-text pacing, and "Confirmed" always taking the
    buyer path. Older fixtures run with them off (they send from the primary and to invented agents of signed deals on purpose);
    tests/test_v822_* run the new rules."""
    mod_name = request.module.__name__.rpartition(".")[2]
    if mod_name.startswith("test_v822_"):
        yield
        return
    import importlib
    mp = pytest.MonkeyPatch()
    mp.setenv("SELLER_SIDE_LOCK", "off")
    mp.setenv("PRIMARY_AUTOMATED_LOCK", "off")
    for module, name, value in V822_SWITCHES:
        mp.setattr(importlib.import_module(module), name, value)
    importlib.import_module("engine.send_lockdown").reset()
    yield
    mp.undo()


V822_SWITCHES: list[tuple[str, str, object]] = [
    ("engine.sms_transport", "COLD_COPY", False),
    ("engine.sms_transport", "COLD_PACING", False),
    ("engine.sms_negotiator", "CONFIRM_ROUTES_BUYER", False),
    ("engine.desk_dispatch", "CATCH_ALL_GMAIL", False),
    ("engine.contract_blast", "BUYER_DEADLINE_SCRUB", False),
    ("engine.listing_intel", "ACTIVE_ONLY", False),
    ("engine.sms_transport", "SPAM_HOLD", False),
]


@pytest.fixture(autouse=True, scope="module")
def _pre_v825_defaults(request):
    """v8.2.5: the lazy thread-history clock and the sender-scoped subject search, check-back acknowledgments with no reply, and the
    answer cap lifted (to an anti-loop ceiling) for someone who wrote us in 24 hours. Older fixtures run with them off;
    tests/test_v825_* run the new rules."""
    mod_name = request.module.__name__.rpartition(".")[2]
    if mod_name.startswith("test_v825_"):
        yield
        return
    import importlib
    mp = pytest.MonkeyPatch()
    for module, name, value in V825_SWITCHES:
        mp.setattr(importlib.import_module(module), name, value)
    yield
    mp.undo()


@pytest.fixture(autouse=True, scope="module")
def _pre_v826_defaults(request):
    """v8.2.6: Gmail thread-id history search with a per-thread limit, and messages deferred on earlier passes taken last. Older fixtures
    run with them off; tests/test_v826_* run the new rules."""
    mod_name = request.module.__name__.rpartition(".")[2]
    if mod_name.startswith("test_v826_"):
        yield
        return
    import importlib
    mp = pytest.MonkeyPatch()
    for module, name, value in V826_SWITCHES:
        mp.setattr(importlib.import_module(module), name, value)
    yield
    mp.undo()


V826_SWITCHES: list[tuple[str, str, object]] = [
    ("engine.auto_negotiator", "THREAD_ID_SEARCH", False),
    ("engine.auto_negotiator", "DEFER_LAST", False),
]


V825_SWITCHES: list[tuple[str, str, object]] = [
    ("engine.auto_negotiator", "HISTORY_LAZY", False),
    ("engine.auto_negotiator", "SUBJECT_SCOPED", False),
    ("engine.text_rules", "CHECKBACK_ACK", False),
    ("engine.conversation", "ENGAGED_ANSWER_EXEMPT", False),
]


@pytest.fixture(autouse=True, scope="module")
def _pre_v8211_defaults(request):
    """v8.2.11: occupancy reaches buyer copy only from a plain, verified statement. Older fixtures run with it off;
    tests/test_v8211_* run the new rules."""
    mod_name = request.module.__name__.rpartition(".")[2]
    if mod_name.startswith("test_v8211_"):
        yield
        return
    import importlib
    mp = pytest.MonkeyPatch()
    for module, name, value in V8211_SWITCHES:
        mp.setattr(importlib.import_module(module), name, value)
    yield
    mp.undo()


V8211_SWITCHES: list[tuple[str, str, object]] = [
    ("engine.deal_ledger", "OCCUPANCY_STRICT", False),
    ("engine.property_record", "VERIFIED_OCCUPANCY_ONLY", False),
]


@pytest.fixture(autouse=True, scope="module")
def _pre_v8212_defaults(request):
    """v8.2.12: hand-handled / operator-only contacts get no automated send. Older fixtures flag rows hand_handled / human_thread and
    still expect their sends; tests/test_v8212_* run the new rule."""
    mod_name = request.module.__name__.rpartition(".")[2]
    if mod_name.startswith("test_v8212_"):
        yield
        return
    mp = pytest.MonkeyPatch()
    mp.setenv("HAND_HANDLED_LOCK", "off")
    yield
    mp.undo()


V8213_SWITCHES: list[tuple[str, str, object]] = [
    ("engine.offer_ladder", "SOLVE_CAPPED_BY_UNDERWRITING", False),
    ("engine.offer_ladder", "VISION_BLOCK", False),
    ("engine.deal_ledger", "CANONICAL_FIGURES_OUT", False),
]


@pytest.fixture(autouse=True, scope="module")
def _pre_v8213_defaults(request):
    """v8.2.13: a remembered buyer-max solve never outranks the deal's own underwriting, and a vision-flagged ceiling states no number.
    Older fixtures remember a solve with no matching underwriting; tests/test_v8213_* run the new rules."""
    import importlib
    mod_name = request.module.__name__.rpartition(".")[2]
    if mod_name.startswith("test_v8213_"):
        yield
        return
    mp = pytest.MonkeyPatch()
    for module, name, value in V8213_SWITCHES:
        mp.setattr(importlib.import_module(module), name, value)
    yield
    mp.undo()


V8214_SWITCHES: list[tuple[str, str, object]] = [
    ("engine.send_lockdown", "STOP_AT_DISPATCH", False),
    ("engine.verified_copy", "ENABLED", False),
    ("engine.deal_ledger", "VERIFIED_FACTS_OUT", False),
    ("engine.sms_approval", "ENABLED", False),
]


@pytest.fixture(autouse=True, scope="module")
def _pre_v8214_defaults(request):
    """v8.2.14: automated texts wait for the operator's approval, guarded deals carry verified facts only, and the stop list is
    re-read at dispatch for every e-mail. Older fixtures send texts by themselves; tests/test_v8214_* run the new rules."""
    import importlib
    mod_name = request.module.__name__.rpartition(".")[2]
    if mod_name.startswith("test_v8214_"):
        yield
        return
    mp = pytest.MonkeyPatch()
    for module, name, value in V8214_SWITCHES:
        mp.setattr(importlib.import_module(module), name, value)
    yield
    mp.undo()


V8216_SWITCHES: list[tuple[str, str, object]] = [
    ("engine.buyer_targets", "CONFIRMED_NEEDS_COMMITMENT", False),
    ("engine.contract_blast", "GUARDED_NO_URGENCY", False),
]


@pytest.fixture(autouse=True, scope="module")
def _pre_v8216_defaults(request):
    """v8.2.16: a "Confirmed" alone is not a committed buyer, and a verified-facts-only deal carries no urgency paragraph (no walk window,
    no first-come terms). Older fixtures keep the old readings; tests/test_v8216_* run the new rules."""
    import importlib
    mod_name = request.module.__name__.rpartition(".")[2]
    if mod_name.startswith("test_v8216_"):
        yield
        return
    mp = pytest.MonkeyPatch()
    for module, name, value in V8216_SWITCHES:
        mp.setattr(importlib.import_module(module), name, value)
    yield
    mp.undo()


@pytest.fixture(autouse=True, scope="module")
def _pre_v8217_defaults(request):
    """v8.2.17: human-required stop, title-administrative split, conversation-quality review on routine sends, full check-in
    eligibility and the 5 / 8 / 10 minute reply tiers. Older fixtures run with them off; tests/test_v8217_* run the new rules."""
    mod_name = request.module.__name__.rpartition(".")[2]
    if mod_name.startswith("test_v8217_"):
        yield
        return
    import importlib
    mp = pytest.MonkeyPatch()
    for module, name, value in V8217_SWITCHES:
        mp.setattr(importlib.import_module(module), name, value)
    yield
    mp.undo()


V8217_SWITCHES: list[tuple[str, str, object]] = [
    ("engine.auto_negotiator", "HUMAN_REQUIRED_HOOK", False),
    ("engine.auto_negotiator", "TITLE_ADMIN_SPLIT", False),
    ("engine.conversation_quality", "ENABLED", False),
    ("engine.routine_replies", "QUALITY_ALWAYS", False),
    ("engine.buyer_relationships", "FULL_ELIGIBILITY", False),
    ("engine.reply_sla", "TIERS_ON", False),
    ("engine.supply", "RESERVE", 0),
]
