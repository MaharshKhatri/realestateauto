"""Production boundaries for the national fleet, sourcing, attribution and backups."""
import base64
import json
import sqlite3
import tarfile
from contextlib import nullcontext
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from deploy.state_backup import backup
from engine import anthropic_dispo_brain as brain
from engine import bandit_optimizer as bandit, closing_packet, deal_ledger, desk_state
from engine import mailbox_pool as fleet, outreach_policy as policy, sourcing_waterfall as waterfall

NOW = datetime(2026, 12, 7, 16, tzinfo=timezone.utc)


@pytest.mark.parametrize("state", ["PA", "MO", "SC", "IL", "OK", "IA", "KY", "NE", "VA", "", "XX"])
def test_cold_seller_allowlist_fails_closed(state):
    assert not policy.seller_allowed(state, NOW)


@pytest.mark.parametrize("state,effective", [("RI", date(2027, 1, 1)), ("DE", date(2027, 2, 26))])
def test_effective_state_gates(state, effective):
    assert policy.seller_allowed(state, effective - timedelta(days=1))
    assert not policy.seller_allowed(state, effective)
    from engine import send_state_gate as gate
    assert gate.blocked_reason(state, gate.LISTING_INQUIRY, "Still available?", today=effective - timedelta(days=1)) is None
    assert "blocked state" in gate.blocked_reason(state, gate.LISTING_INQUIRY, "Still available?", today=effective)


def test_statutory_controls_and_unsigned_la_packet(tmp_path, monkeypatch):
    monkeypatch.setenv("NATIONAL_AUTOPILOT_STATE_DIR", str(tmp_path))
    assert policy.seller_copy(policy.HEADER + "\nHello", "IN").count(policy.HEADER) == 1
    assert policy.seller_copy("Hello", "IN").startswith(policy.HEADER)
    assert "separate_precontract_disclosure" in policy.matrix()["transaction_controls"]["OH"]
    for state in ("AZ", "LA", "ND"):
        assert policy.matrix()["written_disclosures"][state] in policy.seller_copy("Hello", state)
    deal = {"id":"test", "state":"LA", "street":"10 Example St", "facts":{"price_floor":100000},
            "seller_name":"A Seller", "title_company":"Title", "title_email":"escrow@example.test"}
    buyer = {"legal_name":"B Buyer", "committed_price":120000, "qualified":True,
             "confirmation_message_id":"<written>", "funding_evidence_id":"<deposit>"}
    assert closing_packet.eligible(deal, buyer)
    assert closing_packet.generate(deal, buyer, NOW) is None
    assert not (tmp_path / "ready_to_sign" / "test").exists()


def test_active_deal_dispo_and_verified_signed_assignable_buyer(monkeypatch):
    monkeypatch.setattr(brain, "_na", lambda: SimpleNamespace(suppression_reason=lambda *_: None))
    row = {"email":"buyer@example.test", "market":"Pittsburgh, PA", "email_verdict":"SAFE_TO_EMAIL",
           "max_price":150000, "signed_assignable_only":True}
    deal = {"id":"deal", "state":"PA", "stage":"WALKTHROUGH_OPEN", "priority":0,
            "street":"10 Example St", "city":"Pittsburgh", "zip":"15201", "facts":{"price_floor":75000}}
    assert not policy.seller_allowed("PA", NOW)
    assert brain.pitch(deal, [row], NOW) == 0
    deal["stage"] = "UNDER_CONTRACT"
    assert brain.pitch(deal, [row], NOW) == 0
    deal["signed_assignable_agreement_id"] = "<signed>"
    assert brain.pitch(deal, [row], NOW) == 1
    action = next(iter(deal["actions"].values()))
    assert action["to"] == row["email"] and deal["street"] not in action["body"]
    deal["facts"]["price_floor"] = 155000
    assert not deal_ledger.fits_buyer(deal, deal["buyers"][row["email"]])


