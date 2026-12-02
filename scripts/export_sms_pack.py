#!/usr/bin/env python3
"""Dec 2 SMS copy-paste pack and e-mail-ready export from data/dec2_verified_ready.json (read-only: sends, queues and releases nothing).

1. Buyers: rows with outreach_class SIGNED_DEALS_ONLY are filtered out of the buyer export (they hear about signed deals only), as is any
   buyer already e-mailed, already in the partner queue or on a stop list. Listings: the operator's already-active warm listings, and any
   listing with a thread-ledger mark or an e-mail already sent about its street, are flagged SKIP_COLD_ALREADY_ACTIVE.
2. state/sms_copy_paste_pack.md: one ready-to-copy 1-to-1 text per sms_only_listings row that passes, highest priority first, each
   leading with the EMD / inspection terms. Indiana texts open with the IC 32-21-16.5-4 lines the e-mail sender uses
   (engine/send_state_gate.disclosure_lines); Ohio rows carry the R.C. 5301.95 note (a standalone 12-pt disclosure before any purchase
   agreement, never in the text). Every text must pass the sender's own state gate as a listing inquiry, or it is held back with the reason.
3. state/email_ready_export.json (net-new safe listings and buyers, the ready texts, every skip with its flag and reason) and a
   12-line summary on stdout.

The operator sends each text by hand. Both outputs hold agent phones and e-mails: keep them out of git.

The warm list is not written out in this file (tests/test_pii_and_spread_guard.py forbids live deal streets in scripts/): the six
listings named on 2026-12-02 are SHA-256 prefixes of their "number street-word" key, the guard test's own convention. Add more with
--warm "12 Example Ave" (repeatable) or a git-ignored <drops>/warm_active_listings.json ({"streets": [...]}).

Prior contact is read from the sender's local records in --drops (send state, send log, deal and partner queues, thread ledger,
do-not-contact file). The VM has been the record since 2026-11-29: copy its data/overnight_drops and pass --drops for a current check.
The VM's sender re-checks Gmail Sent before any e-mail goes either way.

    .venv/bin/python scripts/export_sms_pack.py [--warm "12 Example Ave"] [--drops DIR] [--source FILE]
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import subprocess
import sys
from collections import Counter
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(ROOT))

import national_autopilot as na  # noqa: E402
from engine import send_state_gate as ssg  # noqa: E402

ET = ZoneInfo("America/New_York")
SOURCE = ROOT / "data" / "dec2_verified_ready.json"
DROPS = ROOT / "data" / "overnight_drops"
PACK = ROOT / "state" / "sms_copy_paste_pack.md"
EXPORT = ROOT / "state" / "email_ready_export.json"
WARM_FILE = "warm_active_listings.json"

EMD_LEAD = "$500-$1,000 refundable EMD within 3 business days + 10-business-day inspection"
SIGNED_ONLY = "SIGNED_DEALS_ONLY"
SKIP_ACTIVE = "SKIP_COLD_ALREADY_ACTIVE"
SKIP_EMAILED = "SKIP_AGENT_ALREADY_EMAILED"
SKIP_QUEUED = "SKIP_ALREADY_QUEUED"
SKIP_STOP = "SKIP_STOP_LIST"
SKIP_GATE = "SKIP_STATE_GATE"
SKIP_PHONE = "SKIP_NO_TEXTABLE_PHONE"
SKIP_SAME = "SKIP_SAME_AGENT_PHONE"

# sha256("njw-warm:" + street_key(street))[:16] of the six already-active warm listings the operator named on 2026-12-02.
WARM_HASHES = frozenset({
    "e2e06d09adc1a6f7", "479662d462ea3b03", "536fbf53131dd2e2",
    "07f5646b53e3e82d", "f64e99acab421945", "c2726378dec67911",
})

DIRECTIONS = {"n", "s", "e", "w", "ne", "nw", "se", "sw", "north", "south", "east", "west"}
EMAIL_RE = re.compile(r"[\w.+'-]+@[\w-]+(?:\.[\w-]+)+")
PHONE_RE = re.compile(r"(?:\+?1[\s.-]*)?\(?(\d{3})\)?[\s.-]*(\d{3})[\s.-]*(\d{4})")
NOT_SENT = {"failed", "error", "refused", "skipped", "cancelled"}   # any other send record counts as contact (a "sending" intent included)
NOT_A_PERSON = re.compile(r"(?i)\b(?:team|group|realty|real estate|properties|homes|llc|inc|associates|partners|office)\b")
COMPANY_NOISE = {"llc", "inc", "co", "corp", "ltd", "the", "and", "of"}
TENANT = re.compile(r"(?i)tenant|leased|sec[- ]?8")
COMPLIANCE = {
    "IN": "Indiana: the IC 32-21-16.5-4 lines open the text (checked with the sender's state gate); keep them first and word for word.",
    "OH": "Ohio: nothing extra in the text; the seller gets the standalone R.C. 5301.95 disclosure (one page, 12-pt bold) before any purchase agreement.",
}
# (label, points, pattern on SellerType_Signal): motivation words in the scout's seller-type column, at most 20 points in all.
SIGNALS = (
    ("vacant", 6, r"\bvacant\b"),
    ("as-is / rehab", 5, r"as[- ]is|fixer|rehab|handyman|gutted|\btlc\b|investor special"),
    ("contract fell through", 5, r"fallout"),
    ("tired landlord", 4, r"tired landlord"),
    ("long-held / estate", 4, r"estate|inherited|original owner|\d+-yr owner|\b19\d\d owner"),
    ("stale / price cuts", 3, r"\bstale\b|price cuts?"),
)


def street_key(text: Any) -> str:
    """"381 S Wheatland Ave" / "381 s wheatland" -> "381 wheatland": the house number and the first street word, no direction."""
    toks = na.normalize_street(str(text or "")).split()
    if not toks or not toks[0][:1].isdigit():
        return ""
    words = [t for t in toks[1:] if t not in DIRECTIONS and not t.isdigit()]
    return f"{toks[0]} {words[0]}" if words else toks[0]


def warm_hash(key: str) -> str:
    return hashlib.sha256(f"njw-warm:{key}".encode()).hexdigest()[:16]


def emails_in(cell: Any) -> list[str]:
    return [e.lower() for e in EMAIL_RE.findall(str(cell or ""))]


def money(cell: Any) -> int | None:
    """The first dollar figure in a cell ("$250,000-$275,000" -> 250000, "$95.9K" -> 95900)."""
    m = re.search(r"\$?\s*(\d[\d,]*(?:\.\d+)?)\s*([kKmM]?)\b", str(cell or ""))
    if not m:
        return None
    value = float(m.group(1).replace(",", "")) * {"k": 1e3, "m": 1e6}.get(m.group(2).lower(), 1)
    return int(value) or None


def first_int(cell: Any) -> int:
    m = re.search(r"\d+", str(cell or ""))
    return int(m.group()) if m else 0


def market(row: dict[str, Any]) -> tuple[str, str]:
    """("Cincinnati", "OH") from "Cincinnati, OH"; the state is "" unless it is a two-letter code (the state gate then refuses)."""
    parts = [p.strip() for p in str(row.get("Market") or "").split(",")]
    st = parts[-1].upper() if len(parts) > 1 else ""
    return parts[0], (st if re.fullmatch(r"[A-Z]{2}", st) else "")


def zip5(row: dict[str, Any]) -> str:
    m = re.search(r"\b\d{5}\b", str(row.get("ZIP") or ""))
    return m.group() if m else ""


def first_name(name: Any) -> str:
    """The agent's first name for the greeting; "there" for a team, office or anything that isn't plainly a person's name."""
    raw = re.sub(r"\(.*?\)", " ", str(name or "")).split(",")[0].strip()
    tok = re.split(r"[\s/&]+", raw)[0].strip(".") if raw else ""
    if (not tok or NOT_A_PERSON.search(raw) or tok.lower() in {"the", "mr", "mrs", "ms", "dr"} or len(tok) < 2
            or not tok.replace("-", "").replace("'", "").isalpha()):
        return "there"
    return tok.capitalize() if tok.isupper() or tok.islower() else tok


