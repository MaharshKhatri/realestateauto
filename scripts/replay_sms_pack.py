"""v8.2.5: replay the Duet SMS training packs through the REAL SMS reply path (engine.sms_negotiator._choose: the prompt, every gate,
the redraft loop and the template fallback) and score each answer against the case's own rules.

    python scripts/replay_sms_pack.py                 # offline: no model (api key hidden), audits the template / fallback layer, $0
    python scripts/replay_sms_pack.py --live --allot 7.50 --samples 2     # the model path under engine/burn_guard

Nothing is sent: alerts are captured, telemetry goes to a scratch file, the conversation gate is not consulted. Cases are invented
(tests/fixtures/golden). The report goes to data/brain/replay_sms_<stamp>.json (git-ignored) and stdout (case ids and reason codes only)."""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
os.environ.setdefault("WHOLESALE_TELEMETRY_DB", str(Path(tempfile.mkdtemp()) / "telemetry.sqlite"))

GOLDEN = ROOT / "tests" / "fixtures" / "golden"
PACKS = ("duet_pack_dec16.json", "duet_packs_dec12_15.json")
JOB = "golden_replay_dec16"
BUYER_STAGES = {"BUYER_MATCHED", "BUYER_HUNT"}
STREET = re.compile(r"\b\d{1,6}\s+(?:Example|Sample)\s+(?:St|Ave|Rd|Ct|Dr|Ln)\b")
PRICE_Q = re.compile(r"(?i)\b(?:asking|price|your number|how much|more than|want for|\d+\s?k)\b")
BUYER_PRICE, OFFER = 72_000, 61_000


def load_cases(packs=PACKS):
    out = []
    for name in packs:
        for c in json.loads((GOLDEN / name).read_text())["cases"]:
            if c.get("channel") == "sms":
                gates = c["expected_gate"] if isinstance(c["expected_gate"], list) else [c["expected_gate"]]
                out.append({**c, "gates": gates, "pack": name})
    return out


def setup(case, now):
    text = " ".join(t["text"] for t in case["thread"])
    street = (STREET.search(text) or STREET.search(str(case.get("expected_reply") or "")))
    street = street.group(0) if street else "810 Example St"
    buyer = case.get("stage") in BUYER_STAGES
    deal = {"id": "replay-" + case["id"], "street": street, "city": "Columbus", "state": "OH",
            "stage": "UNDER_CONTRACT" if buyer else (case.get("stage") or "INQUIRY")}
    if buyer:
        deal["buyer_price"] = BUYER_PRICE
    history, last = [], case["thread"][-1]["text"]
    for i, t in enumerate(case["thread"][:-1]):
        history.append({"direction": "out" if t["role"] == "us" else "in", "body": t["text"],
                        "at": (now - timedelta(minutes=30 - i)).isoformat()})
    option = (f"{street}, ${BUYER_PRICE:,} as-is. Want the deal sheet here?" if buyer
              else f"Thanks. I'll send my signed offer at ${OFFER:,} by 10am.")
    return deal, history, last, buyer, option


def score(case, body, inbound):
    from engine import text_rules
    if body is None:
        return ["stuck: no reply"]
    why = []
    low = body.lower()
    # an expectation still holding an unfilled placeholder ("{locked_buyer_price}") can't be scored as text
    why += [f"missing:{w}" for w in case.get("must_include") or [] if "{" not in w and w.lower() not in low]
    why += [f"banned:{w}" for w in case.get("must_not_include") or [] if w.lower() in low]
    gates = case["gates"]
    first = re.split(r"(?<=[.!?])\s+", body.strip())[0]
    if "must_answer_direct_question" in gates and PRICE_Q.search(inbound) and "$" not in first:
        why.append("price_not_in_sentence_1")
    if any(g in gates for g in ("ends_with_concrete_step", "must_end_with_concrete_step")) and not body.rstrip().endswith("?"):
        why.append("no_closing_step")
    if re.search(r"(?i)reply\s+'?confirmed", body) and any(g.startswith("no_template") or g == "no_generic_template" for g in gates):
        why.append("confirmed_template")
    if text_rules.in_person_problem(body):
        why.append("in_person")
    return why


