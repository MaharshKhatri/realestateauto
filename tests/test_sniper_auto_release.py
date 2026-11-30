"""scripts/bom_price_drop_sniper.py --auto-release-clean (2026-11-28): after staging, release ONLY the clean, strong openers, at most --limit and never more than the
mailboxes can send, Monday-Friday; everything else stays held with a reason. Offline: Gmail, DNS and the listing provider are fakes; every street, name and address is invented."""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest

from test_national_autopilot import BODY, ET, SN_NOW, SN_Q, lrow, lsn, na, old_send, with_raw   # noqa: F401  (the shared fixtures and builders)

DAY = "20261130"                                                       # SN_NOW is a Monday morning
SAT_NOON = datetime(2026, 11, 28, 12, 0, tzinfo=ET)
SUN_NOON = datetime(2026, 11, 29, 12, 0, tzinfo=ET)
_n = [0]


@pytest.fixture(autouse=True)
def _no_dns(na, monkeypatch):
    monkeypatch.setattr(na.cold_guard, "dead_domain", lambda addr: None)
    # other test modules re-import national_autopilot; bind the sniper to THIS test's module so both read the same tmp queue / hold list in any run order
    monkeypatch.setattr(lsn(), "na", na)
    monkeypatch.setattr(lsn(), "RELEASE_DAYS", (0, 1, 2, 3, 4, 5, 6))      # the shared fixtures run on a Monday clock; the day rule has its own tests below
    monkeypatch.setattr(lsn(), "EXCLUDE_PATH", na.DROPS / "no_release_exclusions.json")     # never the laptop's / VM's real exclusions file


def staged(ls, sig=("BOM",), ratio=0.60, ask=150_000, street=None, email=None, state="OH", **over):
    """One staged opener as the sniper builds it: metrics carry the ratio the rule reads."""
    _n[0] += 1
    street = street or f"{100 + _n[0]} Test Ct"
    email = email or f"agent{_n[0]}@gmail.com"
    row = lrow(street, state=state, email=email, price=ask, _metrics={"ask": ask, "ratio": ratio}, **over)
    return ls.candidate_item(row, list(sig), ls.agent_of(row), ls.sign_off(SN_Q), SN_NOW)


def put(ls, *items, hold=True):
    assert ls.stage_into_queue(list(items), hold=hold) == len(items)


def go(na, ls, *, now=SN_NOW, sent=None, st=None, **kw):
    st = st if st is not None else na.load_state()
    ctx = na.Context.build(st, sent or na.SentIndex(), check_dns=False)
    return ls.auto_release_clean(kw.pop("day", DAY), now=now, st=st, ctx=ctx, **kw)


def held_ids(na):
    return set((na.read_json(na.QUEUE_PATH, {}) or {}).get("hold") or [])


def codes(res):
    return {s["street"]: s["code"] for s in res["stayed"]}


# -- the clean / unclean matrix --------------------------------------------------------------------------------------------------------
def test_a_clean_strong_opener_is_released_by_clearing_exactly_its_hold(na):
    ls = lsn()
    a, b = staged(ls, street="1 Clean Ct"), staged(ls, street="2 Other Ct", ratio=0.99)
    put(ls, a, b)
    res = go(na, ls)
    assert [r["street"] for r in res["released"]] == ["1 Clean Ct"] and codes(res) == {"2 Other Ct": "ratio"}
    assert held_ids(na) == {b["id"]}                                                                       # only the released id left the hold list
    assert not {i["id"]: i for i in na.load_queue()}[a["id"]]["held"]


@pytest.mark.parametrize("desc,code", [
    ("Detroit Land Bank Authority owned. As-is fixer, needs work.", "ownership"),
    ("Government owned property, fixer, as-is.", "ownership"),
    ("City-owned fixer, needs work, as-is.", "ownership"),
    ("Bank owned REO, as-is fixer.", "ownership"),
    ("Lender owned, sold as-is, needs work fixer.", "ownership"),
    ("Short sale, subject to lender approval. As-is fixer.", "ownership"),
    ("Selling a 50% interest in this fixer, as-is.", "ownership"),
    ("Undivided one-half interest, fixer, as-is.", "ownership"),
    ("Tenants in common, fixer, as-is.", "ownership"),
    ("Condo unit, needs work, fixer, as-is.", "ownership"),
    ("HUD home, fixer, as-is.", "ownership"),
])
def test_land_bank_government_lender_short_sale_partial_interest_and_condo_stay_held(na, desc, code):
    ls = lsn()
    it = staged(ls, street="9 Bad Ct", desc=desc)
    put(ls, it)
    res = go(na, ls)
    assert res["released"] == [] and codes(res) == {"9 Bad Ct": code} and it["id"] in held_ids(na)


def test_structured_reo_evidence_and_a_condo_property_type_stay_held_but_short_sale_no_does_not(na):
    ls = lsn()
    reo = staged(ls, street="1 Tag Ct", **with_raw(lrow(), tags=["bank_owned"]) and {"raw": with_raw(lrow(), tags=["bank_owned"])["raw"]})
    condo = staged(ls, street="2 Type Ct")
    condo["sniper"]["property_type"] = "condos"
    no_ss = staged(ls, street="3 Plain Ct", desc="As-is fixer, needs work. Short Sale - No. Cash only.")
    put(ls, reo, condo, no_ss)
    res = go(na, ls)
    assert codes(res) == {"1 Tag Ct": "ownership", "2 Type Ct": "ownership"} and [r["street"] for r in res["released"]] == ["3 Plain Ct"]


