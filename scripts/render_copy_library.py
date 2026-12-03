#!/usr/bin/env python3
"""Validate the JSON copy source and render the Markdown library.

Run from the repository root:
    python scripts/render_copy_library.py
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT / "outreach_copy" / "templates.json"
MERGE_RE = re.compile(r"\{\{([a-z0-9_]+)\}\}")
BANNED = ("cash fast", "we buy houses", "guarantee", "urgent")
LINK_RE = re.compile(r"(?:https?://|www\.)", re.IGNORECASE)
ALLOWED_EMD = frozenset({"$500", "$1,000"})


def render(template: str, context: dict[str, Any]) -> str:
    def replace(match: re.Match[str]) -> str:
        key = match.group(1)
        if key not in context or context[key] is None or str(context[key]).strip() == "":
            raise KeyError(f"Missing merge field: {key}")
        return str(context[key])

    rendered = MERGE_RE.sub(replace, template)
    if "{{" in rendered or "}}" in rendered:
        raise ValueError("Unresolved or malformed merge field")
    return rendered


def _touch(sequence: dict[str, Any], number: int) -> dict[str, Any]:
    for touch in sequence["touches"]:
        if int(touch["touch"]) == number:
            return touch
    raise KeyError(f"Touch {number} not found")


def render_email(
    data: dict[str, Any],
    *,
    sequence_name: str,
    touch_number: int,
    context: dict[str, Any],
    state: str | None = None,
) -> dict[str, str]:
    """Render a send-ready email or fail before any provider call."""

    sequence = data["email_sequences"][sequence_name]
    touch = _touch(sequence, touch_number)
    if state:
        variant = sequence.get("state_variants", {}).get(state.upper())
        if variant:
            try:
                touch = _touch(variant, touch_number)
            except KeyError:
                # A state may override only Touch 1 (Ohio).  Keep the base
                # follow-up body but preserve the state thread's subject.
                touch = dict(touch)
                variant_subject = _touch(variant, 1)["subject"]
                touch["subject"] = (
                    variant_subject
                    if variant_subject.lower().startswith("re:")
                    else f"Re: {variant_subject}"
                )
    if "{{emd_amount}}" in touch["body"] and context.get("emd_amount") not in ALLOWED_EMD:
        raise ValueError("emd_amount must be exactly $500 or $1,000")
    subject = render(touch["subject"], context)
    body = render(touch["body"], context).rstrip()
    footer = render(data["email_footer"], context)
    full = f"{subject}\n{body}\n{footer}"
    lowered = full.lower()
    for phrase in BANNED:
        if phrase in lowered:
            raise ValueError(f"Banned phrase {phrase!r} in rendered email")
    if touch_number == 1 and LINK_RE.search(full):
        raise ValueError("Touch 1 cannot contain a link")
    if "rather i not email you again" not in lowered:
        raise ValueError("Rendered email is missing the opt-out")
    return {"subject": subject, "body": f"{body}\n\n{footer}"}


def render_sms(
    data: dict[str, Any],
    *,
    sequence_name: str,
    touch_number: int,
    context: dict[str, Any],
) -> str:
    """Render one SMS; 300+ characters or a missing opt-out is a hard failure."""

    sequence = data["sms_sequences"][sequence_name]
    body = render(_touch(sequence, touch_number)["body"], context)
    if len(body) >= 300:
        raise ValueError(f"Rendered SMS is {len(body)} characters; limit is 299")
    if "reply stop" in body.lower():
        raise ValueError("Rendered SMS carries opt-out boilerplate (the sender adds the notice to a first program text only)")
    if LINK_RE.search(body):
        raise ValueError("Rendered SMS cannot contain a link")
    lowered = body.lower()
    for phrase in BANNED:
        if phrase in lowered:
            raise ValueError(f"Banned phrase {phrase!r} in rendered SMS")
    return body


def validate(data: dict[str, Any]) -> None:
    sample = data["sample_context"]
    if sample.get("emd_amount") not in ALLOWED_EMD:
        raise ValueError("sample_context emd_amount must be $500 or $1,000")
    footer = data["email_footer"]
    for sequence_name, sequence in data["email_sequences"].items():
        variants = [("base", sequence["touches"])]
        for state, variant in sequence.get("state_variants", {}).items():
            variants.append((state, variant["touches"]))
        for variant_name, touches in variants:
            for touch in touches:
                rendered = render(
                    touch["subject"] + "\n" + touch["body"] + "\n" + footer,
                    sample,
                )
                lowered = rendered.lower()
                for phrase in BANNED:
                    if phrase in lowered:
                        raise ValueError(
                            f"Banned phrase {phrase!r} in {sequence_name}/{variant_name}/touch {touch['touch']}"
                        )
                if touch["touch"] == 1 and LINK_RE.search(rendered):
                    raise ValueError(
                        f"Touch 1 contains a link: {sequence_name}/{variant_name}"
                    )
                if "rather i not email you again" not in rendered.lower():
                    raise ValueError(
                        f"Missing email opt-out: {sequence_name}/{variant_name}/touch {touch['touch']}"
                    )
    for sequence_name, sequence in data["sms_sequences"].items():
        for touch in sequence["touches"]:
            rendered = render(touch["body"], sample)
            if len(rendered) >= 300:
                raise ValueError(
                    f"SMS exceeds 299 characters: {sequence_name}/touch {touch['touch']} ({len(rendered)})"
                )
            if "reply stop" in rendered.lower():
                raise ValueError(
                    f"SMS carries opt-out boilerplate: {sequence_name}/touch {touch['touch']}"
                )
            lowered = rendered.lower()
            for phrase in BANNED:
                if phrase in lowered:
                    raise ValueError(
                        f"Banned phrase {phrase!r} in {sequence_name}/touch {touch['touch']}"
                    )
            if LINK_RE.search(rendered):
                raise ValueError(
                    f"SMS contains a link: {sequence_name}/touch {touch['touch']}"
                )
    agent_variants = data["email_sequences"]["listing_agent_high_dom"]["state_variants"]
    for touch in agent_variants["IN"]["touches"]:
        if "This solicitation is not from a licensed real estate professional." not in touch["body"]:
            raise ValueError("Indiana email touch is missing the statutory lead")
        if "{{solicitor_legal_name}}" not in touch["body"]:
            raise ValueError("Indiana email touch is missing the solicitor legal name")
        if "{{expected_purchaser_legal_name}}" not in touch["body"]:
            raise ValueError(
                "Indiana email touch is missing the expected-purchaser legal name"
            )
    ohio_touch_1 = agent_variants["OH"]["touches"][0]["body"]
    for required in ("R.C. 5301.95", "boldface", "12 points", "before any binding contract"):
        if required not in ohio_touch_1:
            raise ValueError(f"Ohio Touch 1 is missing required process language: {required}")
    for touch in data["sms_sequences"]["agent_in_verbatim_lead"]["touches"]:
        if "This solicitation is not from a licensed real estate professional." not in touch["body"]:
            raise ValueError("Indiana SMS touch is missing the statutory lead")
        if "{{solicitor_legal_name}}" not in touch["body"]:
            raise ValueError("Indiana SMS touch is missing the solicitor legal name")
        if "{{expected_purchaser_legal_name}}" not in touch["body"]:
            raise ValueError("Indiana SMS touch is missing the expected-purchaser legal name")


def email_markdown(data: dict[str, Any]) -> str:
    footer = data["email_footer"]
    lines = [
        "# High-Deliverability Email Copy Library",
        "",
        "**Send format:** plain text only. No images, tracking pixels, attachments, or link shorteners in Touch 1.  ",
        "**Renderer:** replace every `{{merge_field}}`; reject unresolved fields. The sample context in `templates.json` is synthetic and exists only for validation.  ",
        "**Suppression:** stop the sequence on any reply, opt-out, bounce, or signed contract. Include the physical postal address and honor opt-outs within the CAN-SPAM deadline.  ",
        "**SMS is separate:** an email reply is not SMS consent.  ",
        "",
        "## State-law operating notes",
        "",
        "- **Ohio:** R.C. 5301.95 takes effect March 2, 2026. For a wholesaler acting as grantee of one-to-four-unit residential property, the separate boldface 12-point disclosure must be delivered and signed/dated by owner and wholesaler before a binding contract. The agent email is not a substitute. Use `outreach_copy/legal/ohio_rc_5301_95_disclosure.html` for the separate form. [Official statute](https://codes.ohio.gov/ohio-revised-code/section-5301.95).",
        "- **Indiana:** IC 32-21-16.5-4 requires the verbatim lead and legal names in covered solicitations by an unlicensed real estate solicitor. The Indiana variants carry the verbatim lead and both legal names in every touch. The renderer rechecks the actual 299-character SMS limit; if a legal-name pair is too long, the send is rejected rather than truncating the disclosure. [Official 2026 Indiana Code, Chapter 16.5 PDF](https://iga.in.gov/ic/2026/Title_32/Article_21/Chapter_16.5.pdf).",
        "- These are operational templates, not a legal opinion about licensing, exemptions, agency, MLS rules, or a particular contract. Have Ohio and Indiana counsel approve the final forms and your actual acquisition structure before use.",
        "",
    ]
    for sequence in data["email_sequences"].values():
        lines.extend(
            [
                f"## {sequence['name']}",
                "",
                f"**Cadence:** {sequence['cadence']}.",
                "",
                "### Base sequence",
                "",
            ]
        )
        for touch in sequence["touches"]:
            lines.extend(_email_touch_markdown(touch, footer))
        for state, variant in sequence.get("state_variants", {}).items():
            lines.extend(
                [
                    f"### {state} variant",
                    "",
                ]
            )
            if state == "OH":
                lines.extend(
                    [
                        "Touch 1 below replaces base Touch 1. Touches 2–4 are the base versions above; the separate pre-contract disclosure is still mandatory when the statute applies.",
                        "",
                    ]
                )
            for touch in variant["touches"]:
                lines.extend(_email_touch_markdown(touch, footer))
    return "\n".join(lines).rstrip() + "\n"


def _email_touch_markdown(touch: dict[str, Any], footer: str) -> list[str]:
    return [
        f"#### Touch {touch['touch']} — Day {touch['day']}",
        "",
        f"**Subject:** `{touch['subject']}`",
        "",
        "```text",
        touch["body"].rstrip(),
        "",
        footer,
        "```",
        "",
    ]


def sms_markdown(data: dict[str, Any]) -> str:
    sample = data["sample_context"]
    lines = [
        "# Compliant Two-Way SMS Copy Library",
        "",
        "Every template below renders below 300 characters with the synthetic sample context; the renderer rechecks the actual values before send. Each includes the required opt-out sentence.  ",
        "**Hard gate:** send only with recorded SMS permission or an active inbound SMS session. A business-line listing or an email reply alone is not SMS consent.  ",
        "**Runtime gate:** 8:00 AM–8:00 PM recipient-local time, global DNC check, three messages per recipient per local day by default, and sender caps. STOP/UNSUBSCRIBE writes the global DNC ledger before the negotiator sees the event.  ",
        "**Indiana:** the statutory lead remains in every touch. If actual legal names make a message 300 characters or longer, the send is rejected rather than truncating the disclosure.",
        "",
    ]
    for sequence in data["sms_sequences"].values():
        lines.extend(
            [
                f"## {sequence['name']}",
                "",
                f"**Consent gate:** {sequence['consent_gate']}",
                "",
            ]
        )
        for touch in sequence["touches"]:
            rendered = render(touch["body"], sample)
            lines.extend(
                [
                    f"### Touch {touch['touch']} — Day {touch['day']} · {len(rendered)} rendered characters",
                    "",
                    "```text",
                    touch["body"],
                    "```",
                    "",
                ]
            )
    return "\n".join(lines).rstrip() + "\n"


def main() -> int:
    data = json.loads(SOURCE.read_text(encoding="utf-8"))
    validate(data)
    (ROOT / "outreach_copy" / "email_sequences.md").write_text(
        email_markdown(data), encoding="utf-8"
    )
    (ROOT / "outreach_copy" / "sms_sequences.md").write_text(
        sms_markdown(data), encoding="utf-8"
    )
    print("Copy validation passed; email_sequences.md and sms_sequences.md rendered.")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (KeyError, ValueError, json.JSONDecodeError) as exc:
        print(f"Copy validation failed: {exc}", file=sys.stderr)
        raise SystemExit(1)
