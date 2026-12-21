"""Read-only production diagnostics for the v8.3 outcome controls (v8.3.2).

The December 21 review asked for one command that reports what the outcome watchdogs, supply controller, runner hooks,
delivery audit and final outbound gate actually see, without reading or printing a credential. This module collects
only existing evidence. It never sends, repairs, approves, refills or writes state; a source it cannot read is reported
as `unknown`, never as healthy.
"""
from __future__ import annotations

import ast
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Mapping

ROOT = Path(__file__).resolve().parent.parent


def _now(now: datetime | None) -> datetime:
    now = now or datetime.now(timezone.utc)
    return now if now.tzinfo else now.replace(tzinfo=timezone.utc)


def _literal(node: ast.AST) -> Any:
    try:
        return ast.literal_eval(node)
    except (ValueError, SyntaxError):
        return None


def _assignments(path: Path) -> dict[str, Any]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    out: dict[str, Any] = {}
    for node in tree.body:
        if isinstance(node, ast.Assign):
            value = _literal(node.value)
            for target in node.targets:
                if isinstance(target, ast.Name):
                    if target.id in {"HOOKS", "RUNNER_HOOKS"} and isinstance(node.value, ast.Dict):
                        keys = [_literal(k) for k in node.value.keys]
                        value = [str(k) for k in keys if isinstance(k, str)]
                    out[target.id] = value
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            value = _literal(node.value) if node.value is not None else None
            if node.target.id in {"HOOKS", "RUNNER_HOOKS"} and isinstance(node.value, ast.Dict):
                keys = [_literal(k) for k in node.value.keys]
                value = [str(k) for k in keys if isinstance(k, str)]
            out[node.target.id] = value
    return out


def hook_registration() -> dict[str, Any]:
    """Every RUNNER_HOOKS provider declared by a hook module, checked against the runner's schedule.

    This is a static audit: it reads the real runner and module sources, so it cannot be fooled by an import that a
    test replaced. `scripts/autonomous_brain.py` is deliberately separate (systemd runs it with --tick).
    """
    runner = ROOT / "scripts" / "national_autopilot.py"
    try:
        declared = _assignments(runner)
    except (OSError, SyntaxError) as exc:
        return {"status": "unknown", "error": type(exc).__name__, "issues": []}
    modules = tuple(declared.get("HOOK_MODULES") or ())
    hooks = declared.get("HOOKS") or []
    scheduled = set(hooks) if isinstance(hooks, (list, tuple, Mapping)) else set()
    providers: dict[str, list[str]] = {}
    issues: list[dict[str, str]] = []
    for rel in modules:
        path = ROOT / rel
        try:
            values = _assignments(path)
        except (OSError, SyntaxError):
            issues.append({"module": rel, "issue": "unreadable"})
            continue
        mapping = values.get("RUNNER_HOOKS")
        if not isinstance(mapping, (list, tuple, Mapping)):
            continue
        for kind in mapping:
            providers.setdefault(str(kind), []).append(rel)
            if str(kind) not in scheduled:
                issues.append({"module": rel, "issue": f"hook {kind} is not in HOOKS: it never runs"})
    for kind in sorted(scheduled):
        if kind not in providers and not os.environ.get(f"RUNNER_HOOK_{kind.upper()}"):
            issues.append({"module": "scripts/national_autopilot.py", "issue": f"hook {kind} has no provider"})
    # A provider outside HOOK_MODULES is only safe when the real systemd unit invokes it. Today that is the brain.
    outside: list[dict[str, str]] = []
    for path in sorted(list((ROOT / "engine").glob("*.py")) + list((ROOT / "scripts").glob("*.py"))):
        rel = path.relative_to(ROOT).as_posix()
        if rel in modules:
            continue
        try:
            if "RUNNER_HOOKS" not in path.read_text(encoding="utf-8"):
                continue
            values = _assignments(path)
        except (OSError, SyntaxError):
            continue
        if isinstance(values.get("RUNNER_HOOKS"), (list, tuple, Mapping)) and values.get("RUNNER_HOOKS"):
            outside.append({"module": rel, "dispatch": "systemd" if rel == "scripts/autonomous_brain.py" else "none"})
    return {"status": "ok" if not issues else "warning", "modules": len(modules), "scheduled": len(scheduled),
            "providers": {k: sorted(v) for k, v in sorted(providers.items())}, "issues": issues,
            "outside_hook_modules": outside}