@pytest.mark.parametrize("ratio,released", [(0.60, True), (0.70, True), (0.71, False), (1.0, False), (None, False)])
def test_the_ratio_must_be_present_and_at_or_under_070(na, ratio, released):
    ls = lsn()
    it = staged(ls, ratio=ratio)
    put(ls, it)
    res = go(na, ls)
    assert bool(res["released"]) is released and (released or codes(res) == {it["street"]: "ratio"})


@pytest.mark.parametrize("sig,ask,released", [
    (("BOM",), 400_000, True), (("DROP10",), 400_000, True), (("DROP15",), 300_000, True), (("DROP20",), 300_000, True),
    (("STALE",), 99_999, True), (("STALE",), 100_000, False), (("STALE",), 80_000, True), (("STALE",), 250_000, False), ((), 80_000, False), (("LAND",), 80_000, False),
    (("STALE", "BOM"), 250_000, True)])
def test_a_bom_a_10_percent_drop_or_a_stale_listing_under_100k_qualifies_and_nothing_else_does(na, sig, ask, released):
    ls = lsn()
    it = staged(ls, sig=sig, ask=ask)
    put(ls, it)
    res = go(na, ls)
    assert bool(res["released"]) is released and (released or codes(res) == {it["street"]: "signal"})


@pytest.mark.parametrize("make,needle", [
    (lambda ls: staged(ls, email="info@acme.example.com"), "role"),
    (lambda ls: staged(ls, email="agent@brokerage-gone.org", street="5 Stale Ct"), "brokerage"),
])
def test_the_full_presend_gate_decides_role_inboxes_and_stale_brokerage_stay_held(na, make, needle):
    ls = lsn()
    it = make(ls)
    it["audit"]["office"] = {"name": "Acme Realty", "email": "office@acme.example.com"}                  # a custom domain that is not the brokerage's: stale
    put(ls, it)
    res = go(na, ls)
    assert res["released"] == [] and list(codes(res).values())[0].startswith("gate_") and needle in res["stayed"][0]["why"].lower()


def test_gate_refusals_already_written_bounced_and_do_not_contact_stay_held(na):
    ls = lsn()
    written, bounced, dnc, fine = staged(ls, street="1 W Ct", email="w@gmail.com"), staged(ls, street="2 B Ct", email="b@gmail.com"), staged(ls, street="3 D Ct", email="d@gmail.com"), staged(ls, street="4 F Ct")
    by_street = staged(ls, street="6 S Ct", email="s@gmail.com")
    put(ls, written, bounced, dnc, fine, by_street)
    st = na.load_state()
    st["bounced"] = {"b@gmail.com": "x"}
    st["do_not_contact"] = ["d@gmail.com"]
    res = go(na, ls, st=st, sent=na.SentIndex(to={"w@gmail.com"}, subjects=[na.normalize_street("6 S Ct")]))
    assert [r["street"] for r in res["released"]] == ["4 F Ct"] and set(codes(res)) == {"1 W Ct", "2 B Ct", "3 D Ct", "6 S Ct"} and set(codes(res).values()) == {"gate_permanent"}


@pytest.mark.parametrize("state", ["NJ", "MO", "PA", "IL", "OK", "SC", "KY", "CT", "WA"])
def test_a_blocked_state_or_new_jersey_is_never_released_whatever_the_numbers(na, state):
    ls = lsn()
    it = staged(ls, state=state, ratio=0.30)
    put(ls, it)
    res = go(na, ls)
    assert res["released"] == [] and it["id"] in held_ids(na) and codes(res)[it["street"]] in ("nj", "gate_permanent")
    if state == "NJ":
        assert codes(res)[it["street"]] == "nj"


def test_florida_and_kansas_need_attorney_clearance_on_the_item_and_wisconsin_follows_its_deal_counter(na, tmp_path):
    ls = lsn()
    fl, fl_ok = staged(ls, state="FL", street="1 Fl Ct"), staged(ls, state="FL", street="2 Fl Ct")
    fl_ok["attorney_cleared"] = True
    ks = staged(ls, state="KS", street="3 Ks Ct", zip="66101") if False else staged(ls, state="KS", street="3 Ks Ct")
    ks["zip"] = "66101"
    ks["attorney_cleared"] = True
    put(ls, fl, fl_ok, ks)
    res = go(na, ls)
    assert [r["street"] for r in res["released"]] == ["2 Fl Ct", "3 Ks Ct"] and codes(res) == {"1 Fl Ct": "gate_permanent"} and "attorney clearance" in res["stayed"][0]["why"]


