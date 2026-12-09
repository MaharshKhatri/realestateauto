"""v5.6 item 2: a cold metro teaser carries no ZIP, no exact price (a $25K band), no walkthrough day / time, and the postal
line + human_copy.OPT_OUT_LINE; the operator's own postal footer never trips the property-address guard."""
import re
from datetime import timedelta

import pytest

from engine import anthropic_dispo_brain as brain, human_copy as hc, outreach_policy
from test_v52_autonomous_sms import NOW

POSTAL = "100 Example Ave, Edison, NJ 08817"


@pytest.fixture(autouse=True)
def operator(monkeypatch):
    monkeypatch.setattr(hc, "operator", lambda: {"name": "Maharsh Khatri", "first": "Maharsh", "postal": POSTAL,
                                                 "company": "", "phone": "", "email": ""})


def deal(**extra):
    return {"id": "d1", "street": "751 Sunbury Rd", "state": "OH", "city": "Columbus", "zip": "43219", "beds": 3,
            "baths": "1.5", "facts": {"occupancy": "vacant", "monthly_rent": "1,234", "systems_condition": "new roof"},
            "sms_walkthrough_slot": (NOW + timedelta(days=1)).isoformat(), "walkthrough_slot": (NOW + timedelta(days=1)).isoformat(),
            "agent_email": "agent@example.test", **extra}


@pytest.mark.parametrize("price,band", [(137_000, "$125K-$150K"), (125_000, "$125K-$150K"), (99_999, "$75K-$100K"), (8_000, "$0K-$25K")])
def test_price_band(price, band):
    assert brain.price_band(price) == band


def test_teaser_has_no_zip_exact_price_or_walkthrough_time():
    body = brain._metro_teaser(deal(), 137_000, NOW)
    assert "43219" not in body and "ZIP" not in body
    assert "$137,000" not in body and "137" not in body and "$125K-$150K" in body
    assert not re.search(r"walkthrough (?:Mon|Tues|Wednes|Thurs|Fri|Satur|Sun)day", body)
    assert not re.search(r"\d{1,2}:\d{2}\s*[AP]M", body)
    assert "Sunbury" not in body and "agent@example.test" not in body


def test_cold_teaser_ends_with_postal_line_and_opt_out():
    body = brain._metro_teaser(deal(), 137_000, NOW)
    lines = body.rstrip().splitlines()
    assert lines[-1] == hc.OPT_OUT_LINE
    assert lines[-2] == f"Maharsh Khatri, {POSTAL}"
    assert outreach_policy.cold_error("Cash investor lead in Columbus, OH", body) == ""


def test_postal_footer_is_not_read_as_the_property_address():
    d = deal()
    with pytest.raises(ValueError):
        outreach_policy.anti_circumvention_guard(brain._metro_teaser(d, 137_000, NOW), d)
    outreach_policy.anti_circumvention_guard(brain._metro_teaser(d, 137_000, NOW, footer=False), d)
