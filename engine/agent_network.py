"""Responsive listing-agent network & 21-day pocket-listing check-in queue."""
from __future__ import annotations

import logging
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from engine import desk_state, human_copy as hc

LOGGER = logging.getLogger(__name__)
ENABLED = True
CHECKIN_AFTER = timedelta(days=21)


def network_path() -> Path:
    return desk_state.directory() / "agent_network.json"


def _clean_email(value: Any) -> str:
    s = str(value or "").strip().lower()
    return s if "@" in s else ""


def _clean_phone(value: Any) -> str:
    d = re.sub(r"\D", "", str(value or ""))
    return d[-10:] if len(d) >= 10 else ""


def tag_agent(deal: dict[str, Any], *, reason: str = "", now: datetime | None = None) -> bool:
    """Record a responsive listing agent from a dead/overpriced deal into AGENT_NETWORK for a 21-day check-in."""
    if not ENABLED or not isinstance(deal, dict):
        return False
    if deal.get("no_wholesalers") or deal.get("sms_suppressed_at"):
        return False
    dead_why = str(deal.get("dead_reason") or "").lower()
    if dead_why.startswith(("opt_out", "hard_stop", "no_wholesaler", "hostile")):
        return False
    # Only responsive agents (replied on email/SMS/thread) qualify for 21-day relationship check-ins
    if not (deal.get("last_seller_at") or deal.get("replied_at") or deal.get("facts") or deal.get("agent_replied")):
        return False
    email = _clean_email(deal.get("agent_email"))
    phone = _clean_phone(deal.get("agent_phone"))
    key = email or phone
    if not key:
        return False
    now_dt = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    due_at = now_dt + CHECKIN_AFTER
    entry = {
        "key": key,
        "email": email,
        "phone": phone,
        "name": str(deal.get("agent_name") or "").strip(),
        "city": str(deal.get("city") or deal.get("market") or "").strip(),
        "state": str(deal.get("state") or "").strip().upper(),
        "last_street": str(deal.get("street") or "").strip(),
        "deal_id": str(deal.get("id") or ""),
        "reason": reason or dead_why or "overpriced_or_dead",
        "tagged_at": now_dt.isoformat(),
        "checkin_due_at": due_at.isoformat(),
    }
    with desk_state.edit(network_path(), {"agents": {}}) as doc:
        agents = doc.setdefault("agents", {})
        prev = agents.get(key) or {}
        if prev.get("last_checkin_at") and prev.get("checkin_due_at", "") > now_dt.isoformat():
            return False
        agents[key] = {**prev, **entry}
    return True


def due_checkins(now: datetime | None = None) -> list[dict[str, Any]]:
    now_dt = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    data = desk_state.read(network_path(), {"agents": {}})
    due = []
    for row in (data.get("agents") or {}).values():
        if not isinstance(row, dict) or row.get("disabled") or row.get("last_checkin_at"):
            continue
        raw_due = row.get("checkin_due_at")
        try:
            dt = datetime.fromisoformat(str(raw_due))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
        except Exception:  # noqa: BLE001
            continue
        if dt <= now_dt:
            due.append(row)
    return due


def compose_checkin(row: dict[str, Any]) -> str:
    first = hc.first_name(row.get("name") or "", fallback="there")
    city = str(row.get("city") or "the area").strip()
    street = str(row.get("last_street") or "that listing").strip()
    return (
        f"Hi {first},\n\n"
        f"Checking in since we spoke on {street}. Have any as-is or off-market listings coming up in {city} that need a clean cash close?"
    )


def mark_checked_in(key: str, now: datetime | None = None) -> None:
    now_dt = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    with desk_state.edit(network_path(), {"agents": {}}) as doc:
        if key in (doc.get("agents") or {}):
            doc["agents"][key]["last_checkin_at"] = now_dt.isoformat()


def send_due_checkins(now: datetime | None = None, *, dry: bool = False) -> dict[str, int]:
    from scripts import national_autopilot as na
    return na.send_agent_network_checkins(now, dry=dry)


RUNNER_HOOKS = {"agent_network": send_due_checkins}