def test_wisconsin_is_released_below_its_principal_deal_limit_and_held_at_it(na):
    from engine import wi_deal_counter as wc
    ls = lsn()
    wi = staged(ls, state="WI", street="1 Wi Ct")
    put(ls, wi)
    assert [r["street"] for r in go(na, ls, dry_run=True)["released"]] == ["1 Wi Ct"]
    for n in range(4):
        wc.record(f"deal{n}", when="2026-11-01")
    res = go(na, ls)
    assert res["released"] == [] and codes(res) == {"1 Wi Ct": "gate_permanent"} and "principal-deal limit" in res["stayed"][0]["why"]


def test_hand_only_and_dead_sold_or_under_contract_threads_stay_held(na):
    ls = lsn()
    hand, sold, dead, uc, active, fine = (staged(ls, street=f"{n} Th Ct") for n in range(1, 7))
    hand["hand_only"] = "the operator answers this thread"
    put(ls, hand, sold, dead, uc, active, fine)
    for it, status in ((sold, "sold"), (dead, "dead"), (uc, "under_contract"), (active, "active")):
        na.set_thread_status(it["street"], status)
    res = go(na, ls)
    assert codes(res) == {"1 Th Ct": "hand_only", "2 Th Ct": "thread", "3 Th Ct": "thread", "4 Th Ct": "thread"}
    assert sorted(r["street"] for r in res["released"]) == ["5 Th Ct", "6 Th Ct"]                          # an "active" mark is not a stop


def test_one_opener_per_recipient_address(na):
    ls = lsn()
    a, b = staged(ls, street="1 Dup Ct", email="same@gmail.com", ratio=0.5), staged(ls, street="2 Dup Ct", email="other@gmail.com", ratio=0.6)
    b["to"] = "same@gmail.com"                                                                             # staged in memory only: the queue file would have dropped it
    res = go(na, ls, extra=[a, b], dry_run=True)
    assert [r["street"] for r in res["released"]] == ["1 Dup Ct"] and codes(res) == {"2 Dup Ct": "duplicate_recipient"}


# -- ranking, the limit, the capacity ----------------------------------------------------------------------------------------------------
def test_ranked_by_ratio_ascending_then_bom_before_drop_before_stale(na):
    ls = lsn()
    items = [staged(ls, sig=("STALE",), ratio=0.50, ask=80_000, street="1 Rank Ct"), staged(ls, sig=("DROP15",), ratio=0.50, street="2 Rank Ct"), staged(ls, sig=("BOM",), ratio=0.50, street="3 Rank Ct"),
             staged(ls, sig=("STALE",), ratio=0.30, ask=80_000, street="4 Rank Ct"), staged(ls, sig=("BOM",), ratio=0.70, street="5 Rank Ct")]
    put(ls, *items)
    res = go(na, ls, dry_run=True)
    assert [r["street"] for r in res["released"]] == ["4 Rank Ct", "3 Rank Ct", "2 Rank Ct", "1 Rank Ct", "5 Rank Ct"]


def test_never_more_than_the_limit_and_the_rest_stay_held_with_the_reason(na):
    ls = lsn()
    items = [staged(ls, ratio=round(0.30 + n / 100, 2), street=f"{n + 1} Lim Ct") for n in range(6)]
    put(ls, *items)
    res = go(na, ls, limit=2)
    assert [r["street"] for r in res["released"]] == ["1 Lim Ct", "2 Lim Ct"] and res["counts"] == {"over_limit": 4}
    assert held_ids(na) == {i["id"] for i in items[2:]}


def test_the_default_limit_is_15():
    assert lsn().DEFAULT_RELEASE_LIMIT == 15


def test_never_more_than_the_mailboxes_can_send_after_the_backlog(na):
    ls = lsn()
    (na.DROPS / "SEND_WAVE4_AUDITED.md").write_text("# empty wave\n", encoding="utf-8")                      # no deals but the one we add
    st = na.load_state()
    primary_cap = na.account_cap(na.load_accounts()[0], st, SN_NOW)
    st["sends"] = [old_send(na, to=f"gone{n}@gmail.com", street=f"{n} Gone Rd", sent=SN_NOW - timedelta(hours=3), mid=f"<g{n}@x>") for n in range(primary_cap - 3)]       # 3 slots left
    na.save_state(st)
    waiting = na.finish_item({"id": "W1", "street": "9 Waiting Rd", "state": "OH", "to": "wait@gmail.com", "subject": "9 Waiting Rd", "body": BODY.format(first="Sam", street="9 Waiting Rd"), "ask": 100_000})
    q = na.read_json(na.QUEUE_PATH, {}) or {}
    q["items"] = [waiting]
    na.atomic_write_json(na.QUEUE_PATH, q)                                                                  # one released-but-unsent opener already waiting
    items = [staged(ls, ratio=round(0.30 + n / 100, 2), street=f"{n + 1} Cap Ct") for n in range(5)]
    put(ls, *items)
    res = go(na, ls, st=na.load_state(), limit=25)
    assert res["capacity"] == {"slots": 3, "backlog": 1, "room": 2}
    assert [r["street"] for r in res["released"]] == ["1 Cap Ct", "2 Cap Ct"] and res["counts"] == {"over_capacity": 3}


