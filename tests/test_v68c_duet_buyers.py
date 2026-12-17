"""v6.8c: the daily "Duet Buyers" sheet import (scripts/import_duet_buyers.py)."""
from __future__ import annotations

import json
from datetime import datetime, timezone

import pytest

import importlib.util
from pathlib import Path

_spec = importlib.util.spec_from_file_location("import_duet_buyers", Path(__file__).resolve().parents[1] / "scripts" / "import_duet_buyers.py")
duet = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(duet)

NOW = datetime(2026, 12, 11, 12, tzinfo=timezone.utc)
CSV = """Name,Company,Email,Phone,City,Price Range,Tag
Pat Example,Example Homes LLC,pat@examplehomes.com,(313) 555-0101,Detroit,$40K-$90K,flipper
Dup Email,Other Co,known@buyer.com,,Columbus OH,,landlord
Dup Phone,,,(614) 555-0199,Columbus,,
No Contact,Nobody Inc,,,Dayton,,
Bad Mail,Bad Co,not-an-email,,Dayton,,
Stopped One,Stop Co,stop@stopco.com,,Memphis,,
New City,NC Co,a@ncco.com,,Toledo OH,under 120k,
"""
REGISTRY = [{"name": "Known", "email": "known@buyer.com", "phone": "", "market": "Columbus, OH"},
            {"name": "Phone", "email": "", "phone": "+16145550199", "market": "Columbus, OH"},
            {"name": "D", "email": "", "phone": "", "market": "Detroit, MI"}]


def _plan():
    return duet.plan(duet.read_rows(CSV), REGISTRY, NOW, suppressed=lambda e, p: e == "stop@stopco.com")


def test_dedupes_skips_and_adds_unverified_in_the_metro():
    new, c = _plan()
    assert c == {"rows": 7, "new": 2, "duplicate": 1, "updated": 1, "no_contact": 2, "bad_email": 1, "stopped": 1,
                 "unknown_market": 1}      # v8.2.3: the known e-mail row brings a new tag (merged, not dropped)
    pat = new[0]
    assert pat["market"] == "Detroit, MI" and pat["email_verdict"] == "" and pat["source"] == "duet_sheet"
    assert pat["phone"] == "+13135550101" and pat["price_min"] == 40000 and pat["max_price"] == 90000
    assert "unverified" in pat["role"]
    assert new[1]["market"] == "Toledo, OH" and new[1]["max_price"] == 120000 and "price_min" not in new[1]


def test_price_ranges():
    assert duet.parse_price_range("$40K - $90K") == (40000, 90000)
    assert duet.parse_price_range("40-90") == (40000, 90000)
    assert duet.parse_price_range("150,000") == (150000, 150000)
    assert duet.parse_price_range("") == (None, None)


def test_apply_appends_under_the_lock_and_never_twice(tmp_path):
    path = tmp_path / "verified_buyers.json"
    path.write_text(json.dumps({"buyers": list(REGISTRY)}))
    new, _ = _plan()
    assert duet.apply(new, path) == 2
    assert duet.apply(new, path) == 0                              # a rerun adds nothing
    assert len(json.loads(path.read_text())["buyers"]) == 5


def test_only_a_google_sheet_link_is_fetched():
    with pytest.raises(ValueError):
        duet.fetch("https://evil.example.com/sheet.csv")
    with pytest.raises(ValueError):
        duet.fetch("http://docs.google.com/spreadsheets/d/x/export?format=csv")


def test_unconfigured_is_a_quiet_no_op(monkeypatch, capsys):
    monkeypatch.delenv("DUET_BUYERS_CSV_URL", raising=False)
    monkeypatch.setattr("core.config.load_dotenv", lambda *a, **k: None, raising=False)
    assert duet.main([]) == 0
    assert "not_configured" in capsys.readouterr().out


def test_stop_list_unreadable_fails_closed(monkeypatch):
    from engine import free_lead_sourcing as fls
    monkeypatch.setattr(fls, "_na", lambda: (_ for _ in ()).throw(OSError("x")))
    assert duet._suppressed("a@b.com", "") is True


def test_the_real_sheet_headers_map():
    rows = duet.read_rows("Date added,Name,Company,Email,Phone,City,Price range,Buyer type,Source,Source link,Notes\n"
                          "12/11,Pat,P Co,p@pco.com,,Detroit,$50K-$90K,flipper,web,https://pco.com/about,\n")
    assert rows[0]["tag"] == "flipper" and rows[0]["source_url"] == "https://pco.com/about" and rows[0]["email"] == "p@pco.com"


def test_separate_state_column_picks_the_metro():
    rows = duet.read_rows("Date added,Name,Company,Email,Phone,City,State,Price range,Tag\n12/11,A,B,a@b.com,,Columbus,OH,$50K-$100K,Hamilton\n")
    new, c = duet.plan(rows, REGISTRY, NOW, suppressed=lambda e, p: False)
    assert c["new"] == 1 and new[0]["market"] == "Columbus, OH" and new[0]["tag"] == "Hamilton"


def test_new_buyers_trigger_the_hunting_deal_blast_in_their_metro(monkeypatch):
    from engine import anthropic_dispo_brain as brain, deal_ledger
    deals = {"h": {"city": "Columbus", "state": "OH", "stage": "UNDER_CONTRACT"}, "x": {"city": "Dayton", "state": "OH", "stage": "INQUIRY"}}
    monkeypatch.setattr(deal_ledger, "doc", lambda: {"deals": deals})
    calls = []
    monkeypatch.setattr(brain, "dispatch_metro_buyer_blast", lambda key, now, accepted=False: calls.append(key) or 3)
    assert duet.pitch_hunting_deals({"Columbus, OH"}, NOW) == 3 and calls == ["h"]