def test_dns_preflight_and_dynamic_fleet(monkeypatch):
    env = {f"POOL_SMTP_{n}_USER": f"m{n}@example.test" for n in (0, 1, 10, 30, 42)}
    assert fleet.slots(env) == [1, 10, 30, 42]
    monkeypatch.setenv("WORKSPACE_DAILY_CAP", "75")
    assert [fleet.warmup(d, "pool42") for d in (1, 4, 8, 25)] == [10, 20, 30, 35]
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
    key = rsa.generate_private_key(65537, 2048).public_key()
    public = base64.b64encode(key.public_bytes(Encoding.DER, PublicFormat.SubjectPublicKeyInfo)).decode()
    records = {"example.test":["v=spf1 include:_spf.google.com -all"],
               "_dmarc.example.test":["v=DMARC1; p=reject;"],
               "google._domainkey.example.test":["v=DKIM1; k=rsa; p=" + public]}
    lookup = lambda name: records.get(name, [])
    assert fleet.dns_auth("example.test", lookup=lookup, selectors=["google"])
    for key in records.copy():
        saved = records.pop(key)
        assert not fleet.dns_auth("example.test", lookup=lookup, selectors=["google"])
        records[key] = saved
    records["example.test"].append("v=spf1 +all")
    assert not fleet.dns_auth("example.test", lookup=lookup)


def test_rate_limit_crosses_sender_domains_and_reopens(monkeypatch):
    monkeypatch.setenv("RECIPIENT_DOMAIN_HOURLY_CAP", "99")
    rows = [{"status":status, "sender_domain":f"{n}.example.test",
             "timestamp":(NOW-timedelta(minutes=30)).isoformat(), "to":f"agent{n}@broker.example"}
            for n, status in enumerate(("sent", "sending", "ambiguous"))]
    assert not fleet.domain_room("a@another.test", "new@Broker.example", rows, NOW)
    assert fleet.domain_room("a@another.test", "new@other.example", rows, NOW)
    assert fleet.domain_room("a@another.test", "new@broker.example", rows, NOW + timedelta(hours=1))
    assert not fleet.trips(1, 19) and not fleet.trips(1, 23)
    assert fleet.trips(3, 300) and not fleet.trips(2, 50)


@pytest.mark.parametrize("body", ["Hi ,\nNo more emails", "Hi Pat, https://broker.example, opt out",
                                  "Hi Pat, <p>hello</p> opt out", "Hi Pat, still available?"])
def test_lint_blocks_before_cold_send(body):
    assert policy.cold_error("Listing availability", body)
    assert policy.cold_error("Hi {{name}}", "Reply no more")
    assert not policy.cold_error("Listing availability", "Hi Pat,\nIs it still available?\nReply no more to opt out.")


def test_attribution_inherits_send_dimensions_and_balances_exploration(tmp_path, monkeypatch):
    monkeypatch.setenv("NATIONAL_AUTOPILOT_STATE_DIR", str(tmp_path))
    row = {"city":"Detroit", "state":"MI", "zip":"48204", "status":"back on market",
           "street":"7 Example St", "subject":"7 Example St", "subject_variant":"availability"}
    for i in range(3):
        thread = f"<email{i}>"
        bandit.log("sent", row, thread, thread, NOW)
        for stage in ("replied","floor","walkthrough","buyer_match","closed"):
            bandit.log(stage, {}, thread, stage+thread, NOW + timedelta(days=1))
            bandit.log(stage, {}, thread, stage+thread, NOW + timedelta(days=2))
    with sqlite3.connect(tmp_path/"attribution.db") as db:
        assert db.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        assert db.execute("SELECT COUNT(*) FROM funnel").fetchone()[0] == 18
        assert db.execute("SELECT DISTINCT market,zip,cohort,variant,hour FROM funnel").fetchall() == [
            ("detroit","48204","back_on_market","availability",11)]
    values = bandit.scores()
    assert values["detroit"] > 1
    outcomes = [bandit.choose(["x","y"], key=str, seed=i, values={"x":2,"y":0}) for i in range(500)]
    assert 18 < outcomes.count("y") < 60
    other = dict(row, city="Other")
    assert bandit.prioritize([other,row], NOW, values=values)[0] == row
    rows = [bandit.subject_for({**row, "id":str(i), "subject_variant":None}, NOW) for i in range(40)]
    assert sum(r["subject_variant"] == "availability" for r in rows) > 30
    assert bandit.subject_for({**row, "in_reply_to":"<parent>"}, NOW)["subject"] == row["subject"]