def test_a_paused_mailbox_or_a_full_day_releases_nothing(na):
    ls = lsn()
    put(ls, staged(ls))
    st = na.load_state()
    na.set_pause(st, "Gmail 5.7.1", SN_NOW, 7, "primary")
    res = go(na, ls, st=st)
    assert res["released"] == [] and res["capacity"]["slots"] == 0 and res["counts"] == {"over_capacity": 1}
    st2 = na.load_state()
    cap = na.account_cap(na.load_accounts()[0], st2, SN_NOW)
    st2["sends"] = [old_send(na, to=f"g{n}@gmail.com", street=f"{n} G Rd", sent=SN_NOW - timedelta(hours=1), mid=f"<h{n}@x>") for n in range(cap)]
    assert go(na, ls, st=st2)["released"] == [] and go(na, ls, st=st2)["capacity"]["room"] == 0


# -- weekdays, dry run, idempotence ------------------------------------------------------------------------------------------------------
def test_openers_are_released_tuesday_to_saturday_only(na, monkeypatch):
    ls = lsn()
    monkeypatch.setattr(ls, "RELEASE_DAYS", na.SNIPER_RELEASE_DAYS)                                          # the real rule
    it = staged(ls)
    put(ls, it)
    for when in (datetime(2026, 11, 30, 9, tzinfo=ET), SUN_NOON):                                            # Monday (the operator's own timer) and Sunday (closed to cold mail)
        res = go(na, ls, now=when)
        assert res["released"] == [] and "Tuesday-Saturday" in res["skipped"] and it["id"] in held_ids(na)
    assert go(na, ls, now=datetime(2026, 11, 30, 9, tzinfo=ET), weekdays_only=False, dry_run=True)["released"]    # the explicit override
    assert go(na, ls, now=SAT_NOON, dry_run=True)["released"]                                                # Saturday is a release day now
    assert [r["street"] for r in go(na, ls, now=datetime(2026, 12, 1, 9, tzinfo=ET))["released"]] == [it["street"]]    # a Tuesday


def test_a_dry_run_writes_nothing_and_judges_openers_not_yet_in_the_queue(na):
    ls = lsn()
    a, b = staged(ls, street="1 Dry Ct"), staged(ls, street="2 Dry Ct", ratio=0.9)
    put(ls, a)
    before = na.QUEUE_PATH.read_bytes()
    res = go(na, ls, dry_run=True, extra=[b])
    assert [r["street"] for r in res["released"]] == ["1 Dry Ct"] and codes(res) == {"2 Dry Ct": "ratio"} and res["dry_run"] is True
    assert na.QUEUE_PATH.read_bytes() == before and a["id"] in held_ids(na)


def test_a_second_run_releases_nothing_new(na):
    ls = lsn()
    put(ls, staged(ls, street="1 Twice Ct"), staged(ls, street="2 Twice Ct", ratio=0.9))
    assert len(go(na, ls)["released"]) == 1
    again = go(na, ls)
    assert again["released"] == [] and codes(again) == {"2 Twice Ct": "ratio"}


def test_another_hold_entry_that_still_covers_the_item_is_reported_not_counted(na):
    ls = lsn()
    it = staged(ls, street="1 Cover Ct", email="cover@gmail.com")
    put(ls, it)
    q = na.read_json(na.QUEUE_PATH, {})
    q["hold"] = list(q["hold"]) + ["cover@gmail.com"]                                                       # an address needle the operator added
    na.atomic_write_json(na.QUEUE_PATH, q)
    res = go(na, ls)
    assert res["released"] == [] and codes(res) == {"1 Cover Ct": "still_held"}


def test_the_report_names_what_was_released_and_why_the_rest_stayed(na, capsys):
    ls = lsn()
    put(ls, staged(ls, street="1 Show Ct"), staged(ls, street="2 Show Ct", ratio=0.95), staged(ls, street="3 Show Ct", desc="Bank owned fixer, as-is."))
    ls.print_release(go(na, ls))
    out = capsys.readouterr().out
    assert "1 released of 3 held candidates" in out and "1 Show Ct" in out and "ratio 1" in out and "ownership 1" in out and "2 Show Ct | ratio" in out
    ls.print_release(go(na, ls, now=SUN_NOON, weekdays_only=True) if False else {"skipped": "openers are released Tuesday-Saturday only", "dry_run": False})
    assert "Tuesday-Saturday" in capsys.readouterr().out


# -- the CLI and the daemon ----------------------------------------------------------------------------------------------------------------
def test_the_control_switch_writes_the_sniper_control_file_and_ships_off(na, capsys):
    ls = lsn()
    assert na.sniper_settings().get("auto_release_clean") is not True                                       # off until the operator says yes
    assert ls.main(["--auto-release-clean", "status"]) == 0 and "auto-release-clean: off" in capsys.readouterr().out
    assert ls.main(["--auto-release-clean", "on", "--limit", "20"]) == 0 and na.sniper_settings()["auto_release_clean"] is True and na.sniper_settings()["auto_release_limit"] == 20
    assert ls.main(["--daily", "on"]) == 0 and na.sniper_settings()["auto_release_clean"] is True            # --daily keeps the other keys
    assert ls.main(["--auto-release-clean", "off"]) == 0 and na.sniper_settings()["auto_release_clean"] is False and na.sniper_settings()["daily"] is True
    assert "off" in capsys.readouterr().out


