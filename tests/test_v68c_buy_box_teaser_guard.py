"""v6.8c: a buy-box-only teaser (MI / AL / TX) carries the sign-off's postal line; the property guard must not read OUR address as the
house, or every buy-box-only deal gets no reply teaser and dispatch skips it as buyer_guard (2026-12-10: 8033 4th Ave, 4619 Terrace,
3234 Airline had 0 buyers)."""
from __future__ import annotations

import pytest

from engine import anthropic_dispo_brain as brain
from engine import human_copy as hc
from engine import outreach_policy


def _deal(street="8033 Example Ave", state="AL"):
    return {"street": street, "state": state, "city": "Birmingham", "market": "Birmingham, AL", "agent_email": "agent@example.com"}


def _body():
    op = hc.operator()
    return ("Hi there,\n\nI'm sourcing single-family houses that need work around Birmingham, AL, and I'd like to send the ones that fit "
            "you first. What's your buy box?\n\nThanks,\nMaharsh\nKhatri Acquisitions\n\n"
            f"{op.get('name') or 'Maharsh Khatri'}, {op.get('postal')}\n{hc.OPT_OUT_LINE}")


def test_own_postal_line_is_removed_before_the_guard(monkeypatch):
    monkeypatch.setattr(hc, "operator", lambda: {"name": "Maharsh Khatri", "postal": "25 Example Rd, Iselin, NJ 08830"})
    body = _body()
    with pytest.raises(ValueError):                              # the raw body trips the guard on our own address
        outreach_policy.anti_circumvention_guard(body, _deal())
    assert "25 Example Rd" not in brain.without_own_footer(body)
    assert outreach_policy.anti_circumvention_guard(brain.without_own_footer(body), _deal())


def test_the_property_itself_is_still_caught(monkeypatch):
    monkeypatch.setattr(hc, "operator", lambda: {"name": "Maharsh Khatri", "postal": "25 Example Rd, Iselin, NJ 08830"})
    body = _body().replace("What's your buy box?", "It's 8033 Example Ave. What's your buy box?")
    with pytest.raises(ValueError):
        outreach_policy.anti_circumvention_guard(brain.without_own_footer(body), _deal())
    other = _body().replace("What's your buy box?", "Also 14 Other St nearby.")
    with pytest.raises(ValueError):                              # any other street address is still refused
        outreach_policy.anti_circumvention_guard(brain.without_own_footer(other), _deal())


def test_no_postal_on_file_changes_nothing(monkeypatch):
    monkeypatch.setattr(hc, "operator", lambda: {"name": "Maharsh Khatri", "postal": ""})
    assert brain.without_own_footer("Hi\n12 Main St\nbye") == "Hi\n12 Main St\nbye"


def test_both_callers_use_it():
    import inspect
    from engine import desk_dispatch
    assert "without_own_footer(body)" in inspect.getsource(desk_dispatch)
    assert "without_own_footer(body)" in inspect.getsource(brain.reply_teaser)