@pytest.mark.parametrize("row,cohort", [
    ({"remarks":"fell out of escrow"}, "back_on_market"),
    ({"ask":85000, "original_list_price":100000}, "price_drop"),
    ({"dom":60, "description":"vacant duplex"}, "distressed"),
    ({"remarks":"probate estate"}, "estate_absentee"),
    ({"dom":59, "description":"vacant"}, "other"),
])
def test_distress_cohorts(row, cohort):
    assert bandit.cohort(row) == cohort


def test_sourcing_waterfall_order_and_bounded_public_evidence(monkeypatch):
    events = []
    url = "https://listings.example.org/12"
    def record(name, result):
        def call(*args, **kwargs):
            events.append(name)
            return result
        return call
    monkeypatch.setattr(waterfall.public, "hud_fmr", record("hud", {"level":"zip"}))
    monkeypatch.setattr(waterfall.public, "fred_velocity", record("fred", {"days":22}))
    monkeypatch.setattr(waterfall.contacts, "_tavily", record("tavily", {"results":[{"url":url}]}))
    monkeypatch.setattr(waterfall.contacts, "_serper", record("serper", {"organic":[{"link":url}]}))
    monkeypatch.setattr(waterfall.contacts, "_robots_ok", lambda url:(True, "allowed"))
    monkeypatch.setattr(waterfall.contacts, "_site_refused", lambda *_:False)
    monkeypatch.setattr(waterfall.contacts, "_page", record("read", None))
    monkeypatch.setattr(waterfall.fls, "_env_key", lambda *_:"configured-for-test")
    def actor(actor, params, **kwargs):
        events.append("apify")
        assert params["maxCrawlPages"] == 1 and params["respectRobotsTxtFile"]
        assert kwargs["max_charge_usd"] == .04
        return {"ok":True,"run":{"defaultDatasetId":"demo"}}
    monkeypatch.setattr(waterfall.fls, "apify_run", actor)
    monkeypatch.setattr(waterfall.fls, "_http", lambda *a, **kw: SimpleNamespace(
        status_code=200, json=lambda:[{"url":url,"markdown":"Verified listing page"}]))
    result = waterfall.evidence({"city":"Detroit", "state":"MI", "zips":["48204"], "county_fips":"26163"}, NOW)
    assert events == ["hud","fred","tavily","serper","read","apify"]
    assert result["pages"] == [{"url":url,"extract":"Verified listing page"}]


def test_pruning_requires_exact_property_and_preserves_ask_and_dom(tmp_path, monkeypatch):
    path = tmp_path/"queue.json"
    rows = [{"id":str(n),"street":f"{n} Example St","city":"Detroit","state":"MI","zip":"48204",
             "listing_url":"https://listings.example.org/"+str(n), "ask":89000, "dom":75} for n in range(1,5)]
    path.write_text(json.dumps({"items":rows}))
    monkeypatch.setattr(brain, "_na", lambda:SimpleNamespace(
        QUEUE_PATH=path, load_queue=lambda:desk_state.read(path,{})["items"], ET=ZoneInfo("America/New_York"),
        parse_iso=lambda t:datetime.fromisoformat(t) if t else None, file_lock=lambda *_:nullcontext(),
        atomic_write_json=lambda p,data:desk_state.atomic(p,json.dumps(data))))
    def listing(street,*args):
        rec = {"status":"Active", "list_price":87000, "days_on_market":76} if street.startswith("1 ") else {}
        return {"audit":{"listing":rec}}
    monkeypatch.setattr(waterfall.fls, "listing_lookup", listing)
    pages = {"2":"2 Example St, Detroit 48204\nStatus: Pending",
             "3":"9 Other St, Detroit 48204\nStatus: Active",
             "4":"4 Example St, Detroit 48204\nProperty status: For sale"}
    monkeypatch.setattr(waterfall.contacts, "_page", lambda run,url,*,fresh:(pages[url[-1]],url) if fresh else None)
    assert brain.prune(NOW, limit=1) == {"checked":1, "inactive":0}
    assert desk_state.read(path,{})["freshness_required_on"] == "2026-12-07"
    assert brain.prune(NOW) == {"checked":3, "inactive":1}
    result = desk_state.read(path,{})["items"]
    assert [r["freshness_hold"] for r in result] == [False,True,True,False]
    assert (result[0]["ask"],result[0]["dom"]) == (87000,76)
    assert (result[1]["ask"],result[1]["dom"]) == (89000,75)
    assert brain.prune(NOW)["checked"] == 0