def test_the_cli_refuses_the_unconditional_and_the_clean_release_together(na, capsys):
    assert lsn().main(["--auto-release-clean", "--auto-release", "5", "--from-file", "x.json"]) == 2 and "not both" in capsys.readouterr().out


def test_the_shipped_control_file_is_never_turned_on_by_the_code(na):
    assert "auto_release_clean" not in json.dumps(na.sniper_settings())


def test_the_daemon_passes_the_clean_flags_only_when_on_only_tuesday_to_saturday_and_never_more_than_15(na, monkeypatch):
    started = []
    monkeypatch.setattr(na.subprocess, "Popen", lambda cmd, **kw: started.append(cmd))
    at = lambda day, h=7: datetime(2026, 11, day, h, tzinfo=ET)                                              # noqa: E731  (30 = Monday)
    assert lsn().main(["--daily", "on"]) == 0
    assert na.tick_sniper(at(30), na.load_state()) == "started" and started[-1][2:] == ["--pull", "--stage-queue"]            # on = daily only: no release flag by default
    assert lsn().main(["--auto-release-clean", "on"]) == 0
    assert na.tick_sniper(at(30, 8), na.load_state()) is None                                                  # once a day: already ran Monday
    assert na.tick_sniper(datetime(2026, 12, 1, 7, tzinfo=ET), na.load_state()) == "started"                   # Tuesday
    assert started[-1][2:] == ["--pull", "--stage-queue", "--auto-release-clean", "--limit", "15"]            # the default is 15 a day
    assert na.tick_sniper(datetime(2026, 12, 5, 7, tzinfo=ET), na.load_state()) == "started"                   # Saturday: released too
    assert started[-1][2:] == ["--pull", "--stage-queue", "--auto-release-clean", "--limit", "15"]
    assert na.tick_sniper(datetime(2026, 12, 6, 7, tzinfo=ET), na.load_state()) == "started" and started[-1][2:] == ["--pull", "--stage-queue"]     # Sunday: staging only
    assert na.tick_sniper(datetime(2026, 12, 7, 7, tzinfo=ET), na.load_state()) == "started" and started[-1][2:] == ["--pull", "--stage-queue"]     # Monday: the operator's own list
    assert lsn().main(["--auto-release-clean", "on", "--limit", "10"]) == 0
    assert na.tick_sniper(datetime(2026, 12, 9, 7, tzinfo=ET), na.load_state()) == "started" and started[-1][-2:] == ["--limit", "10"]
    assert lsn().main(["--auto-release-clean", "on", "--limit", "40"]) == 0
    assert na.tick_sniper(datetime(2026, 12, 10, 7, tzinfo=ET), na.load_state()) == "started" and started[-1][-2:] == ["--limit", "15"]     # the daemon never releases more than 15 a day
    assert lsn().main(["--auto-release-clean", "off"]) == 0
    assert na.tick_sniper(datetime(2026, 12, 11, 7, tzinfo=ET), na.load_state()) == "started" and "--auto-release-clean" not in started[-1]
    assert na.SNIPER_AT == (6, 30) and na.MAX_AUTO_RELEASE == 15 and na.SNIPER_RELEASE_DAYS == (1, 2, 3, 4, 5)


def test_the_clean_release_replaces_the_unconditional_one_when_both_are_set(na, monkeypatch):
    started = []
    monkeypatch.setattr(na.subprocess, "Popen", lambda cmd, **kw: started.append(cmd))
    assert lsn().main(["--daily", "on", "--auto-release", "12"]) == 0 and lsn().main(["--auto-release-clean", "on"]) == 0
    assert na.tick_sniper(datetime(2026, 12, 1, 7, tzinfo=ET), na.load_state()) == "started"
    assert "--auto-release" not in started[-1] and "--auto-release-clean" in started[-1]
    assert na.tick_sniper(datetime(2026, 12, 5, 7, tzinfo=ET), na.load_state()) == "started"                   # a Saturday with both set: the clean release, never the unconditional one
    assert "--auto-release" not in started[-1] and "--auto-release-clean" in started[-1]
    assert na.tick_sniper(datetime(2026, 12, 6, 7, tzinfo=ET), na.load_state()) == "started"                   # a Sunday with both set: staging only
    assert started[-1][2:] == ["--pull", "--stage-queue"]