def textable_phone(cell: Any) -> tuple[str, str]:
    """(display, ten digits) of the first number in the cell that isn't labeled a fax; ("", "") when there is none."""
    text, prev = str(cell or ""), 0
    for m in PHONE_RE.finditer(text):
        label, after, prev = text[prev:m.start()].lower(), text[m.end():m.end() + 8].lower(), m.end()
        if "fax" in label or re.match(r"\s*\(?\s*f(?:ax)?\b", after):
            continue
        d = "".join(m.groups())
        return f"({d[:3]}) {d[3:6]}-{d[6:]}", d
    return "", ""


def phone10(value: Any) -> str:
    d = re.sub(r"\D", "", str(value or ""))
    return d[1:] if len(d) == 11 and d.startswith("1") else d


def company_tokens(name: Any) -> frozenset[str]:
    words = re.findall(r"[a-z0-9]+", re.sub(r"\(.*?\)", " ", str(name or "").lower()))
    return frozenset(w for w in words if w not in COMPANY_NOISE)


def rel(path: Path) -> str:
    try:
        return str(path.resolve().relative_to(ROOT))
    except ValueError:
        return str(path)


def read_json(path: Path, default: Any) -> Any:
    """Missing file -> default; an unreadable one stops the run (a corrupt send record must never read as "nobody was contacted")."""
    try:
        return json.loads(path.read_text())
    except FileNotFoundError:
        return default
    except (OSError, ValueError) as exc:
        raise SystemExit(f"export_sms_pack: can't read {rel(path)} ({exc.__class__.__name__}); fix it or pass --drops") from exc


