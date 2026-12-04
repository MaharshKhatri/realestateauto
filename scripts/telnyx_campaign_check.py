#!/usr/bin/env python3
"""The 10DLC activation gate. While the carriers have not provisioned the campaign, outbound texts queue (engine/sms_gateway reads
state/telnyx_campaign.json). Once the campaign is MNO_PROVISIONED this links the number, records it, tells the operator once, and
flushes the text outbox. Run by telnyx-campaign.timer every 10 minutes with the webhook service's environment file.

Environment: TELNYX_API_KEY, SMS_FROM_NUMBER, TELNYX_CAMPAIGN_ID, SMS_STATE_DIR. Prints statuses only, never a key or a number."""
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
    path = gate_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(gate, indent=2), encoding="utf-8")
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)


def check(api: Callable[..., tuple[int, dict[str, Any]]] = call, *, now: datetime | None = None) -> dict[str, Any]:
    """One look: returns the new gate. `provisioned` is True only when the carriers provisioned the campaign AND the number is
    assigned to it. An unreachable API leaves an open gate open and a closed one closed."""
    now = now or datetime.now(timezone.utc)
    campaign = os.environ["TELNYX_CAMPAIGN_ID"]
    number = os.environ["SMS_FROM_NUMBER"].strip()
    gate = read_gate()
    code, body = api("GET", f"/v2/10dlc/campaign/{campaign}")
    if code != 200:
        return {**gate, "provisioned": bool(gate.get("provisioned")), "last_error": f"campaign check HTTP {code}", "checked_at": now.isoformat()}
    status = str(body.get("campaignStatus") or "")
    gate = {"status": status, "checked_at": now.isoformat(), "provisioned": False, "assignment": gate.get("assignment", "")}
    if status not in PROVISIONED:
        return gate
    code, links = api("GET", "/v2/10dlc/phone_number_campaigns?recordsPerPage=50")
    mine = [r for r in (links.get("records") or []) if str(r.get("phoneNumber")) == number and r.get("campaignId") == campaign]
    if code == 200 and not mine:
        code, made = api("POST", "/v2/10dlc/phone_number_campaigns", {"phoneNumber": number, "campaignId": campaign})
        mine = [made] if code in (200, 201, 202) else []
    gate["assignment"] = str(mine[0].get("assignmentStatus") or "") if mine else f"link failed (HTTP {code})"
    gate["provisioned"] = gate["assignment"] in ("ASSIGNED", "ADD_SUCCEEDED")
    return gate


def main() -> int:
    from core.config import load_dotenv
    load_dotenv()                                              # the ntfy topic lives in the project .env, not the webhook's env file
    missing = [k for k in ("TELNYX_API_KEY", "SMS_FROM_NUMBER", "TELNYX_CAMPAIGN_ID") if not os.environ.get(k)]
    if missing:
        print("not configured:", ", ".join(missing))
        return 0
    before = read_gate()
    gate = check()
    write_gate(gate)
    print(f"campaign {gate.get('status') or '?'} | number {gate.get('assignment') or 'not linked'} | texts {'ON' if gate.get('provisioned') else 'queued'}")
    changed = bool(gate.get("provisioned")) != bool(before.get("provisioned"))
    failed = gate.get("status") in FAILED and before.get("status") != gate.get("status")
    if changed or failed:
        from engine import push_notify
        title = "Texting is live" if gate.get("provisioned") else "Texting problem"
        push_notify.send_push(title, f"10DLC campaign status {gate.get('status')}.", priority="high",
                              category="10dlc" if gate.get("provisioned") else None,
                              dedup_key=f"10dlc:{gate.get('status')}:{gate.get('provisioned')}")
    if gate.get("provisioned"):
        from engine.sms_gateway import SMSGateway
        results = SMSGateway.from_env().process_due_outbox()
        if results:
            print(f"flushed {len(results)} queued text(s)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
