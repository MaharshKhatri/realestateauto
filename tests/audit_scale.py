#!/usr/bin/env python3
"""Offline scale audit: 10k deals, 100k inbound, 11 mailboxes across 72 simulated hours.

Uses the repository's existing synthetic stress assertions plus a real sender_pool
simulation. No network, no provider, no production state.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path.cwd()))

import yaml
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from core.config import settings
from db.models import Base
from engine import sender_pool as sp
from tests import test_v830_stress as stress

ET = ZoneInfo("America/New_York")


def existing_stress() -> list[dict[str, object]]:
    out = []
    for name in ("test_ten_thousand_legacy_deals_are_gated_quickly_and_fail_closed",
                 "test_one_hundred_thousand_inbound_messages_classify_within_a_generous_bound"):
        started = time.perf_counter()
        getattr(stress, name)()
        out.append({"check": name, "result": "PASS", "seconds": round(time.perf_counter() - started, 3)})
    return out


def mailbox_simulation() -> dict[str, object]:
    accounts = [{"id": "primary", "role": "primary", "password_env": "AUDIT_SMTP_0",
                 "daily_cap": 100, "enabled": True}]
    for i in range(1, 11):
        accounts.append({"id": f"pool{i}", "role": "pool", "email": f"pool{i}@example.invalid",
                         "display_name": "Synthetic Operator", "password_env": f"AUDIT_SMTP_{i}",
                         "daily_cap": 100, "enabled": True})
    for i in range(11):
        os.environ[f"AUDIT_SMTP_{i}"] = f"synthetic-password-{i}"
    os.environ["SMTP_USER"] = "primary@example.invalid"
    old_accounts = settings().get("sender_accounts")
    settings()["sender_accounts"] = {}
    tmp = tempfile.TemporaryDirectory()
    path = Path(tmp.name) / "sender_accounts.yaml"
    path.write_text(yaml.safe_dump({"accounts": accounts, "primary_overflow": True}), encoding="utf-8")
    old_file = sp.SENDER_FILE
    sp.SENDER_FILE = path
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    start = datetime(2026, 12, 21, 0, 0, tzinfo=ET)
    sent: list[tuple[str, datetime]] = []
    try:
        with Session(engine) as session:
            for hour in range(72):
                now = start + timedelta(hours=hour)
                for n in range(50):
                    acct = sp.pick_sender(session, "cold", now=now)
                    if acct is None:
                        continue
                    sp.record_send(session, acct.id, f"<audit-{hour}-{n}@example.invalid>", now=now)
                    sent.append((acct.id, now))
    finally:
        sp.SENDER_FILE = old_file
        settings()["sender_accounts"] = old_accounts
        tmp.cleanup()
    used = sorted({a for a, _ in sent})
    per_day: dict[str, dict[str, int]] = {}
    for acct, when in sent:
        day = when.astimezone(ET).date().isoformat()
        per_day.setdefault(day, {})[acct] = per_day.setdefault(day, {}).get(acct, 0) + 1
    assert len(used) == 11, f"only {len(used)} of 11 mailboxes were used: {used}"
    # Pool caps are strict. The primary is the documented/tested overflow mailbox and may exceed its
    # configured cap when every pool mailbox is full (tests/test_sender_pool_1119.py::
    # test_everyone_capped_falls_back_to_a_healthy_primary_else_none).
    assert all(count <= 100 for day in per_day.values() for acct, count in day.items() if acct != "primary"), per_day
    assert len(per_day) == 3, sorted(per_day)                 # 72h from Monday 00:00 ET spans three dates
    return {"check": "eleven_mailboxes_72_simulated_hours", "result": "PASS", "sent": len(sent),
            "used_mailboxes": len(used), "days": sorted(per_day),
            "per_day": per_day, "note": "primary overflow is intentional and may exceed its daily_cap"}


def _head() -> str:
    try:
        return subprocess.check_output(["git", "rev-parse", "HEAD"], text=True, stderr=subprocess.DEVNULL).strip()
    except Exception:  # noqa: BLE001 - the audit still runs outside a checkout
        return "unknown"


def main() -> int:
    checks = existing_stress() + [mailbox_simulation()]
    print(json.dumps({"offline": True, "commit": _head(),
                      "checks": checks, "verdict": "PASS"}, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