class Records:
    """Who the sender has already written to, queued, marked or been told to stop contacting (the local copies in `drops`)."""

    def __init__(self, drops: Path) -> None:
        files = {name: drops / name for name in ("national_send_state.json", "chat3_send_log.json", "national_send_queue.json",
                                                  "partner_outreach_queue.json", "thread_status.json", "do_not_contact.json")}
        self.found = sorted(name for name, path in files.items() if path.exists())
        state = read_json(files["national_send_state.json"], {})
        log = read_json(files["chat3_send_log.json"], {})
        deals = read_json(files["national_send_queue.json"], {})
        partners = read_json(files["partner_outreach_queue.json"], {})
        threads = read_json(files["thread_status.json"], {})
        dnc_file = read_json(files["do_not_contact.json"], [])

        sends = [s for s in list(state.get("sends") or []) + list(log.get("sends") or [])
                 if isinstance(s, dict) and str(s.get("status") or "sent").lower() not in NOT_SENT]
        self.sent_to = {e for s in sends for e in emails_in(s.get("to"))}
        self.sent_domains = {e.rsplit("@", 1)[1] for e in self.sent_to}
        self.sent_streets: dict[str, str] = {}
        for s in sends:
            if street_key(s.get("street")):
                self.sent_streets.setdefault(street_key(s.get("street")), str(s.get("timestamp") or "")[:10])
        self.subjects = [(str(s.get("subject") or ""), str(s.get("timestamp") or "")[:10]) for s in sends]
        stamps = [str(s.get("timestamp") or "")[:10] for s in sends]
        self.through = max((t for t in stamps if re.fullmatch(r"\d{4}-\d{2}-\d{2}", t)), default="")

        self.threads = {street_key(k): str(v.get("status")) for k, v in (threads.items() if isinstance(threads, dict) else [])
                        if isinstance(v, dict) and street_key(k) and str(v.get("status") or "") in na.THREAD_STATUSES}

        self.deal_streets: dict[str, str] = {}
        self.deal_to: dict[str, str] = {}
        for it in (deals.get("items") if isinstance(deals, dict) else deals) or []:
            if isinstance(it, dict):
                status = str(it.get("status") or "queued")
                if street_key(it.get("street") or it.get("address")):
                    self.deal_streets.setdefault(street_key(it.get("street") or it.get("address")), status)
                for e in emails_in(it.get("to")):
                    self.deal_to.setdefault(e, status)

        self.partner_to: dict[str, str] = {}
        self.partner_companies: dict[frozenset[str], str] = {}
        for it in (partners.get("items") if isinstance(partners, dict) else partners) or []:
            if isinstance(it, dict):
                status = str(it.get("status") or "queued")
                for e in emails_in(it.get("to")):
                    self.partner_to.setdefault(e, status)
                if company_tokens(it.get("company")):
                    self.partner_companies.setdefault(company_tokens(it.get("company")), status)

        listed = list(state.get("do_not_contact") or []) + list(dnc_file if isinstance(dnc_file, list) else (dnc_file or {}).get("emails") or [])
        self.stopped = {str(x).strip().lower() for x in listed}
        bounced = state.get("bounced") or {}
        self.stopped |= {str(x).strip().lower() for x in (bounced.keys() if isinstance(bounced, dict) else bounced)}
        phones = state.get("do_not_contact_phones") or []
        self.stopped_phones = {phone10(p) for p in (phones.keys() if isinstance(phones, dict) else phones)} - {""}

    def stopped_email(self, email: str) -> bool:
        return email in self.stopped or ("@" + email.rsplit("@", 1)[-1]) in self.stopped

    def street_sent(self, key: str, full: str) -> str | None:
        """The date an e-mail already went about this street ("" when undated), or None."""
        if key and key in self.sent_streets:
            return self.sent_streets[key]
        for subject, when in self.subjects:
            if (full and na.street_in(subject, full)) or (key and na.street_in(subject, key)):
                return when
        return None