def test_end_to_end_pull_stage_and_release_one_clean_opener(na, monkeypatch, tmp_path, capsys):
    ls = lsn()
    iso = lambda dt: dt.strftime("%Y-%m-%dT%H:%M:%SZ")                                                       # noqa: E731

    class Fixed(datetime):
        @classmethod
        def now(cls, tz=None):
            return SN_NOW.astimezone(tz) if tz else SN_NOW.replace(tzinfo=None)

    monkeypatch.setattr(ls, "datetime", Fixed)
    monkeypatch.setattr(ls, "SNIPER_DIR", tmp_path / "sn")
    monkeypatch.setattr(ls, "SEEN_PATH", tmp_path / "sn" / "seen.json")
    monkeypatch.setattr(ls, "LAST_RUN_PATH", tmp_path / "sn" / "last.json")
    monkeypatch.setattr(na, "sent_index_for", lambda a, n: na.SentIndex())
    base = [lrow(f"{n} Base Ct", email=f"b{n}@gmail.com", sqft=1000, price=150_000) for n in range(1, 7)]
    cheap = with_raw(lrow("7 Cheap Ct", email="cheap@gmail.com", sqft=1000, price=60_000), pending_date=iso(SN_NOW - timedelta(days=5)), last_status_change_date=iso(SN_NOW - timedelta(hours=20)))
    pricey = with_raw(lrow("8 Pricey Ct", email="pricey@gmail.com", sqft=1000, price=140_000), pending_date=iso(SN_NOW - timedelta(days=5)), last_status_change_date=iso(SN_NOW - timedelta(hours=20)))
    rows = tmp_path / "rows.json"
    rows.write_text(json.dumps(base + [cheap, pricey]), encoding="utf-8")
    targets = tmp_path / "t.yaml"
    targets.write_text("targets:\n  - {label: Columbus, location: 'Columbus, OH', state: OH}\n", encoding="utf-8")
    assert ls.main(["--from-file", str(rows), "--targets", str(targets), "--stage-queue", "--auto-release-clean", "--dry-run"]) == 0
    assert not na.QUEUE_PATH.exists() and "(DRY RUN, nothing written)" in capsys.readouterr().out
    assert ls.main(["--from-file", str(rows), "--targets", str(targets), "--stage-queue", "--auto-release-clean", "--limit", "5"]) == 0
    out = capsys.readouterr().out
    q = na.read_json(na.QUEUE_PATH, {})
    held = set(q["hold"])
    sn = {i["street"]: i["id"] for i in q["items"]}
    assert set(sn) == {"7 Cheap Ct", "8 Pricey Ct"} and sn["7 Cheap Ct"] not in held and sn["8 Pricey Ct"] in held
    assert '"released_clean": 1' in out and "7 Cheap Ct" in out and "8 Pricey Ct | ratio" in out
    assert ls.main(["--from-file", str(rows), "--targets", str(targets), "--stage-queue", "--auto-release-clean"]) == 0          # a second run: nothing new
    assert '"released_clean": 0' in capsys.readouterr().out


# -- 2026-11-29: occupancy, status, killed records, the exclusion list ---------------------------------------------------------------------
def with_details(item, *lines):
    item["audit"]["raw"].setdefault("details", []).append({"category": "x", "text": list(lines)})
    return item


@pytest.mark.parametrize("line,hit", [("Occupant Type: Tenant", True), ("Occupant Type: Owner", False), ("Occupant Type: Vacant", False), ("Possession: Subject to tenant rights", True),
                                      ("Showing Instructions: Call agent, lockbox on door", False), ("Possession: At Close", False)])
def test_occupancy_reads_the_structured_fields(line, hit):
    it = with_details({"audit": {"raw": {"description": {"text": "A solid house."}}}}, line)
    assert bool(lsn().occupancy_problem(it)) is hit


@pytest.mark.parametrize("text,hit", [("Tenant occupied, month to month.", True), ("Currently occupied, 24 hour notice.", True), ("Section 8 tenants in place.", True), ("Lease runs to June.", True),
                                      ("No showings until further notice.", True), ("Please do not disturb the occupants.", True), ("Do not disturb the tenant.", True),
                                      ("Great for an owner-occupant or an investor.", False), ("Investor or Owner Occupied opportunity!", False), ("Vacant and unoccupied, easy access.", False),
                                      ("The house is not occupied.", False), ("Fixer upper, cash only, as-is.", False),
                                      ("Currently occupied by the owner, 48 hours notice.", False), ("Seller occupied, flexible closing.", False), ("Currently occupied, call first.", True)])
def test_occupancy_reads_remarks_but_not_owner_occupant_marketing(text, hit):
    assert bool(lsn().occupancy_problem({"audit": {"raw": {"description": {"text": text}}}})) is hit


def test_status_and_record_filters():
    ls = lsn()
    assert ls.status_problem({"audit": {"raw": {"flags": {"is_pending": True}}}}) and ls.status_problem({"audit": {"raw": {"mls_status": "Active Under Contract"}}})
    assert ls.status_problem({"audit": {"raw": {"status": "for_sale", "mls_status": "Active"}}}) is None
    for state in ("dead_retail", "demo_kill", "no_deal", "under_contract", "off_market"):
        assert ls.record_problem({"record_state": state})
    assert ls.record_problem({"operator_state": "under_contract"}) and ls.record_problem({"record_state": "underwritten"}) is None and ls.record_problem({}) is None


def test_exclusions_come_from_a_data_file_by_street_or_agent(tmp_path):
    ls = lsn()
    p = tmp_path / "x.json"
    p.write_text(json.dumps({"streets": ["9 test st"], "agents": ["a@b.com", "@blocked.example"]}))
    ex = ls.release_exclusions(p)
    assert ls.exclusion_problem({"street_key": "9 test st", "to": "z@y.com"}, ex) and ls.exclusion_problem({"street_key": "1 q st", "to": "A@B.com"}, ex)
    assert ls.exclusion_problem({"street_key": "1 q st", "to": "who@blocked.example"}, ex) and ls.exclusion_problem({"street_key": "1 q st", "to": "ok@y.com"}, ex) is None
    assert ls.release_exclusions(tmp_path / "missing.json") == {"streets": [], "agents": []}