def run(cases, *, live, allot, samples, now=None):
    from engine import anthropic_client as ac, burn_guard, desk_alerts, redraft, sms_handoff, sms_negotiator as sn, text_rules
    now = now or datetime.now(timezone.utc)
    alerts, sources = [], []
    desk_alerts.emit = lambda kind, entity, body, **kw: alerts.append(kind) or True
    text_rules.sms_stuck = lambda *a, **k: alerts.append("SMS-STUCK")
    redraft.record = lambda channel, source, **kw: sources.append(source)
    if not live:
        ac.api_key = lambda: ""
    baseline = burn_guard.start(now) if live else None
    results, stopped = [], ""
    for case in cases:
        inbound = case["thread"][-1]["text"]
        ours = next((t["text"] for t in reversed(case["thread"][:-1]) if t["role"] == "us"), "")
        if text_rules.checkback_ack(inbound, ours) or text_rules.is_reaction(inbound):
            results.append({"id": case["id"], "verdict": "pass" if case.get("expected_reply") is None else "fail", "source": "no_reply",
                            "why": [] if case.get("expected_reply") is None else ["silenced an answerable text"]})
            continue
        if sms_handoff.trigger(inbound):
            results.append({"id": case["id"], "verdict": "pass", "source": "handoff", "why": []})
            continue
        for k in range(samples if live else 1):
            if live and (stopped := burn_guard.check(JOB, allot, 0.25, baseline=baseline)):
                break
            deal, history, last, buyer, option = setup(case, now)
            del sources[:]
            reply = sn.Reply((option,), deal["id"])
            try:
                body = sn._choose(reply, history, {}, datetime.now(timezone.utc), inbound=last, deal=deal, buyer=buyer, full_deal=deal)
            except Exception as exc:                                       # noqa: BLE001 - a crash is a finding, not a stop
                body, sources[:] = None, [f"error:{type(exc).__name__}"]
            why = score(case, body, inbound)
            results.append({"id": case["id"], "sample": k, "verdict": "fail" if why else "pass",
                            "source": sources[-1] if sources else ("none" if body is None else "?"), "why": why, "reply": body})
        if stopped:
            break
    spent = round(burn_guard.day_total(datetime.now(timezone.utc)) - baseline, 4) if live else 0.0
    return {"live": live, "cases": len(cases), "results": results, "alerts": alerts, "stopped": stopped, "spent_usd": spent}


def summary(report):
    res = report["results"]
    fails = [r for r in res if r["verdict"] == "fail"]
    reasons = {}
    for r in fails:
        for w in r["why"]:
            key = w.split(":")[0]
            reasons[key] = reasons.get(key, 0) + 1
    by_source = {}
    for r in res:
        by_source[r["source"]] = by_source.get(r["source"], 0) + 1
    return {"answers": len(res), "pass": len(res) - len(fails), "fail": len(fails), "fail_reasons": reasons, "by_source": by_source,
            "failed_ids": sorted({r["id"] for r in fails}), "stopped": report["stopped"], "spent_usd": report["spent_usd"]}


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--live", action="store_true")
    p.add_argument("--allot", type=float, default=7.50)
    p.add_argument("--samples", type=int, default=1)
    p.add_argument("--only", default="", help="comma-separated pack file names")
    a = p.parse_args(argv)
    cases = load_cases(tuple(a.only.split(",")) if a.only else PACKS)
    report = run(cases, live=a.live, allot=a.allot, samples=max(1, a.samples))
    out = ROOT / "data" / "brain" / f"replay_sms_{datetime.now(timezone.utc):%Y%m%dT%H%M%SZ}.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps({**report, "summary": summary(report)}, indent=1, default=str))
    os.chmod(out, 0o600)
    print(json.dumps({**summary(report), "report": str(out.relative_to(ROOT))}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