def listing_check(row: dict[str, Any], rec: Records, warm_keys: set[str]) -> tuple[str, str] | None:
    """Why this listing gets no cold touch (flag, reason), or None."""
    key, full = street_key(row.get("Address")), na.normalize_street(str(row.get("Address") or ""))
    if key and (key in warm_keys or warm_hash(key) in WARM_HASHES):
        return SKIP_ACTIVE, "operator's warm list (already active)"
    if key in rec.threads:
        return SKIP_ACTIVE, f"thread ledger: {rec.threads[key]}"
    when = rec.street_sent(key, full)
    if when is not None:
        return SKIP_ACTIVE, "this street was already e-mailed" + (f" ({when})" if when else "")
    _, digits = textable_phone(row.get("Agent_Phone"))
    if any(rec.stopped_email(e) for e in emails_in(row.get("Agent_Verified_Email"))) or (digits and digits in rec.stopped_phones):
        return SKIP_STOP, "the agent's e-mail or phone is on the do-not-contact / bounce list"
    if key in rec.deal_streets:
        return SKIP_QUEUED, f"this street is already in the deal queue (status {rec.deal_streets[key]})"
    return None


def email_agent_check(row: dict[str, Any], rec: Records) -> tuple[str, str] | None:
    """For the e-mail export only: the sender sends one cold opener per agent address, so an agent already written to or queued isn't net-new."""
    es = emails_in(row.get("Agent_Verified_Email"))
    if any(e in rec.sent_to for e in es):
        return SKIP_EMAILED, "the agent's e-mail was already written to (another listing)"
    queued = [rec.deal_to[e] for e in es if e in rec.deal_to]
    if queued:
        return SKIP_QUEUED, f"the agent's e-mail is already in the deal queue for another listing (status {queued[0]})"
    return None


def buyer_check(row: dict[str, Any], rec: Records) -> tuple[str, str] | None:
    if str(row.get("outreach_class") or "").strip().upper() == SIGNED_ONLY:
        return SIGNED_ONLY, "signed deals only: never in a cold buyer export"
    es = emails_in(row.get("Verified_Email"))
    if any(rec.stopped_email(e) for e in es):
        return SKIP_STOP, "e-mail on the do-not-contact / bounce list"
    if any(e in rec.sent_to for e in es):
        return SKIP_EMAILED, "already e-mailed"
    if ({e.rsplit("@", 1)[1] for e in es} - na.FREE_MAIL) & rec.sent_domains:
        return SKIP_EMAILED, "someone at this company's domain was already e-mailed"
    for e in es:
        if e in rec.partner_to:
            return SKIP_QUEUED, f"already in the partner queue (status {rec.partner_to[e]})"
    toks = company_tokens(row.get("Contact_or_Company"))
    for company, status in rec.partner_companies.items():
        if (len(company) >= 2 or any(len(w) >= 6 for w in company)) and company <= toks:
            return SKIP_QUEUED, f"this company is already in the partner queue (status {status})"
    return None


def priority(row: dict[str, Any]) -> tuple[int, str]:
    """Explainable rank: discount to the conservative ARV (+10 under 70%), days on market, price cuts, seller-type words."""
    ask, arv = money(row.get("AskingPrice")), money(row.get("Estimated_Conservative_ARV"))
    dom, cuts = first_int(row.get("DOM")), first_int(row.get("PriceCutCount"))
    score, why = 0.0, []
    if ask and arv:
        ratio = ask / arv
        score += max(-20.0, min(50.0, (1 - ratio) * 100))
        why.append(f"ask {ratio:.0%} of conservative ARV")
        if ratio <= 0.70:
            score += 10
            why.append("clears the 70% rule")
    else:
        why.append("no ask / ARV figure")
    score += min(dom, 180) / 6 + min(cuts * 5, 20)
    why.append(f"{dom} days on market, {cuts} price cut{'' if cuts == 1 else 's'}")
    low = str(row.get("SellerType_Signal") or "").lower()
    hits = [(label, pts) for label, pts, pattern in SIGNALS if re.search(pattern, low)]
    score += min(sum(pts for _, pts in hits), 20)
    if hits:
        why.append("signals: " + ", ".join(label for label, _ in hits))
    return round(score), "; ".join(why)


