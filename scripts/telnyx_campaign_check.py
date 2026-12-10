#!/usr/bin/env python3
"""The 10DLC activation gate. While the carriers have not provisioned the campaign, outbound texts queue (engine/sms_gateway reads
state/telnyx_campaign.json). Once the campaign is MNO_PROVISIONED this links the number, records it, tells the operator once, and
flushes the text outbox. Run by telnyx-campaign.timer every 10 minutes with the webhook service's environment file.

Environment: TELNYX_API_KEY, SMS_FROM_NUMBER, TELNYX_CAMPAIGN_ID, SMS_STATE_DIR. Prints statuses only, never a key or a full number (v6.5 mismatch lines show the last 4 digits)."""
from __future__ import annotations

import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT)]
API = "https://api.telnyx.com"
PROVISIONED = ("MNO_PROVISIONED",)
FAILED = ("TCR_FAILED", "TCR_SUSPENDED", "TCR_EXPIRED", "TELNYX_FAILED", "MNO_REJECTED", "MNO_PROVISIONING_FAILED")


def call(method: str, path: str, data: dict[str, Any] | None = None) -> tuple[int, dict[str, Any]]:
    req = urllib.request.Request(API + path, method=method, data=json.dumps(data).encode() if data else None,
                                 headers={"Authorization": f"Bearer {os.environ['TELNYX_API_KEY']}", "Accept": "application/json",
                                          "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            raw = resp.read().decode()
            return resp.status, json.loads(raw) if raw else {}
    except urllib.error.HTTPError as exc:
        return exc.code, {}
    except (urllib.error.URLError, TimeoutError, OSError, ValueError):
        return 0, {}


def gate_path() -> Path:
    return Path(os.environ.get("SMS_STATE_DIR") or ROOT / "state") / "telnyx_campaign.json"


def read_gate() -> dict[str, Any]:
    try:
        return json.loads(gate_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def write_gate(gate: dict[str, Any]) -> None:
    from engine import desk_state
    desk_state.atomic(gate_path(),json.dumps(gate,indent=2))


def check(api: Callable[..., tuple[int, dict[str, Any]]] = call, *, now: datetime | None = None) -> dict[str, Any]:
    """One look: returns the new gate. `provisioned` is True only when the carriers provisioned the campaign AND the number is
    assigned to it. An unreachable API leaves an open gate open and a closed one closed."""
    now = now or datetime.now(timezone.utc)
    campaign = os.getenv("TELNYX_CAMPAIGN_ID","C6B3A98")
    gate = read_gate()
    code, body = api("GET", f"/v2/10dlc/campaign/{campaign}")
    if code != 200:
        return {**gate, "provisioned": False, "last_error": f"campaign check HTTP {code}", "checked_at":now.isoformat()}
    campaign_data = body.get("data", body)
    status = str(campaign_data.get("campaignStatus") or "").upper()
    gate.update(status=status,campaign_id=campaign,checked_at=now.isoformat(),approved=status in ("MNO_PROVISIONED","APPROVED"),
                provisioned=False,assigned_numbers=[],assignment="")
    gate.pop("last_error",None)
    if not gate["approved"]:
        return gate
    numbers = set()
    for page in range(1,101):
        code, links = api("GET",f"/v2/10dlc/phone_number_campaigns?recordsPerPage=100&page={page}")
        if code != 200:
            gate["last_error"] = f"number check HTTP {code}"
            return gate
        rows = links.get("records") or links.get("data") or []
        for row in rows:
            if row.get("campaignId")==campaign and row.get("assignmentStatus") in ("ASSIGNED","ADD_SUCCEEDED"):
                from engine.deal_ledger import digits
                if n := digits(row.get("phoneNumber")):
                    numbers.add(n)
        if len(rows)<100:
            break
    gate.update(assigned_numbers=sorted(numbers),provisioned=bool(numbers),assignment="ASSIGNED" if numbers else "no assigned numbers")
    return gate


def configured_numbers() -> set[str]:
    from engine.deal_ledger import digits
    raw = os.getenv("TELNYX_FROM_NUMBERS") or os.getenv("SMS_FROM_NUMBER", "")
    return {digits(n) for n in raw.split(",")} - {""}


def number_mismatches(gate: dict[str, Any], configured: set[str] | None = None) -> tuple[list[str], list[str]]:
    """v6.5: (configured but NOT assigned to the campaign, assigned but not configured). Empty while the campaign or the number list
    could not be read (an error is not a mismatch)."""
    if not gate.get("approved") or gate.get("last_error"):
        return [], []
    configured = configured_numbers() if configured is None else configured
    assigned = set(gate.get("assigned_numbers") or ())
    return sorted(configured - assigned), sorted(assigned - configured)


def report_mismatches(gate: dict[str, Any], now: datetime, emit: Callable[..., Any] | None = None) -> dict[str, int]:
    """One "[10DLC] number not on campaign: ...1234" ops mail per number per day (an unassigned number never sends: sms_transport
    keeps only assigned numbers in the pool). Last 4 digits only."""
    if emit is None:
        from engine import desk_alerts
        emit = desk_alerts.emit
    unassigned, unconfigured = number_mismatches(gate)
    day = now.astimezone(timezone.utc).date().isoformat()
    for number in unassigned:
        emit("10DLC", f"number not on campaign: ...{number[-4:]}",
             f"The sending number ending {number[-4:]} is in TELNYX_FROM_NUMBERS but is not assigned to campaign "
             f"{gate.get('campaign_id')} ({day}). It sends nothing until it is: assign it in the Telnyx portal (10DLC, Phone Numbers) "
             "and to the messaging profile, then wait for the next check. A contact whose texts used this number stays held.")
    return {"unassigned": len(unassigned), "unconfigured": len(unconfigured)}


def main() -> int:
    from core.config import load_dotenv
    from engine import desk_alerts
    load_dotenv()
    if not os.getenv("TELNYX_API_KEY"):
        print("Telnyx API key is absent")
        return 0
    previous = read_gate()
    gate = check()
    write_gate(gate)
    if previous.get("provisioned") and not gate.get("provisioned") and not gate.get("last_error"):
        desk_alerts.emit("SYSTEM-CRITICAL", "Telnyx 10DLC suspension",
                         "Previously provisioned 10DLC campaign or sending number lost its registration.")
    if gate.get("approved") and not gate.get("last_error","").startswith("campaign"):
        desk_alerts.emit("TELNYX_10DLC_APPROVED",gate["campaign_id"],"Campaign approved. Attach the sending numbers to the campaign and messaging profile, verify the approved limits, then enable a2p_live.")
    if gate.get("last_error") in ("campaign check HTTP 401","campaign check HTTP 403"):
        desk_alerts.emit("API_OR_AUTH_EXHAUSTED","telnyx-campaign","Check the campaign API credentials.")
    mismatch = report_mismatches(gate, datetime.now(timezone.utc))
    print(json.dumps({**{k:gate.get(k) for k in ("status","approved","provisioned","last_error")},
                      "numbers_not_on_campaign": mismatch["unassigned"], "assigned_not_configured": mismatch["unconfigured"]}))
    for number in number_mismatches(gate)[0]:
        print(f"number not on campaign: ...{number[-4:]}")
    for number in number_mismatches(gate)[1]:
        print(f"assigned to the campaign but not configured: ...{number[-4:]}")
    return int(bool(gate.get("last_error")))


if __name__ == "__main__":
    sys.exit(main())
