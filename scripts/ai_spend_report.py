#!/usr/bin/env python3
"""v6.3 / v6.4: where the AI money went, read-only.

    python scripts/ai_spend_report.py                 # the last 7 Eastern days, a table
    python scripts/ai_spend_report.py --days 14 --json

Reads the spend ledger (`engine.anthropic_client`, data/brain/api_ledger.json or AI_LEDGER_PATH) and prints, for the last N Eastern days:
spend per day, per group, per job, per model and per provider; the 10 costliest jobs with their call count and average cost per call; and
the billing-cycle picture (`budget_report()["cycle"]`). It writes nothing and calls no API. No e-mail, phone or street appears: the ledger
holds none.
"""
from __future__ import annotations

import argparse
import json
import sys
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from engine import anthropic_client as ac  # noqa: E402


def provider_of(event: dict[str, Any]) -> str:
    return str(event.get("provider") or "anthropic")


def report(days: int = 7, now: datetime | None = None, events: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    now = now or datetime.now(timezone.utc)
    days = max(1, int(days))
    wanted = [ac.et_day(now - timedelta(days=i)) for i in range(days)]
    keep = set(wanted)
    events = ac.raw_events() if events is None else events
    by_day: dict[str, float] = {d: 0.0 for d in wanted}
    tables: dict[str, dict[str, float]] = {k: defaultdict(float) for k in ("group", "job", "model", "provider")}
    calls: dict[str, int] = defaultdict(int)
    total = 0.0
    n = 0
    for e in events:
        day = str(e.get("day") or "")
        if day not in keep:
            continue
        cost = float(e.get("cost") or 0)
        total += cost
        n += 1
        by_day[day] += cost
        tables["group"][str(e.get("group") or "?")] += cost
        tables["job"][str(e.get("job") or "?")] += cost
        tables["model"][str(e.get("model") or "?")] += cost
        tables["provider"][provider_of(e)] += cost
        calls[str(e.get("job") or "?")] += 1

    def rounded(d: dict[str, float]) -> dict[str, float]:
        return {k: round(v, 4) for k, v in sorted(d.items(), key=lambda kv: (-kv[1], kv[0]))}

    top = [{"job": j, "usd": round(c, 4), "calls": calls[j], "avg_per_call_usd": round(c / calls[j], 5) if calls[j] else 0.0}
           for j, c in sorted(tables["job"].items(), key=lambda kv: (-kv[1], kv[0]))[:10]]
    try:
        rep = ac.budget_report(now)
    except Exception:                                                # noqa: BLE001 - the report still prints the events it could read
        rep = {}
    return {"days": days, "from": wanted[-1], "to": wanted[0], "total_usd": round(total, 4), "calls": n,
            "avg_per_day_usd": round(total / days, 4), "by_day": {d: round(by_day[d], 4) for d in sorted(by_day)},
            "by_group": rounded(tables["group"]), "by_job": rounded(tables["job"]), "by_model": rounded(tables["model"]),
            "by_provider": rounded(tables["provider"]), "top_jobs": top,
            "cycle": rep.get("cycle") or {}, "budget_mode": rep.get("budget_mode") or ac.budget_mode(), "model_policy": ac.model_policy()}


def render(r: dict[str, Any]) -> str:
    out = [f"AI spend {r['from']} to {r['to']} ({r['days']} Eastern days): ${r['total_usd']:.2f} in {r['calls']} calls, "
           f"${r['avg_per_day_usd']:.2f} a day; policy {r['model_policy']}, budget {r['budget_mode']}"]
    out.append("by day:      " + ", ".join(f"{d[5:]} ${v:.2f}" for d, v in r["by_day"].items()))
    for key in ("group", "provider", "model"):
        out.append(f"by {key}:".ljust(13) + (", ".join(f"{k} ${v:.2f}" for k, v in r[f"by_{key}"].items()) or "none"))
    out.append("top jobs:")
    for t in r["top_jobs"]:
        out.append(f"  {t['job'][:34]:<34} ${t['usd']:>7.2f}  {t['calls']:>5} calls  ${t['avg_per_call_usd']:.4f}/call")
    if not r["top_jobs"]:
        out.append("  none")
    cyc = r.get("cycle") or {}
    if cyc:
        out.append(f"cycle {str(cyc.get('start'))[:10]} to {str(cyc.get('end'))[:10]}: ${float(cyc.get('spent_usd') or 0):.2f} of "
                   f"${float(cyc.get('cap_usd') or 0):.2f}; paced daily cap ${float(cyc.get('paced_daily_cap_usd') or 0):.2f}, "
                   f"{cyc.get('days_left')} days left" + ("; USED UP" if cyc.get("used_up") else ""))
    return "\n".join(out)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="AI spend by day, group, job, model and provider (read-only)")
    ap.add_argument("--days", type=int, default=7)
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args(argv)
    r = report(a.days)
    print(json.dumps(r, indent=2) if a.json else render(r))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