def gate_outcomes() -> dict[str, Any]:
    """Exercise the final gate against synthetic, non-routable cases. It authorizes nothing and sends nothing."""
    from engine import outbound_authorization
    deal = {"id": "diagnostic-synthetic", "street": "1 Diagnostic Way", "stage": "UNDER_CONTRACT",
            "withdrawal_event": {"kind": "cancellation", "at": "2026-12-20T12:00:00+00:00",
                                 "evidence_url": "https://example.invalid/notice"}}
    out: dict[str, Any] = {"status": "ok"}
    try:
        marketing = outbound_authorization.authorize_email(
            recipients=["recipient@example.invalid"], primary=False, text="Listing available", deal=deal,
            purpose="marketing")
        out["withdrawn_marketing_denied"] = not marketing.allowed
        out["withdrawn_marketing_code"] = marketing.code
        notice = outbound_authorization.authorize_email(
            recipients=["recipient@example.invalid"], primary=False, text="Cancellation notice", deal=deal,
            purpose="notice", operator=True)
        out["withdrawn_notice_not_deal_blocked"] = notice.code != "deal_withdrawn_or_stopped"
    except Exception as exc:                                            # noqa: BLE001 - a broken gate is a failed diagnostic
        out.update(status="unknown", error=type(exc).__name__, withdrawn_marketing_denied=False)
    return out


def delivery_audit(provider_records: Iterable[Mapping[str, Any]] | None,
                   ledger_records: Iterable[Mapping[str, Any]] | None) -> dict[str, Any]:
    """Audit supplied provider and ledger evidence. No evidence is reported as unknown, not as no discrepancy."""
    if provider_records is None or ledger_records is None:
        return {"status": "unknown",
                "reason": "provider delivery evidence is not collected by this read-only command; pass --evidence"}
    from engine import delivery_evidence
    try:
        report = delivery_evidence.audit_discrepancies(provider_records, ledger_records)
    except Exception as exc:                                            # noqa: BLE001
        return {"status": "unknown", "error": type(exc).__name__}
    report["status"] = "warning" if report.get("discrepancies") else "ok"
    return report


def _overall(parts: Iterable[Mapping[str, Any]]) -> str:
    statuses = {str(p.get("status") or "unknown") for p in parts}
    if "critical" in statuses:
        return "critical"
    if "unknown" in statuses:
        return "unknown"
    if "warning" in statuses:
        return "warning"
    return "ok"


def diagnose(now: datetime | None = None, *, provider_records: Iterable[Mapping[str, Any]] | None = None,
             ledger_records: Iterable[Mapping[str, Any]] | None = None) -> dict[str, Any]:
    """Collect every read-only outcome into one report. Nothing here mutates production state."""
    from engine import business_watchdogs, supply_continuity
    now = _now(now)
    watch: dict[str, Any]
    try:
        snapshot = business_watchdogs.collect(now)
        findings = business_watchdogs.evaluate(snapshot, now)
        severities = {f["severity"] for f in findings}
        watch = {"status": "critical" if "critical" in severities else "unknown" if "unknown" in severities
                 else "warning" if severities else "ok", "findings": findings}
    except Exception as exc:                                            # noqa: BLE001
        watch = {"status": "unknown", "error": type(exc).__name__}
    try:
        inv = supply_continuity.inventory(now=now)
        supply = {"status": supply_continuity.inventory_status(inv), "known": supply_continuity.inventory_known(inv),
                  "healthy": supply_continuity.inventory_is_healthy(inv), "fresh": inv.get("fresh"),
                  "target": inv.get("target"), "readable": inv.get("readable")}
        if supply["status"] == "unknown":
            supply["status"] = "unknown"
        elif supply["status"] == "critical":
            supply["status"] = "critical"
        elif supply["status"] == "low":
            supply["status"] = "warning"
    except Exception as exc:                                            # noqa: BLE001
        supply = {"status": "unknown", "error": type(exc).__name__}
    hooks = hook_registration()
    gate = gate_outcomes()
    delivery = delivery_audit(provider_records, ledger_records)
    parts = [watch, supply, hooks, gate, delivery]
    return {"at": now.isoformat(), "read_only": True, "status": _overall(parts), "watchdogs": watch,
            "supply": supply, "hooks": hooks, "gate": gate, "delivery": delivery}