def test_the_clean_release_keeps_occupied_pending_killed_and_excluded_openers_held_and_releases_the_clean_one(na):
    ls = lsn()
    clean = staged(ls, street="1 Vacant Ct")
    tenant = with_details(staged(ls, street="2 Tenant Ct"), "Occupant Type: Tenant")
    s8 = staged(ls, street="3 Eight Ct", desc="Fixer. Section 8 tenant in place.")
    noshow = staged(ls, street="4 Quiet Ct", desc="Fixer. No showings.")
    pending = staged(ls, street="5 Pend Ct")
    pending["audit"]["raw"]["flags"] = {"is_pending": True}
    killed = staged(ls, street="6 Dead Ct")
    killed["record_state"] = "dead_retail"
    barred = staged(ls, street="7 Barred Ct", email="barred@gmail.com")
    put(ls, clean, tenant, s8, noshow, pending, killed, barred)
    res = go(na, ls, exclusions={"streets": [], "agents": ["barred@gmail.com"]})
    assert [r["street"] for r in res["released"]] == ["1 Vacant Ct"]
    assert codes(res) == {"2 Tenant Ct": "occupied", "3 Eight Ct": "occupied", "4 Quiet Ct": "occupied", "5 Pend Ct": "status", "6 Dead Ct": "record", "7 Barred Ct": "excluded"}
    assert held_ids(na) == {i["id"] for i in (tenant, s8, noshow, pending, killed, barred)}


# -- 2026-11-29 (2): owner-occupied is allowed; REO flag; Michigan 2-4 units; unworkable underwriting ---------------------------------------
def test_an_owner_occupied_house_is_released_and_a_tenant_one_is_not(na):
    ls = lsn()
    owner = with_details(staged(ls, street="1 Owner Ct"), "Occupant Type: Owner")
    tenant = with_details(staged(ls, street="2 Tenant Ct"), "Occupant Type: Tenant")
    put(ls, owner, tenant)
    res = go(na, ls, exclusions={"streets": [], "agents": []})
    assert [r["street"] for r in res["released"]] == ["1 Owner Ct"] and codes(res) == {"2 Tenant Ct": "occupied"}


@pytest.mark.parametrize("ptype,desc,hit", [("multi_family", "Fixer.", True), ("duplex_triplex", "Fixer.", True), ("single_family", "Great duplex for an investor.", True),
                                            ("single_family", "A 3 unit building, as-is.", True), ("single_family", "Two-family brick, needs work.", True),
                                            ("single_family", "Fixer bungalow, cash only.", False), ("single_family", "Duplex-style windows are new.", True)])
def test_a_michigan_2_to_4_unit_is_never_auto_released(ptype, desc, hit):
    it = {"state": "MI", "sniper": {"property_type": ptype}, "audit": {"raw": {"description": {"text": desc}}}}
    assert bool(lsn().multi_unit_problem(it)) is hit
    assert lsn().multi_unit_problem({**it, "state": "OH"}) is None                                      # the +27.5% Detroit comp bias is a Michigan fact
    assert lsn().multi_unit_problem({"state": "MI", "unit_branch": "multi", "audit": {"raw": {}}})


@pytest.mark.parametrize("bm,ask,hit", [(9_000, 18_500, True), (14_999, 20_000, True), (15_000, 20_000, False), (37_000, 39_000, False), (25_000, 60_000, True),
                                        (32_000, 65_000, True), (33_000, 60_000, False), (None, 50_000, False), (0, 50_000, True), (45_000, 80_000, False), (43_999, 80_000, True)])
def test_an_underwritten_deal_with_a_tiny_buyer_max_is_unworkable_and_an_unpriced_one_has_no_verdict(bm, ask, hit):
    it = {"ask": ask} | ({"buyer_max": bm} if bm is not None else {})
    assert bool(lsn().underwater_problem(it)) is hit


def test_an_unverified_arv_alone_is_not_a_reason_to_hold(na):
    ls = lsn()
    gem = staged(ls, street="3 Gem Ct", ask=39_000)
    gem.update({"arv": 98_000, "arv_verified": False, "buyer_max": 37_000, "record_state": "underwritten"})            # ARV about 2.5x the ask: the gate says unverified, the deal is real
    put(ls, gem)
    assert [r["street"] for r in go(na, ls, exclusions={"streets": [], "agents": []})["released"]] == ["3 Gem Ct"]


def test_the_operators_reo_flag_a_duplex_and_an_underwater_deal_stay_held_with_their_own_codes(na):
    ls = lsn()
    clean = staged(ls, street="1 Fine Ct", ask=50_000)
    clean.update({"buyer_max": 45_000, "record_state": "underwritten"})
    reo = staged(ls, street="2 Reo Ct")
    reo["reo_manual_dc"] = True
    duplex = staged(ls, street="3 Plex Ct", state="MI")
    duplex["sniper"]["property_type"] = "multi_family"
    under = staged(ls, street="4 Deep Ct", ask=18_500)
    under.update({"buyer_max": 9_000, "record_state": "underwritten"})
    put(ls, clean, reo, duplex, under)
    res = go(na, ls, exclusions={"streets": [], "agents": []})
    assert [r["street"] for r in res["released"]] == ["1 Fine Ct"]
    assert codes(res) == {"2 Reo Ct": "record", "3 Plex Ct": "multi_unit", "4 Deep Ct": "underwater"}
    assert "reo_manual_dc" in next(x["why"] for x in res["stayed"] if x["street"] == "2 Reo Ct")


