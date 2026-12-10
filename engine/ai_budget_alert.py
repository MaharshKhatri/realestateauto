"""v6.2 step 1: a reply the AI budget (or an API failure) could not write is never silent.

The caller has already put a deterministic, price-free template draft in the approval queue; this module sends the ONE
"[AI-BUDGET] reply held: <street>" alert per held message (desk_alerts dedupes on the message id in the body).
"""
from __future__ import annotations

import logging
from typing import Any

LOGGER = logging.getLogger(__name__)


def reason_of(exc: BaseException) -> str:
    kind = getattr(exc, "kind", "") or type(exc).__name__
    if kind in ("daily_cap", "group_cap", "sprint_cap", "cycle_cap", "research_cap", "purchased_cap", "expired", "ledger", "routine_covered"):
        return f"AI budget ({kind})"
    return f"AI unavailable ({kind})"


def held(street: str, *, channel: str, sender: str, message_id: str, exc: BaseException, draft_id: Any = None) -> bool:
    """Send the one [AI-BUDGET] alert for a held reply. Never raises."""
    from engine import desk_alerts
    street = (street or "unknown property").strip()
    lines = [f"A {channel} reply could not be written by the AI and is waiting for you.",
             f"Reason: {reason_of(exc)}",
             f"From: {sender or 'unknown'}",
             f"Message: {message_id or 'n/a'}",
             "A price-free template draft is in the approval queue (nothing was sent)."]
    if draft_id:
        lines.append(f"Send it: python scripts/mail_hub.py --approvals send {draft_id}")
        lines.append(f"Re-run the AI later: python scripts/mail_hub.py --approvals reprocess {draft_id}")
    try:
        return bool(desk_alerts.emit("AI-BUDGET", f"reply held: {street}", "\n".join(lines)))
    except Exception as exc2:                                         # noqa: BLE001 - an alert failure never undoes the queued draft
        LOGGER.warning("AI-BUDGET alert not sent: %s", type(exc2).__name__)
        return False
