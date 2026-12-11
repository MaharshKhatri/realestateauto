"""v6.0 item 5 + v6.1 items 1, 3 and 7: the block at the top of every digest.

    BUYERS FIRST     deals without a confirmed buyer, buyers per metro against target, inspection days left (engine/buyer_targets)
    MAILBOXES        each mailbox's sends in the rolling 24 hours against its own cap (scripts/national_autopilot.capacity_lines)
    TEXTS            the day's Telnyx failure codes (engine/sms_transport.failure_codes) and v6.5's number pool (pool_lines)
    CALLS YOU OWE    every open call request with a one-line script and the deal's numbers (engine/calls_owed)
    UNANSWERED       v6.2: replies waiting 45+ minutes with no answer (engine/unanswered, refreshed every 10 minutes)
    AI BUDGET        v6.2: today's spend by group and the headroom left for replies (engine/anthropic_client.budget_lines)
    AI SPEND         v6.4: today vs the paced cap, the billing cycle, replies by source, top jobs, providers, days of credit left (engine/ai_spend)

Each part fails on its own: a section that can't be read prints one "unreadable" line and the digest still goes. The digests are self-mail
to the operator's own inbox only, so streets and phone numbers may appear here (never in a public log).
"""
from __future__ import annotations

import logging
from datetime import datetime
from typing import Any, Callable

LOGGER = logging.getLogger(__name__)
ENABLED = True                     # tests that pin an exact digest body turn it off (conftest)


def _buyers(now: datetime) -> list[str]:
    from engine import buyer_shortlist, buyer_targets
    lines = buyer_targets.digest_header(now).splitlines()
    try:                                                             # v6.5: per active deal: shortlist, contacted, replied, hours since acceptance
        return lines + buyer_shortlist.digest_lines(now)
    except Exception:                                                # noqa: BLE001
        LOGGER.warning("buyer shortlist lines failed", exc_info=True)
        return lines + ["Buyer shortlists: unreadable right now"]


def _mailboxes(now: datetime) -> list[str]:
    from engine import auto_negotiator
    na = auto_negotiator._na()
    return ["=== MAILBOXES ==="] + na.capacity_lines(na.load_state(), now)


def _texts(now: datetime) -> list[str]:
    from engine import sms_transport
    codes = sms_transport.failure_codes(now)
    if not codes:
        head = ["=== TEXTS === no failed or rejected texts in 24 h"]
    else:
        strikes = sum(n for c, n in codes.items() if c in sms_transport.CARRIER_REJECT)
        head = ["=== TEXTS === failure codes in 24 h: " + ", ".join(f"{c} x{n}" for c, n in sorted(codes.items()))
                + f" (carrier strikes {strikes})"]
    try:                                                             # v6.5: the number pool, last 4 digits only
        return head + sms_transport.pool_lines(now)
    except Exception:                                                # noqa: BLE001
        LOGGER.warning("text pool lines failed", exc_info=True)
        return head + ["TEXT NUMBERS: unreadable right now"]


def _calls(now: datetime) -> list[str]:
    from engine import calls_owed
    rows = calls_owed.digest_lines(now)
    return ["=== " + rows[0] + " ==="] + rows[1:] if rows else ["=== CALLS YOU OWE === none"]


def _budget(now: datetime) -> list[str]:
    from engine import anthropic_client
    rows = anthropic_client.budget_lines(now)
    return ["=== " + rows[0] + " ==="] + rows[1:]


def _spend(now: datetime) -> list[str]:
    from engine import ai_spend                                      # v6.4: today vs the paced cap, the cycle, replies by source, providers
    rows = ai_spend.lines(now)
    return ["=== " + rows[0] + " ==="] + rows[1:]


def _unanswered(now: datetime) -> list[str]:
    from engine import unanswered
    rows = unanswered.digest_lines(now)
    out = ["=== " + rows[0] + " ==="] + rows[1:]
    try:
        from engine import redraft                                   # v6.8: how many replies nobody answered automatically (24 h)
        out.append(redraft.stuck_line(now))
    except Exception:                                                # noqa: BLE001
        LOGGER.debug("stuck line unavailable", exc_info=True)
    return out


def _supply(now: datetime) -> list[str]:
    from engine import free_lead_sourcing, supply
    return ["=== FRESH SUPPLY ===", supply.line(free_lead_sourcing._orchestrator_status() or {})]


def _convo(now: datetime) -> list[str]:
    from engine import conversation                                  # v6.6 Part G: counts only
    return ["=== CONVO QUALITY ===", conversation.quality_line(now)]


def _held(now: datetime) -> list[str]:
    from engine import desk_alerts                                   # 2026-12-11: throttled status alerts land here instead of the inbox
    rows = desk_alerts.held_lines(now)
    return ["=== HELD ALERTS (last 24 h) ==="] + rows if rows else ["=== HELD ALERTS === none"]


SECTIONS: tuple[tuple[str, Callable[[datetime], list[str]]], ...] = (
    ("BUYERS FIRST", _buyers), ("MAILBOXES", _mailboxes), ("TEXTS", _texts), ("CALLS YOU OWE", _calls),
    ("AI BUDGET", _budget), ("AI SPEND", _spend), ("UNANSWERED", _unanswered), ("FRESH SUPPLY", _supply),
    ("CONVO QUALITY", _convo), ("HELD ALERTS", _held))


def build(now: datetime, *, sections: tuple[tuple[str, Callable[[datetime], list[str]]], ...] | None = None) -> str:
    out: list[str] = []
    for name, fn in sections or SECTIONS:
        try:
            out += fn(now)
        except Exception:                                            # noqa: BLE001 - one bad section never stops a digest
            LOGGER.warning("digest header section %s failed", name, exc_info=True)
            out.append(f"=== {name} === unreadable right now")
    return "\n".join(out)


def prepend(body: str, now: datetime) -> str:
    if not ENABLED:
        return body
    head = build(now)
    return f"{head}\n\n{body}" if body else head


def lines(now: datetime) -> list[str]:
    return build(now).splitlines()


__all__: list[Any] = ["build", "prepend", "lines"]