def signer(rules: Any) -> str:
    """The operator's legal name, from the statutory-disclosure rule (config/state_profiles.yaml send_gate.required_disclosures)."""
    names = [d.legal_name for d in rules.required.values() if getattr(d, "legal_name", "")]
    if not names:
        raise SystemExit("export_sms_pack: no legal name in send_gate.required_disclosures; refusing to write unsigned texts")
    return names[0]


def sms_text(row: dict[str, Any], state: str, rules: Any) -> str:
    city, _ = market(row)
    street = str(row.get("Address") or "").strip().rstrip(".")
    body = (f"Hi {first_name(row.get('ListingAgent_Name'))}, {EMD_LEAD}: is {street} in {city} still available? "
            f"I'm a private investor buying as a principal (not a licensed agent) and can put an as-is offer in writing if the "
            f"seller is motivated. {signer(rules)}. Reply STOP to opt out.")
    return " ".join(ssg.disclosure_lines(state, rules) + [body])


def psa_deposit_note(asks: list[int]) -> tuple[bool, str]:
    """(matches, note): does the PSA draft (scripts/contract_packet_builder.py) carry what the texts promise, earnest money inside the
    EMD_LEAD range due within 3 business days? The asks stand in for the agreed prices."""
    try:
        import contract_packet_builder as cpb
        amounts = sorted({int(cpb.earnest_money(a)) for a in asks if a})
        due = str(getattr(cpb, "EARNEST_DUE", ""))
    except Exception:                                   # noqa: BLE001 - the note still goes out, as a mismatch to check by hand
        amounts, due = [], ""
    low, high = (int(x.replace(",", "")) for x in re.findall(r"\$([\d,]+)", EMD_LEAD)[:2])
    shown = " / ".join(f"${a:,}" for a in amounts) or "an unknown amount"
    if amounts and all(low <= a <= high for a in amounts) and "within 3 business days" in due:
        return True, f"the PSA draft matches the texts ({shown} for these asks, due {due}, refundable during the inspection)"
    return False, (f"the texts promise {EMD_LEAD.split(' + ')[0]}, but the PSA draft (scripts/contract_packet_builder.py) sets {shown}"
                   f"{', due ' + due if due else ''} for these asks: make the agreement match the text before anyone signs")


def git_ignored(path: Path) -> bool | None:
    try:
        r = subprocess.run(["git", "check-ignore", "-q", str(path)], cwd=ROOT, capture_output=True, timeout=10)
    except Exception:                                   # noqa: BLE001
        return None
    return {0: True, 1: False}.get(r.returncode)


def slim(row: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in row.items() if k != "email_checks"}


