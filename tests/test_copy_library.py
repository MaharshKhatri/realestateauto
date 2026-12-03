import json
from pathlib import Path

from engine.call_scripts import script_word_counts
from scripts.render_copy_library import validate


def test_copy_library_passes_spam_link_length_and_state_disclosure_rules():
    data = json.loads(Path("outreach_copy/templates.json").read_text(encoding="utf-8"))
    validate(data)
    assert set(data["email_sequences"]) == {
        "listing_agent_high_dom",
        "reverse_wholesale_flip_agents",
        "repeat_cash_buyer_llc",
    }
    assert len(data["email_sequences"]["listing_agent_high_dom"]["touches"]) == 4
    assert len(data["email_sequences"]["reverse_wholesale_flip_agents"]["touches"]) == 3
    assert len(data["email_sequences"]["repeat_cash_buyer_llc"]["touches"]) == 3
    for sequence in data["sms_sequences"].values():
        assert len(sequence["touches"]) == 3


def test_runtime_main_scripts_fit_the_90_second_budget():
    counts = script_word_counts()
    assert set(counts) == {
        "competing_offer_fast_close",
        "agent_qualification_structure",
        "repair_anchored_counter",
        "dispo_buyer_lock",
        "title_double_close",
    }
    # 150 wpm = 2.5 words/second. 180 words leaves 18 seconds for the
    # Indiana disclosure and one short objection branch.
    assert max(counts.values()) <= 180


def test_runtime_renderers_enforce_actual_context_length_and_emd():
    from scripts.render_copy_library import render_email, render_sms

    data = json.loads(Path("outreach_copy/templates.json").read_text(encoding="utf-8"))
    context = dict(data["sample_context"])
    email = render_email(
        data,
        sequence_name="listing_agent_high_dom",
        touch_number=1,
        context=context,
        state="IN",
    )
    assert "This solicitation is not from a licensed real estate professional." in email["body"]
    sms = render_sms(
        data,
        sequence_name="agent_in_verbatim_lead",
        touch_number=1,
        context=context,
    )
    assert len(sms) < 300
    bad_context = dict(context)
    bad_context["solicitor_legal_name"] = "A Very Long Legal Name " * 20
    try:
        render_sms(
            data,
            sequence_name="agent_in_verbatim_lead",
            touch_number=1,
            context=bad_context,
        )
    except ValueError as exc:
        assert "299" in str(exc)
    else:
        raise AssertionError("Long Indiana disclosure should have been rejected")
    bad_emd = dict(context)
    bad_emd["emd_amount"] = "$2,500"
    try:
        render_email(
            data,
            sequence_name="listing_agent_high_dom",
            touch_number=1,
            context=bad_emd,
        )
    except ValueError as exc:
        assert "emd_amount" in str(exc)
    else:
        raise AssertionError("Out-of-range EMD should have been rejected")


def test_ohio_followup_keeps_base_body_and_state_thread_subject():
    from scripts.render_copy_library import render_email

    data = json.loads(Path("outreach_copy/templates.json").read_text(encoding="utf-8"))
    context = dict(data["sample_context"])
    touch = render_email(
        data,
        sequence_name="listing_agent_high_dom",
        touch_number=4,
        context=context,
        state="OH",
    )
    assert touch["subject"] == "Re: {{property_address}}: Ohio terms and four facts".replace(
        "{{property_address}}", context["property_address"]
    )
    assert "coming-soon or pocket listing" in touch["body"]


def test_main_path_plus_longest_objection_and_indiana_lead_fit_90_seconds():
    from engine.call_scripts import _TEMPLATES

    indiana_lead = (
        "This solicitation is not from a licensed real estate professional. "
        "I am Northline Residential Partners LLC, and the expected purchaser "
        "is Northline Residential Partners LLC."
    )
    for key, template in _TEMPLATES.items():
        main, *branches = template.split("Objection —")
        longest = max(branches, key=lambda branch: len(branch.split()))
        words = len(f"{indiana_lead} {main} Objection — {longest}".split())
        assert words <= 225, (key, words)


def test_renderer_rejects_malformed_merge_fields():
    from scripts.render_copy_library import render

    try:
        render("Hello {{first-name}}", {"first-name": "not-valid"})
    except ValueError as exc:
        assert "merge field" in str(exc)
    else:
        raise AssertionError("Malformed merge field should have been rejected")
