"""v6.3 / v6.4 STEP 0B.8: the AI spend picture, one function for the digest header ([CEO-BRIEF], [DESK-DIGEST], [AUTOPILOT-DAILY]), the /desk field
`ai_spend` and scripts/ai_spend_report.py.

  today against the paced daily cap; cycle-to-date against the cycle cap; replies by source today (template / haiku / sonnet / gemini_paid / queue);
  the top 3 jobs today; spend by provider (cycle to date); days of credit left at the 7-day average.

Counts and dollars only: no e-mail, phone or street ever appears here.
"""
from __future__ import annotations

import re
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from typing import Any

SOURCES = ("template", "rules", "haiku", "sonnet", "gemini_paid", "manual", "other", "queue")  # v7.3: rules / manual were dropped (always 0)


def _reply_sources(now: datetime) -> dict[str, int]:
    """Replies sent today by who wrote them (telemetry script_variant "...;source=X") plus drafts queued for the operator today."""
    out = {k: 0 for k in SOURCES}
    from engine import anthropic_client as ac, telemetry
    day = ac.et_day(now)
    con = telemetry.connect_ro()
    if con is not None:
        try:
            for (variant, ts) in con.execute("SELECT script_variant, event_ts FROM events WHERE event_type='send' AND script_variant LIKE 'reply:%'"):
                try:
                    when = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
                except ValueError:
                    continue
                if ac.et_day(when) != day:
                    continue
                m = re.search(r";source=([a-z_]+)", str(variant or ""))
                src = m.group(1) if m else ("manual" if str(variant or "").startswith("reply:manual") else "other")
                out[src if src in out else "other"] += 1
        finally:
            con.close()
    try:
        from engine import auto_negotiator
        for item in auto_negotiator.load_approvals().get("items", []):
            created = str(item.get("created") or item.get("date") or "")
            if item.get("status") == "pending" and created[:10] and ac.et_day(datetime.fromisoformat(created.replace("Z", "+00:00"))) == day:
                out["queue"] += 1
    except Exception:                                                # noqa: BLE001 - the queue file may not exist on this machine
        pass
    return out


SMS_SOURCES = ("ai", "ai_redraft", "template", "human", "none")


def _sms_sources(now: datetime) -> dict[str, int]:
    """v7.2 (Dec 11: $2.88 of SMS model spend showed as "replies today: template 0, haiku 0 ..."): texts answered today by source,
    from the reply_outcomes table every SMS draft records (ai / ai_redraft / template, human = waited on the operator, none = stuck)."""
    out = {k: 0 for k in SMS_SOURCES}
    from engine import anthropic_client as ac, telemetry
    day = ac.et_day(now)
    for row in telemetry.final_outcomes(telemetry.reply_outcomes_since(now - timedelta(hours=30))):   # v7.3: one per message
        if str(row.get("channel") or "") != "sms":
            continue
        try:
            when = datetime.fromisoformat(str(row.get("event_ts")).replace("Z", "+00:00"))
        except ValueError:
            continue
        if ac.et_day(when) == day and row.get("source") in out:
            out[str(row["source"])] += 1
    return out


def summary(now: datetime | None = None) -> dict[str, Any]:
    from engine import anthropic_client as ac
    now = now or datetime.now(timezone.utc)
    rep = ac.budget_report(now)
    events = ac.raw_events()
    day = ac.et_day(now)
    jobs: dict[str, float] = defaultdict(float)
    week: dict[str, float] = defaultdict(float)
    week_start = (now - timedelta(days=7)).timestamp()
    for e in events:
        cost = float(e.get("cost") or 0)
        if e.get("day") == day:
            jobs[str(e.get("job") or "?")] += cost
        if float(e.get("ts") or 0) >= week_start:
            week[str(e.get("day") or "")] += cost
    avg7 = sum(week.values()) / 7.0
    cyc = rep.get("cycle") or {}
    left = max(0.0, float(cyc.get("cap_usd") or rep.get("sprint_cap_usd") or 0) - float(cyc.get("spent_usd") or rep.get("sprint_usd") or 0))
    out = {"today_usd": rep["today_usd"], "daily_cap_usd": rep["daily_cap_usd"], "cycle_spent_usd": cyc.get("spent_usd", rep.get("sprint_usd")),
           "cycle_cap_usd": cyc.get("cap_usd", rep.get("sprint_cap_usd")), "cycle_end": cyc.get("end", rep.get("credit_expires_et")),
           "by_provider": cyc.get("by_provider") or rep.get("spend_by_provider") or {},
           "top_jobs": [{"job": k, "usd": round(v, 4)} for k, v in sorted(jobs.items(), key=lambda kv: -kv[1])[:3]],
           "replies_by_source": _reply_sources(now), "texts_by_source": _sms_sources(now), "avg_7d_usd": round(avg7, 4),
           "days_of_credit_left": round(left / avg7, 1) if avg7 > 0 else None, "model_policy": ac.model_policy(), "budget_mode": ac.budget_mode()}
    return out


def lines(now: datetime | None = None) -> list[str]:
    try:
        s = summary(now)
    except Exception:                                                # noqa: BLE001 - a digest never fails on the ledger
        return ["AI SPEND: ledger unreadable"]
    src = s["replies_by_source"]
    days = f"{s['days_of_credit_left']:.0f} days of credit left at the 7-day average (${s['avg_7d_usd']:.2f}/day)" if s["days_of_credit_left"] is not None else "no spend in 7 days"
    return [f"AI SPEND: ${s['today_usd']:.2f} of ${s['daily_cap_usd']:.2f} today; cycle ${float(s['cycle_spent_usd'] or 0):.2f} of ${float(s['cycle_cap_usd'] or 0):.2f} "
            f"(ends {str(s['cycle_end'])[:10]})",
            "  e-mail replies today: " + ", ".join(f"{k.replace('_', ' ')} {src[k]}" for k in SOURCES),
            "  texts today: " + ", ".join(f"{k.replace('_', ' ')} {n}" for k, n in (s.get("texts_by_source") or {}).items()),
            "  top jobs today: " + (", ".join(f"{j['job']} ${j['usd']:.2f}" for j in s["top_jobs"]) or "none"),
            "  by provider (cycle): " + (", ".join(f"{k} ${v:.2f}" for k, v in sorted(s["by_provider"].items())) or "none"),
            "  " + days + f"; policy {s['model_policy']}"]
