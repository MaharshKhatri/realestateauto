"""2026-12-11: the Duet Sellers sheet becomes a research pack (probate left out, ZIP from the link)."""
from __future__ import annotations

import importlib
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
ds = importlib.import_module("import_duet_sellers")

CSV = """Date,Address,City,State,List price,Days on market,Agent name,Agent phone,Agent email,Link,Notes
2026-12-11,1265 Seymour Ave,Columbus,OH,154900,103,Adam Woodring,615-931-2491,adam@example.com,https://www.redfin.com/OH/Columbus/1265-Seymour-Ave-43206/home/1,"103 DOM, 4 price cuts; 4bd/2ba"
2026-12-11,7777 W Outer Dr,Detroit,MI,40000,224,LaTrina Spencer,(313) 575-7987,,https://www.homes.com/property/7777-w-outer-dr-detroit-mi/x/,"needs TLC, probate sale; 4bd/1ba"
2026-12-11,13943 Heyden St,Detroit,MI,20000,116,LaKeita Mitchell,(313) 414-0459,,https://www.homes.com/property/13943-heyden-st/x/,rehab project
"""


def test_rows_become_a_pack_without_probate_and_with_zips():
    rows = ds.read_rows(CSV)
    md, counts = ds.pack_markdown(rows, geocode=lambda a: {"matched_address": "13943 HEYDEN ST, DETROIT, MI, 48223"})
    assert counts == {"rows": 3, "probate": 1, "no_zip": 0, "pack_rows": 2}
    assert "| 1265 Seymour Ave | Columbus, OH | 43206 | $154,900 | 103 | 4 | 4/2 |" in md
    assert "48223" in md and "Outer" not in md


def test_a_row_with_no_zip_anywhere_is_left_out():
    rows = ds.read_rows(CSV)[2:]
    _md, counts = ds.pack_markdown(rows, geocode=None)
    assert counts["no_zip"] == 1 and counts["pack_rows"] == 0


def test_supply_alarm_names_short_buyer_metros(monkeypatch):
    from datetime import datetime
    from zoneinfo import ZoneInfo
    from engine import buyer_targets, desk_alerts, supply
    sent = []
    monkeypatch.setattr(buyer_targets, "priority_metros", lambda now: [{"metro": "Akron", "have": 3}])
    monkeypatch.setattr(desk_alerts, "emit", lambda kind, title, body: sent.append((kind, title, body)) or True)
    now = datetime(2026, 12, 11, 14, tzinfo=ZoneInfo("America/New_York"))
    assert supply.alarm(supply.summary(2000, 300), now)                   # supply fine, a metro short of buyers
    assert "Akron: 3 buyers" in sent[0][2] and "Fresh" not in sent[0][2]
    assert supply.summary(800, 300)["low"]                                # 2.7 days < the 3-day alarm