def write_pack(now: datetime, ready: list[dict[str, Any]], skipped: list[dict[str, Any]], rec: Records, drops: Path, emd_note: str) -> None:
    out = [
        "# SMS copy-paste pack: Dec 2 verified listings",
        "",
        f"Generated {now:%Y-%m-%d %H:%M} ET by `scripts/export_sms_pack.py` from `data/dec2_verified_ready.json`. Nothing was sent: "
        "copy each text into your phone and send it yourself, one agent at a time.",
        "",
        "**Before you text**",
        "",
        "- Hours: 8 AM to 9 PM in the agent's time zone (Ohio and Indianapolis are on Eastern time). On STOP or a no, stop and add the "
        "number to the do-not-contact list.",
        "- Open the listing link first: if it now shows pending or contingent, skip it.",
        "- Indiana: each text opens with the IC 32-21-16.5-4 lines (the sentence and legal name the sender puts in every Indiana "
        "e-mail). Keep them first and word for word.",
        "- Ohio: nothing extra goes in the text. Before any purchase agreement the seller gets the standalone R.C. 5301.95 disclosure: "
        "one page, 12-pt bold (text in `config/statutory_disclosures.yaml`).",
        f"- Earnest money: {emd_note}.",
        f"- Prior contact: checked against `{rel(drops)}` (newest send on record: {rec.through or 'none found'}). The VM has been the "
        "record since 2026-11-29, so a later send may be missing here.",
        "",
        f"## Ready to text ({len(ready)}), highest priority first",
        "",
    ]
    for i, c in enumerate(ready, 1):
        r = c["row"]
        out += [
            f"### {i}. {r.get('Address', '')}, {c['city']} {c['state']} {r.get('ZIP', '')} (score {c['priority']})",
            "",
            f"- Agent: {r.get('ListingAgent_Name', '')} ({r.get('Brokerage', '')}), text {c['phone']}",
            f"- Ask {r.get('AskingPrice', '')}, conservative ARV {r.get('Estimated_Conservative_ARV', '')}, {r.get('DOM', '')} days on "
            f"market, price cuts: {r.get('PriceCutCount', '')}",
            f"- Seller signal: {r.get('SellerType_Signal', '')}",
            f"- Why this rank: {c['why']}",
            f"- Compliance ({r.get('compliance_flag') or 'none'}): {c['compliance']}",
        ]
        out += [f"- Note: {n}" for n in c["notes"]]
        out += [f"- Listing: {r.get('Source_URL', '')}", "", "```text", c["text"], "```", ""]
    sms_skips = [s for s in skipped if s["section"] == "sms_only_listings"]
    out += [f"## Not texted ({len(sms_skips)})", ""]
    if sms_skips:
        out += ["| Listing | Flag | Why |", "|---|---|---|"]
        out += [f"| {s['name']} | {s['flag']} | {s['why'].replace('|', '/')} |" for s in sms_skips]
    else:
        out.append("None.")
    PACK.parent.mkdir(parents=True, exist_ok=True)
    PACK.write_text("\n".join(out) + "\n")
    PACK.chmod(0o600)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Dec 2 SMS copy-paste pack + e-mail-ready export (sends nothing)")
    ap.add_argument("--source", type=Path, default=SOURCE, help="the verifier's output (default data/dec2_verified_ready.json)")
    ap.add_argument("--drops", type=Path, default=DROPS, help="the sender's records folder (default data/overnight_drops)")
    ap.add_argument("--warm", action="append", default=[], metavar="STREET", help='another already-active listing, e.g. "12 Example Ave"')
    args = ap.parse_args(argv)

    data = read_json(args.source, None)
    if not isinstance(data, dict):
        raise SystemExit(f"export_sms_pack: {rel(args.source)} is missing or not the verifier's JSON object")
    now = datetime.now(ET)
    rec = Records(args.drops)
    rules = ssg.load_rules()
    extra = list(args.warm) + list((read_json(args.drops / WARM_FILE, {}) or {}).get("streets") or [])
    warm_keys = {street_key(s) for s in extra} - {""}
    skipped: list[dict[str, Any]] = []

    def skip(section: str, name: Any, hit: tuple[str, str]) -> None:
        skipped.append({"section": section, "name": str(name or ""), "flag": hit[0], "why": hit[1]})

    listings: list[dict[str, Any]] = []
    for r in data.get("safe_listings") or []:
        hit = listing_check(r, rec, warm_keys) or email_agent_check(r, rec)
        if hit:
            skip("safe_listings", r.get("Address"), hit)
            continue
        score, why = priority(r)
        listings.append({**slim(r), "priority": score, "priority_why": why})
    listings.sort(key=lambda x: -x["priority"])

    buyers: list[dict[str, Any]] = []
    for r in data.get("safe_buyers") or []:
        hit = buyer_check(r, rec)
        if hit:
            skip("safe_buyers", r.get("Contact_or_Company"), hit)
            continue
        buyers.append(slim(r))

    candidates: list[dict[str, Any]] = []
    for r in data.get("sms_only_listings") or []:
        hit = listing_check(r, rec, warm_keys)
        if hit:
            skip("sms_only_listings", r.get("Address"), hit)
            continue
        display, digits = textable_phone(r.get("Agent_Phone"))
        if not digits:
            skip("sms_only_listings", r.get("Address"), (SKIP_PHONE, "no phone number that isn't a fax line"))
            continue
        city, st = market(r)
        text = sms_text(r, st, rules)
        refused = ssg.blocked_reason(st, ssg.LISTING_INQUIRY, text, rules, zip=zip5(r), city=city)
        if refused:
            skip("sms_only_listings", r.get("Address"), (SKIP_GATE, refused))
            continue
        es = emails_in(r.get("Agent_Verified_Email"))
        notes = []
        if any(e in rec.sent_to for e in es):
            notes.append("you have e-mailed this agent before about another listing")
        elif any(e in rec.deal_to for e in es):
            notes.append("this agent is in the e-mail deal queue for another listing")
        if TENANT.search(str(r.get("SellerType_Signal") or "")):
            notes.append("tenant-occupied per the listing: ask about the lease before any number")
        score, why = priority(r)
        candidates.append({"row": r, "city": city, "state": st, "phone": display, "digits": digits, "text": text,
                           "priority": score, "why": why, "notes": notes,
                           "compliance": COMPLIANCE.get(st, "no state disclosure on file for this state")})
    candidates.sort(key=lambda c: (-c["priority"], -first_int(c["row"].get("DOM")), str(c["row"].get("Address"))))
    ready: list[dict[str, Any]] = []
    rank_of_phone: dict[str, int] = {}
    for c in candidates:
        if c["digits"] in rank_of_phone:
            skip("sms_only_listings", c["row"].get("Address"),
                 (SKIP_SAME, f"same phone as text #{rank_of_phone[c['digits']]}: name this house in that text instead of a second one"))
            continue
        ready.append(c)
        rank_of_phone[c["digits"]] = len(ready)

    emd_ok, emd_note = psa_deposit_note([money(c["row"].get("AskingPrice")) or 0 for c in ready])
    write_pack(now, ready, skipped, rec, args.drops, emd_note)
    EXPORT.parent.mkdir(parents=True, exist_ok=True)
    EXPORT.write_text(json.dumps({
        "generated_at": now.isoformat(timespec="seconds"),
        "source": rel(args.source),
        "prior_contact_records": {"drops": rel(args.drops), "files": rec.found, "newest_send": rec.through},
        "safe_listings_net_new": listings,
        "safe_buyers_net_new": buyers,
        "sms_ready": [{"rank": i, "address": c["row"].get("Address"), "state": c["state"], "phone": c["phone"],
                       "priority": c["priority"], "text": c["text"]} for i, c in enumerate(ready, 1)],
        "skipped": skipped,
    }, indent=2))
    EXPORT.chmod(0o600)

    row_keys = {street_key(r.get("Address")) for sec in ("safe_listings", "sms_only_listings") for r in data.get(sec) or []} - {""}
    own = {k for k in warm_keys if warm_hash(k) not in WARM_HASHES}
    matched = sum(1 for h in WARM_HASHES if h in {warm_hash(k) for k in row_keys}) + len(own & row_keys)
    ignored = git_ignored(PACK)
    git_note = ("state/ is git-ignored" if ignored else
                "state/ is NOT git-ignored and both files hold agent phones and e-mails: never git add them")

    def skips(section: str) -> str:
        counts = Counter(s["flag"] for s in skipped if s["section"] == section)
        return ", ".join(f"{n} {flag}" for flag, n in counts.most_common()) or "none skipped"

    lines = [
        f"Dec 2 pack {now:%Y-%m-%d %H:%M} ET: wrote {rel(PACK)} + {rel(EXPORT)}, nothing sent; prior contact from {rel(args.drops)} "
        f"({len(rec.found)} files, newest send {rec.through or 'NONE FOUND: net-new unchecked'})",
        f"Net-new safe_listings ready to e-mail: {len(listings)} of {len(data.get('safe_listings') or [])} ({skips('safe_listings')})",
        f"Net-new safe_buyers ready to e-mail: {len(buyers)} of {len(data.get('safe_buyers') or [])} ({skips('safe_buyers')})",
        f"SMS-only listings: {len(ready)} texts ready of {len(data.get('sms_only_listings') or [])} ({skips('sms_only_listings')})",
        "Top 5 SMS texts, highest priority first (listing links and notes are in the pack):",
    ]
    for i in range(5):
        if i < len(ready):
            c = ready[i]
            lines.append(f"  {i + 1}. [{c['state']} {c['priority']}] {c['row'].get('Address')} -> {c['phone']}: {c['text']}")
        else:
            lines.append(f"  {i + 1}. (no more ready texts)")
    lines.append(("EMD OK: " if emd_ok else "CHECK: ") + emd_note)
    lines.append(f"Warm list: {matched} of {len(WARM_HASHES) + len(own)} entries match rows in this file (flagged {SKIP_ACTIVE}); {git_note}")
    print("\n".join(lines))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
