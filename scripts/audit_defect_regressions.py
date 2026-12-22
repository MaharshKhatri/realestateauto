#!/usr/bin/env python3
"""Compact machine-readable regression suite for the seven v8.3.3 audit defects.

Run from the repository root of any candidate checkout:

    python scripts/audit_defect_regressions.py

Each check is offline and synthetic. The JSON result says FIXED when the
invariant holds, PRESENT when the defect reproduces, and ERROR when the check
itself could not run. Exit status is 0 only when all seven are FIXED.
"""
from __future__ import annotations

import json
import subprocess
import sys

try:  # running as `python scripts/audit_defect_regressions.py`
    from audit_safety import (
        national_email_stop_race,
        newer_cancellation_survives_old_clearance,
        seller_ledger_unreadable_fails_closed,
        sender_pool_email_stop_race,
        sms_fallback_stop_race,
        watchdog_unknown_approval_age,
        watchdog_unknown_queue_age,
    )
except ImportError:  # running as `python -m scripts.audit_defect_regressions`
    from scripts.audit_safety import (  # type: ignore[no-redef]
        national_email_stop_race,
        newer_cancellation_survives_old_clearance,
        seller_ledger_unreadable_fails_closed,
        sender_pool_email_stop_race,
        sms_fallback_stop_race,
        watchdog_unknown_approval_age,
        watchdog_unknown_queue_age,
    )

DEFECTS = [
    {
        "id": "V833-01",
        "title": "STOP during SMTP login is not rechecked by the national sender",
        "boundary": "national SMTP send_smtp",
        "provider": "SMTP",
        "check": national_email_stop_race,
        "regression_test": "tests/test_v833_release_audit.py::test_national_smtp_rechecks_stop_after_login_before_sending",
    },
    {
        "id": "V833-02",
        "title": "STOP during SMTP login is not rechecked by the pooled sender",
        "boundary": "sender_pool smtp_send",
        "provider": "SMTP",
        "check": sender_pool_email_stop_race,
        "regression_test": "tests/test_v833_release_audit.py::test_sender_pool_rechecks_stop_after_login_before_sending",
    },
    {
        "id": "V833-03",
        "title": "SMS fallback is called after STOP arrives during primary failure",
        "boundary": "SMSGateway primary and fallback provider calls",
        "provider": "SMS",
        "check": sms_fallback_stop_race,
        "regression_test": "tests/test_v833_release_audit.py::test_sms_fallback_is_not_called_after_stop_arrives_during_primary_failure",
    },
    {
        "id": "V833-04",
        "title": "An older reinstatement clearance erases a newer cancellation",
        "boundary": "contract_state withdrawal reason",
        "provider": "none",
        "check": newer_cancellation_survives_old_clearance,
        "regression_test": "tests/test_v833_release_audit.py::test_an_older_reinstatement_review_cannot_clear_a_newer_cancellation",
    },
    {
        "id": "V833-05",
        "title": "An unreadable queue age is treated as healthy by the watchdog",
        "boundary": "business_watchdogs queue age",
        "provider": "none",
        "check": watchdog_unknown_queue_age,
        "regression_test": "tests/test_v833_release_audit.py::test_an_explicitly_unreadable_queue_age_is_an_unknown_finding_not_a_pass",
    },
    {
        "id": "V833-06",
        "title": "An unreadable pending-approval age is treated as healthy by the watchdog",
        "boundary": "business_watchdogs approval age",
        "provider": "none",
        "check": watchdog_unknown_approval_age,
        "regression_test": "tests/test_v833_release_audit.py::test_pending_approvals_with_an_unreadable_age_are_not_reported_healthy",
    },
    {
        "id": "V833-07",
        "title": "An unreadable seller ledger with a cold cache makes the seller-side lock fail open",
        "boundary": "send_lockdown seller-side e-mail and SMS gate",
        "provider": "SMTP and SMS",
        "check": seller_ledger_unreadable_fails_closed,
        "regression_test": "tests/test_v833_release_audit.py::test_an_unreadable_seller_ledger_fails_closed_instead_of_becoming_empty",
    },
]


def _head() -> str:
    try:
        return subprocess.check_output(["git", "rev-parse", "HEAD"], text=True, stderr=subprocess.DEVNULL).strip()
    except Exception:  # noqa: BLE001 - the suite still runs outside a checkout
        return "unknown"


def main() -> int:
    results = []
    for defect in DEFECTS:
        try:
            detail = defect["check"]()
            result = "FIXED"
        except AssertionError as exc:
            detail = str(exc)
            result = "PRESENT"
        except Exception as exc:  # noqa: BLE001 - report only the class and a short detail, never a credential
            detail = f"{type(exc).__name__}: {str(exc)[:240]}"
            result = "ERROR"
        results.append({key: value for key, value in defect.items() if key != "check"}
                       | {"result": result, "detail": detail})
    present = [r for r in results if r["result"] == "PRESENT"]
    errors = [r for r in results if r["result"] == "ERROR"]
    print(json.dumps({
        "schema": "realestateauto.v833.defect-regressions.v1",
        "offline": True,
        "commit": _head(),
        "checks": results,
        "fixed": len(results) - len(present) - len(errors),
        "present": len(present),
        "errors": len(errors),
        "verdict": "PASS" if not present and not errors else "FAIL",
    }, indent=2))
    return 0 if not present and not errors else 1


if __name__ == "__main__":
    sys.exit(main())