@pytest.mark.parametrize("line,hit", [("Short Sale: Standard", False), ("Short Sale: No", False), ("Short Sale - None", False), ("Short Sale: N/A", False), ("Short Sale: ThirdPartyApproval", True),
                                      ("Short Sale: Yes", True), ("Special Listing Conditions: Short Sale", True), ("Bank owned REO, as-is", True), ("Not a short sale. Fixer.", False)])
def test_short_sale_standard_is_an_ordinary_sale_but_a_real_short_sale_is_still_held(line, hit):
    it = {"audit": {"raw": {"description": {"text": "A fixer."}, "details": [{"text": [line]}]}}, "sniper": {}}
    assert bool(lsn().ownership_problem(it)) is hit


def test_a_duplex_the_underwriter_found_in_the_assessor_data_is_held_even_when_the_listing_says_single_family_and_no_unit_branch_was_set():
    it = {"state": "MI", "sniper": {"property_type": "single_family"}, "audit": {"raw": {"description": {"text": "Fixer."}}}, "record_state": "needs_comps",
          "uw_notes": "2-4 unit house: only 2 valid 2-4 unit comps within 1.5 mi (need 6); never auto-priced"}
    assert "underwriter" in lsn().multi_unit_problem(it)
    assert lsn().multi_unit_problem({**it, "uw_notes": "medium scope (model medium), confidence low"}) is None
    assert lsn().multi_unit_problem({**it, "state": "OH"}) is None


# -- Ohio point-of-sale suburbs (operator 2026-11-29): never auto-released; Cleveland proper and Columbus stay open --------------------------------------------------------
@pytest.mark.parametrize("city,zip5,hit", [("East Cleveland", "44112", True), ("Cleveland Heights", "44118", True), ("Shaker Heights", "44120", True), ("Euclid", "44123", True),
                                           ("Garfield Heights", "44125", True), ("Maple Heights", "44137", True), ("Bedford", "44146", True), ("University Heights", "44118", True),
                                           ("South Euclid", "44121", True), ("  cleveland   HEIGHTS ", "44106", True), ("Cleveland", "44112", True),
                                           ("Cleveland", "44108", False), ("Cleveland", "44105", False), ("Columbus", "43205", False), ("Euclid Beach", "44110", False),
                                           ("Bedford Heights", "44146", False), ("Euclid", None, True), ("", "", False)])
def test_ohio_point_of_sale_suburbs_are_blocked_by_exact_city_or_the_east_cleveland_zip(city, zip5, hit):
    it = {"state": "OH", "city": city, "zip": zip5}
    assert bool(lsn().oh_pos_suburb_problem(it)) is hit


def test_the_pos_block_is_ohio_only_and_the_operators_list_is_exactly_this():
    ls = lsn()
    assert ls.oh_pos_suburb_problem({"state": "MI", "city": "Euclid", "zip": "44112"}) is None
    assert ls.oh_pos_suburb_problem({"state": "TX", "city": "Shaker Heights"}) is None
    assert set(ls.OH_POS_SUBURB_BLOCK["cities"]) == {"east cleveland", "cleveland heights", "shaker heights", "euclid", "garfield heights", "maple heights", "bedford",
                                                      "university heights", "south euclid"}
    assert ls.OH_POS_SUBURB_BLOCK["zips"] == ("44112",) and ls.POS_REASON == "oh_pos_suburb"


def test_a_clean_ohio_opener_in_a_pos_suburb_stays_held_with_its_own_code_while_cleveland_and_columbus_release(na):
    ls = lsn()
    cle = staged(ls, street="1 Lake Ct", city="Cleveland", zip="44108")
    col = staged(ls, street="2 Short Ct", city="Columbus", zip="43205")
    ech = staged(ls, street="3 Heights Ct", city="Cleveland Heights", zip="44118")
    east = staged(ls, street="4 Elm Ct", city="Cleveland", zip="44112")                  # a Cleveland-mailed listing in the East Cleveland ZIP
    put(ls, cle, col, ech, east)
    res = go(na, ls, exclusions={"streets": [], "agents": []})
    assert sorted(r["street"] for r in res["released"]) == ["1 Lake Ct", "2 Short Ct"]
    assert codes(res) == {"3 Heights Ct": "oh_pos_suburb", "4 Elm Ct": "oh_pos_suburb"}
    assert res["counts"] == {"oh_pos_suburb": 2}
    assert "point-of-sale" in next(x["why"] for x in res["stayed"] if x["street"] == "3 Heights Ct")
    still = held_ids(na)
    assert any("heights-ct" in i for i in still) and any("elm-ct" in i for i in still)            # still on the hold list: nothing but a hand release can send them
