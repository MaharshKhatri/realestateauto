"""Obtain aggregate counts without exporting message bodies, numbers or record IDs."""

from collections import Counter
from datetime import datetime
from decimal import Decimal
from urllib.parse import urlencode

from .telnyx import request


def projection(failed, nonmobile, sent, unknown=0, reserved=0):
    if (
        not all(
            type(i) is int and i >= 0
            for i in (failed, nonmobile, sent, unknown, reserved)
        )
        or nonmobile > failed
    ):
        raise ValueError("inconsistent populations")
    remaining = failed - nonmobile

    def pct(n, d):
        return round(100 * n / d, 4) if d else None

    return {
        "sent": sent,
        "failed": failed,
        "unknown": unknown,
        "reserved": reserved,
        "assumed_excluded_40021": nonmobile,
        "share_of_failures_pct": pct(nonmobile, failed),
        "baseline_known_pct": pct(failed, failed + sent),
        "projected_known_denominator": sent + remaining,
        "remaining_failures": remaining,
        "projected_failure_pct": pct(remaining, remaining + sent),
        "assumption": "Only 40021 rows removed. No other change. This is a sensitivity case.",
    }


def detail_records(t, start, end, get=request):
    if datetime.fromisoformat(start) >= datetime.fromisoformat(end):
        raise ValueError("invalid interval")
    seen = set()
    schema = set()
    diagnostics = Counter()
    all_status = Counter()
    by_scope = Counter()
    counts = Counter()
    errors = Counter()
    error_dates = Counter()
    carriers = Counter()
    shapes = Counter()
    amount = Decimal(0)
    omitted = 0
    stale = False
    observed_total = None
    for i in range(1, 501):
        params = {
            "filter[record_type]": "messaging",
            "filter[created_at][gte]": start,
            "filter[created_at][lt]": end,
            "filter[direction]": "outbound",
            "page[size]": 50,
            "page[number]": i,
            "sort": "created_at",
        }
        payload = get("/detail_records?" + urlencode(params))
        meta = payload["meta"]
        if observed_total is not None and meta["total_results"] != observed_total:
            stale = True
        observed_total = meta["total_results"]
        for r in payload["data"]:
            schema.update(r.keys())
            key = r.get("uuid") or r.get("id") or r.get("message_id")
            diagnostics["records"] += 1
            if not key:
                diagnostics["missing_id"] += 1
            elif key in seen:
                diagnostics["duplicates"] += 1
            all_status[str(r.get("status") or "unknown")] += 1
            if r.get("direction") == "outbound":
                by_scope["outbound"] += 1
            if r.get("profile_id") == t["profile_id"]:
                by_scope["same_profile"] += 1
            if str(r.get("cli", "")).lstrip("+") == t["number"][1:]:
                by_scope["same_sender"] += 1
            if str(r.get("message_type", "")).upper() == "SMS":
                by_scope["SMS"] += 1
            if not key or key in seen:
                stale = True
                continue
            seen.add(key)
            if (
                r.get("direction") != "outbound"
                or str(r.get("message_type", "")).upper() != "SMS"
                or r.get("profile_id") != t["profile_id"]
                or str(r.get("cli", "")).lstrip("+") != t["number"][1:]
            ):
                omitted += 1
                continue
            state = r.get("status") or "unknown"
            counts[state] += 1
            if r.get("currency") == "USD" and r.get("cost") is not None:
                amount += Decimal(str(r["cost"]))
            if state in {"failed", "gw_reject", "sending_failed", "delivery_failed"}:
                codes = {
                    str(e.get("code") if isinstance(e, dict) else e)
                    for e in (r.get("errors") or [])
                }
                errors.update(codes or ["uncoded"])
                error_dates[str(r.get("created_at") or "unknown")[:10]] += 1
                carriers[r.get("carrier") or "unknown"] += 1
                shapes[str(r.get("parts") or "unknown")] += 1
        if i >= meta["total_pages"]:
            break
    else:
        raise ValueError("page limit")
    complete = not stale and len(seen) == observed_total
    result = {
        "response_fields": sorted(schema),
        "pagination_checks": dict(diagnostics),
        "query_statuses": dict(all_status),
        "scope_checks": dict(by_scope),
        "from_utc": start,
        "until_utc_exclusive": end,
        "complete_for_query": complete,
        "pages": i,
        "reported_total": observed_total,
        "matched": sum(counts.values()),
        "excluded_other_scope": omitted,
        "statuses": dict(counts),
        "failed_error_codes": dict(errors),
        "failed_by_day": dict(error_dates),
        "failed_by_carrier": dict(carriers),
        "failed_by_parts": dict(shapes),
        "sum_reported_cost_usd": str(amount),
    }
    if complete and counts:
        failures = sum(
            counts[k]
            for k in ("failed", "gw_reject", "sending_failed", "delivery_failed")
        )
        result["provider_projection"] = projection(
            failures,
            errors["40021"],
            counts["delivered"],
            sum(counts.values()) - failures - counts["delivered"],
        )
    return result


def replay_lines(path, sender, classify):
    """Re-evaluate known attempts by current destination, including formerly sent rows."""
    from .legacy import snapshot
    from .telnyx import e164

    routes = {}
    totals = Counter()
    retained = Counter()
    excluded = Counter()
    with snapshot(path) as db:
        rows = db.execute(
            "SELECT from_phone, to_phone, status FROM outbound ORDER BY idempotency_key"
        ).fetchall()
    for row in rows:
        if e164(row["from_phone"]) != sender:
            totals["other_sender"] += 1
            continue
        state = row["status"]
        if state not in {"sent", "failed"}:
            totals["unresolved"] += 1
            continue
        totals[state] += 1
        try:
            phone = e164(row["to_phone"])
        except (TypeError, ValueError):
            excluded["invalid/" + state] += 1
            continue
        if phone not in routes:
            routes[phone] = classify(phone)
        route = routes[phone]
        if route == "mobile":
            retained[state] += 1
        else:
            excluded[route + "/" + state] += 1
    n = sum(retained.values())
    return {
        "method": "Current line type by unique destination. Historical outcomes held constant.",
        "matched_and_excluded": dict(totals),
        "unique_destinations_checked": len(routes),
        "excluded": dict(excluded),
        "retained": dict(retained),
        "projected_failure_pct": round(100 * retained["failed"] / n, 4) if n else None,
        "ready": n > 0 and "line_type_hold" not in routes.values(),
    }