def test_seven_daily_snapshots_restore_committed_wal(tmp_path):
    state = tmp_path/"state"
    state.mkdir()
    (state/"ledger.json").write_text('{"preserved":true}')
    with sqlite3.connect(state/"contacts.db") as source:
        source.execute("PRAGMA journal_mode=WAL")
        source.execute("CREATE TABLE items(n)")
        source.execute("INSERT INTO items VALUES(12)")
        source.commit()
        for n in range(8):
            archive = backup(tmp_path, NOW + timedelta(days=n))
        assert backup(tmp_path, NOW + timedelta(days=7)) == archive
        archives = sorted((state/"backups").glob("*.tar.gz"))
        assert len(archives) == 7 and archives[0].name == "2026-12-08.tar.gz"
        assert archive.stat().st_mode & 0o777 == 0o600
        with tarfile.open(archive) as tar:
            assert sorted(tar.getnames()) == ["state/contacts.db", "state/ledger.json"]
            restored = tmp_path/"restore.db"
            restored.write_bytes(tar.extractfile("state/contacts.db").read())
        with sqlite3.connect(restored) as db:
            assert db.execute("SELECT n FROM items").fetchall() == [(12,)]


def test_deployed_services_are_bounded_and_every_timer_has_a_target():
    units = Path(__file__).resolve().parents[1]/"deploy"/"systemd"
    for path in units.glob("*.timer"):
        assert (units/(path.stem+".service")).is_file()
    for path in units.glob("*.service"):
        service = path.read_text()
        for setting in ("Restart=on-failure", "RestartSec=15", "TimeoutStartSec=", "MemoryMax="):
            assert setting in service, (path.name,setting)

def test_redeploy_preserves_live_state_and_tightens_queued_buyer_rules(tmp_path, monkeypatch):
    from scripts import desk_cli
    from engine import email_verifier, priority_directives
    monkeypatch.setenv("NATIONAL_AUTOPILOT_STATE_DIR", str(tmp_path))
    monkeypatch.setenv("CEO_STATE_DIR", str(tmp_path))
    monkeypatch.setattr(email_verifier, "verify", lambda address: {"verdict":"SAFE_TO_EMAIL"})
    suppressed = set()
    monkeypatch.setattr(desk_cli.auto_negotiator, "_na", lambda: SimpleNamespace(
        file_lock=lambda *_:nullcontext(), load_state=lambda:{},
        suppress_global=lambda state,addresses,**kw:suppressed.update(addresses)))
    deal = {"street":"32 Example St", "state":"MI", "priority":0, "city":"Detroit",
            "stage":"WALKTHROUGH_OPEN", "facts":{"price_floor":60000}}
    key = deal_ledger.upsert(deal["street"], "MI", NOW, stage="UNDER_CONTRACT", facts={"price_floor":57000})
    buyer = {"email":"investor@example.test","phone":"313-555-0198","name":"Investor",
             "signed_assignable_only":True,"max_price":150000}
    with desk_state.edit(deal_ledger.path(), {}) as doc:
        current = doc["deals"][key]
        current["buyers"][buyer["email"]] = {"qualified":True, "terms_sent_id":"<old>"}
        current["actions"] = {"old":{"status":"pending"}}
    priority_directives.registry_path().write_text(json.dumps({"buyers":[{"email":"other@example.test"}]}))
    for _ in range(2):
        desk_cli.seed({"deals":[deal],"buyers":[buyer],"stop":["STOP@example.test"]},NOW)
    result = deal_ledger.doc()["deals"][key]
    assert result["facts"]["price_floor"] == 57000 and result["stage"] == "UNDER_CONTRACT"
    assert result["actions"] == {"old":{"status":"pending"}}
    prior = result["buyers"][buyer["email"]]
    assert prior["terms_sent_id"] == "<old>" and prior["signed_deals_only"] and prior["max_price"] == 150000
    assert not deal_ledger.fits_buyer(result, prior)
    assert len(brain.registry()) == 2 and suppressed == {"stop@example.test"}
