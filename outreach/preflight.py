"""Read-only probes. Network access is opt-in. No call made on import."""

import base64
import json
import re
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from uuid import UUID

import httpx

from . import MARKETS, PRIMARY, TARGETS
from .legacy import point
from .policy import DISPATCH


def config(path):
    params = json.loads(path.read_text())
    mail = params["mailboxes"]
    if (
        len(mail) != 11
        or len({point("email", m["address"]) for m in mail}) != 11
        or {m["id"] for m in mail} != {PRIMARY, *(f"pool{i}" for i in range(1, 11))}
    ):
        raise ValueError("Expected a primary and ten unique pool identities")
    for box in mail:
        if not re.fullmatch(r"[^@\s]+@[A-Za-z0-9.-]+\.[a-zA-Z]+", box["address"]):
            raise ValueError("Invalid mailbox")
        if box["id"] == PRIMARY and (
            box["operator_hold"] is not True or box["historical_daily_cap"] != 0
        ):
            raise ValueError("Primary hold must remain in force")
        if (
            type(box["operator_hold"]) is not bool
            or type(box["historical_daily_cap"]) is not int
            or not 0 <= box["historical_daily_cap"] <= 500
        ):
            raise ValueError("Invalid mailbox cap or hold")
    t = params["telnyx"]
    if str(UUID(t["profile_id"])) != t["profile_id"] or not re.fullmatch(
        r"\+1[0-9]{10}", t["number"]
    ):
        raise ValueError("Invalid profile or number")
    if len(base64.b64decode(t["public_key"], validate=True)) != 32:
        raise ValueError("Invalid verification key length")
    if not t["webhook"].startswith("https://"):
        raise ValueError("Expected HTTPS webhook")
    return params


def lookup_dns(name, rrtype):
    # HTTPS avoids reliance on UDP inside restricted containers. No credentials.
    try:
        r = httpx.get(
            "https://dns.google/resolve",
            params={"name": name, "type": rrtype},
            timeout=8,
        )
        r.raise_for_status()
        response = r.json()
        if response["Status"] == 3:
            return []
        if response["Status"] != 0 or response.get("TC"):
            return None
        code = {"TXT": 16, "MX": 15}[rrtype]
        return [
            x["data"].replace('" "', "").strip('"')
            for x in response.get("Answer", [])
            if x["type"] == code
        ]
    except (httpx.HTTPError, KeyError, ValueError, TypeError):
        return None


def dns(
    domain, query=lookup_dns, selectors=("google", "default", "selector1", "selector2")
):
    def one(item):
        name, kind = item
        return query(name, kind)

    jobs = [(domain, "MX"), (domain, "TXT"), ("_dmarc." + domain, "TXT")]
    jobs.extend((s + "._domainkey." + domain, "TXT") for s in selectors)
    with ThreadPoolExecutor(max_workers=6) as pool:
        mx, txt, dm, *dk = pool.map(one, jobs)

    def records(rows, pattern):
        if rows is None:
            return None
        return [s for s in rows if re.match(pattern, s, re.IGNORECASE)]

    spf = records(txt, r"^v=spf1(?:\s|$)")
    dmarc = records(dm, r"^v=DMARC1\s*;")
    positive = [
        s
        for s, rows in zip(selectors, dk)
        if any(re.search(r"(?:^|;)\s*p\s*=\s*[a-zA-Z0-9+/]{12}", r) for r in rows or [])
    ]
    return {
        "mx": mx,
        "spf": spf,
        "dmarc": dmarc,
        "dkim_selectors_checked": list(selectors),
        "dkim_public_key_seen": positive,
        "dns_errors": [
            name for (name, kind), rows in zip(jobs, [mx, txt, dm, *dk]) if rows is None
        ],
        "signing_and_alignment": "unverified",
    }


def provider_check(t, get):
    from .telnyx import probe

    return {**probe(t, get), "live_send_permitted": False}


def local_holds(root):
    path = root / "data/overnight_drops/mailbox_holds.json"
    if not path.is_file():
        return "missing"
    try:
        data = json.loads(path.read_text())
        if not isinstance(data, dict):
            return "invalid"
        return (
            "present"
            if PRIMARY in data and isinstance(data[PRIMARY], str)
            else "not_confirmed"
        )
    except (OSError, ValueError):
        return "invalid"


def preflight(params, root, *, public_dns=False, provider=False):
    mail = params["mailboxes"]
    t = params["telnyx"]
    domains = sorted({m["address"].split("@")[1] for m in mail} - {"gmail.com"})
    current = {"checked": False, "reason": "no_authenticated_check"}
    if provider:
        from .telnyx import probe, profile

        try:
            live = profile()
            if not all(
                live[k] == t[k] for k in ("profile_id", "number", "webhook", "name")
            ):
                raise ValueError()
            current = probe(live)
        except (ValueError, TypeError, KeyError):
            current["reason"] = "missing_or_mismatched_environment"
    paths = [
        "state/sms_compliance.db",
        "state/telnyx_campaign.json",
        "wholesaling.db",
        "config/settings.local.yaml",
        "data/overnight_drops/mailbox_holds.json",
        "data/overnight_drops/national_send_state.json",
        "data/overnight_drops/do_not_contact.json",
    ]
    return {
        "as_of": datetime.now(UTC).isoformat(),
        "scope": "local_checkout",
        "checkout_primary_hold_file_entry": local_holds(root),
        "live_send_permitted": False,
        "markets": list(MARKETS),
        "internal_daily_workload": TARGETS,
        "business_day_dispatch": DISPATCH,
        "historical_email_application_cap": sum(
            m["historical_daily_cap"] for m in mail
        ),
        "mailboxes": [
            {
                "id": m["id"],
                "historical_cap": m["historical_daily_cap"],
                "domain": m["address"].split("@")[1],
                "state": "operator_hold" if m["operator_hold"] else "unverified",
                "auth": "unverified",
                "live_cap": 0,
            }
            for m in mail
        ],
        "dns": {d: dns(d) if public_dns else "unchecked" for d in domains},
        "checkout_files_present": {f: (root / f).is_file() for f in paths},
        "telnyx": {
            "number_ending": t["number"][-4:],
            "reported_balance_cents": t["reported_balance_cents"],
            "monthly_cap_cents": t["monthly_cap_cents"],
            "spend_enabled_cents": 0,
            "current": current,
        },
        "missing_evidence": [
            "current release and ownership",
            "current holds and restriction completeness",
            "authenticated mailbox checks and alignment",
            "per-recipient eligibility",
            "row-level reconciliation",
            "current cost and budget approval",
            "historical quality review",
            "live release authority",
        ],
    }
