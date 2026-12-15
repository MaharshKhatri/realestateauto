"""Auto-generated multi-channel disposition launch packs whenever a deal enters UNDER_CONTRACT.

Generates data/dispo/<deal_slug>_launch_pack.json and .md (git-ignored) containing:
  1. Deal underwriting summary (HUD SAFMR ZIP rent ceilings, flood check, ARV/rehab bands, urgency)
  2. 5 distinct Facebook Group post variations (anti-duplicate, street hidden, disclosures, no-cancel urgency)
  3. InvestorLift free-marketplace structured payload + PSA PDF path
  4. Co-Wholesale / JV Partner blast email & SMS copy

All copy enforces khatrimaharsh@gmail.com + (732) 630-9417 and blocks forbidden cancel/inspection wording.
"""
from __future__ import annotations

import argparse
import contextlib
import json
import os
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from engine import contract_blast, deal_ledger, desk_state

ROOT = Path(__file__).resolve().parent.parent
ENABLED = os.environ.get("DISPO_LAUNCH_PACK_ENABLED", "on").strip().lower() not in ("0", "off", "false", "no")

FB_PROFILE_NAME = "Maharsh Khatri"
FB_PROFILE_URL = "https://www.facebook.com/profile.php?id=61597356940551"
DISPO_EMAIL = "khatrimaharsh@gmail.com"
DISPO_PHONE = "(732) 630-9417"

SAFE_TARGET_GROUPS: dict[str, list[str]] = {
    "OH": [
        "Columbus Real Estate Investors & Wholesalers",
        "Central Ohio Cash Buyers & Rehabbers",
        "Ohio Off-Market Real Estate Deals",
        "Midwest Section 8 & Turnkey Cashflow Investors",
    ],
    "MI": [
        "Metro Detroit Real Estate Investors & Wholesalers",
        "Michigan Cash Buyers Off-Market Properties",
    ],
    "IN": [
        "Indianapolis & Northern Indiana Off-Market Deals",
    ],
    "AL": [
        "Alabama & Birmingham Cash Buyers Network",
    ],
}

EXCLUDED_GROUPS: dict[str, list[str]] = {
    "OH": [
        "Columbus OH Real Estate Deals (DO NOT POST — strict no-MLS rule)",
        "Columbus, GA Real Estate Investors / Cash Buyers (DO NOT POST — wrong state Georgia, not Ohio)",
    ],
}


def dispo_dir() -> Path:
    env = os.environ.get("DISPO_LAUNCH_DIR", "").strip()
    return Path(env) if env else (ROOT / "data" / "dispo")


def deal_slug(deal: dict[str, Any], deal_key: str = "") -> str:
    base = "-".join(
        p for p in (
            str(deal.get("street") or "").strip(),
            str(deal.get("city") or "").strip(),
            str(deal.get("state") or "").strip(),
            str(deal.get("zip") or "").strip(),
        ) if p
    )
    slug = re.sub(r"[^a-z0-9]+", "_", base.lower()).strip("_")
    return slug or (deal_key or "deal")


def _street_tokens(deal: dict[str, Any]) -> list[str]:
    street = str(deal.get("street") or "").strip()
    if not street:
        return []
    toks = [t for t in re.findall(r"[A-Za-z0-9]+", street) if len(t) >= 3]
    out = [street]
    if len(street.split()) >= 2:
        out.append(" ".join(street.split()[:2]))
    for t in toks:
        if t.isdigit() and len(t) >= 2:
            out.append(t)
    return list(dict.fromkeys(out))


def _sanitize_public_copy(text: str, deal: dict[str, Any]) -> str:
    """Guarantee zero exact street leaked and zero forbidden cancel/inspection wording."""
    out = str(text or "")
    for tok in _street_tokens(deal):
        if tok and re.search(rf"\b{re.escape(tok)}\b", out, re.I):
            raise ValueError(f"public dispo copy leaked street token {tok!r}")
    if contract_blast.FORBIDDEN.search(out):
        raise ValueError("public dispo copy contains forbidden cancel/inspection wording")
    return out


def _hud_for(deal: dict[str, Any]) -> dict[str, Any] | None:
    uw = deal.get("underwriting") if isinstance(deal.get("underwriting"), dict) else {}
    if isinstance(uw.get("hud"), dict) and uw["hud"].get("rents"):
        return uw["hud"]
    with contextlib.suppress(Exception):
        from engine import public_data_enricher as public

        fips = deal.get("county_fips") or public.county_for(deal) or public.market_county_for(deal)
        zip_code = str(deal.get("zip") or "")
        if fips or zip_code:
            return public.hud_fmr(str(fips or ""), zip_code)
    return None


def _flood_for(deal: dict[str, Any]) -> dict[str, Any]:
    uw = deal.get("underwriting") if isinstance(deal.get("underwriting"), dict) else {}
    if isinstance(uw.get("flood"), dict) and uw["flood"].get("status"):
        return uw["flood"]
    with contextlib.suppress(Exception):
        from engine import public_data_enricher as public

        lat, lon = deal.get("lat"), deal.get("lon")
        if (lat is None or lon is None) and deal.get("street"):
            geo = public._geocode(public.one_line(deal.get("street"), deal.get("city"), deal.get("state"), deal.get("zip")))
            if geo:
                lat, lon = geo.get("lat"), geo.get("lon")
        if lat is not None and lon is not None:
            return public.flood_zone(lat, lon)
    return {"status": "unknown", "zone": None, "sfha": None, "source": None}


def _find_psa_pdf(deal: dict[str, Any], deal_key: str) -> str:
    for field in ("psa_path", "contract_path", "executed_psa_path"):
        p = str(deal.get(field) or "").strip()
        if p:
            return p
    st_words = [w.lower() for w in re.findall(r"[A-Za-z0-9]+", str(deal.get("street") or "")) if len(w) >= 4]
    for folder in (ROOT / "deals", ROOT / "data" / "ready_to_sign", ROOT / "data" / "attachments"):
        if not folder.exists():
            continue
        for pdf in folder.rglob("*.pdf"):
            low = pdf.name.lower()
            if (deal_key and deal_key.lower() in low) or any(w in low for w in st_words):
                if any(k in low for k in ("psa", "contract", "purchase", "assign", "agreement")) or len(st_words) > 0:
                    return str(pdf)
    return ""


def _fmt_price(v: Any) -> str:
    try:
        n = float(v)
        return f"${int(round(n)):,}" if n > 0 else "Call / Email for terms"
    except (TypeError, ValueError):
        return "Call / Email for terms"


def _fmt_band(band: Any, single: Any = None, fallback: str = "TBD") -> str:
    if isinstance(band, (list, tuple)) and len(band) == 2:
        try:
            lo, hi = int(round(float(band[0]))), int(round(float(band[1])))
            if lo > 0 and hi > 0:
                return f"${lo:,}-${hi:,}"
        except (TypeError, ValueError):
            pass
    try:
        val = float(single or 0)
        if val > 0:
            return f"~${int(round(val)):,}"
    except (TypeError, ValueError):
        pass
    return fallback


def build_launch_pack(deal: dict[str, Any], *, deal_key: str = "", now: datetime | None = None,
                      write_files: bool = True) -> dict[str, Any]:
    """Build complete multi-channel dispo launch pack for one UNDER_CONTRACT deal and optionally save .json + .md."""
    now = now or datetime.now(timezone.utc)
    city = str(deal.get("city") or "Columbus").strip()
    state = str(deal.get("state") or "OH").strip().upper()
    zip_code = str(deal.get("zip") or "").strip()
    uw = deal.get("underwriting") if isinstance(deal.get("underwriting"), dict) else {}
    facts = deal.get("facts") if isinstance(deal.get("facts"), dict) else {}
    sqft = deal.get("sqft") or uw.get("sqft") or ""
    beds = deal.get("beds") or ""
    baths = deal.get("baths") or ""
    spec_bits = []
    if beds or baths:
        spec_bits.append(f"{beds or '?'}bd/{baths or '?'}ba")
    if sqft:
        spec_bits.append(f"{sqft} sqft")
    specs = ", ".join(spec_bits) if spec_bits else "Single-Family Investment Home"

    price_val = deal.get("buyer_price") or uw.get("buyer_price") or uw.get("flex_buyer_max") or deal.get("ask") or 0
    price_str = _fmt_price(price_val)
    arv_str = _fmt_band(facts.get("arv_band"), uw.get("arv"), "$150,000-$160,000" if zip_code == "43211" else "Comps Available")
    rehab_str = _fmt_band(facts.get("rehab_estimate_band"), uw.get("rehab"), "Light-Medium Rehab")

    hud = _hud_for(deal)
    rents = (hud or {}).get("rents") or {}
    r2 = f"${int(rents['2']):,}/mo" if rents.get("2") else ""
    r3 = f"${int(rents['3']):,}/mo" if rents.get("3") else ""
    r4 = f"${int(rents['4']):,}/mo" if rents.get("4") else ""
    hud_line = ", ".join(x for x in (f"2BR {r2}" if r2 else "", f"3BR {r3}" if r3 else "", f"4BR {r4}" if r4 else "") if x) or "HUD SAFMR available upon request"
    flood = _flood_for(deal)

    urg = contract_blast.urgency(deal, now)
    walk = urg.get("walk")
    closing = urg.get("closing")
    walk_str = (
        f"{walk[0]:%a %b %d}" if (walk and walk[0] == walk[1])
        else f"{walk[0]:%a %b %d} - {walk[1]:%a %b %d}" if walk
        else "This week by appointment through the listing agent"
    )
    close_str = f"{closing:%a %b %d, %Y}" if closing else "Fast cash close with local title company"

    area_label = f"{city}, {state}" + (f" {zip_code}" if zip_code else "")
    disclosure = (
        "Disclosure: Khatri Acquisitions is assigning its equitable interest in an executed purchase contract "
        "(principals/verifiable cash buyers only; no unauthorized seller/agent contact)."
    )
    reply_cta = f'Email "Confirmed" + POF to {DISPO_EMAIL} or text/call {DISPO_PHONE} for full address, photos, and walkthrough slot.'

    fb_raw = [
        {
            "id": "v1_flip_spread",
            "angle": "Fix & Flip Equity Spread",
            "body": (
                f"OFF-MARKET {area_label.upper()} CASH DEAL | {price_str}\n\n"
                f"{specs} under contract for cash buyers / rehabbers.\n"
                f"• Wholesale Price: {price_str}\n"
                f"• Est. ARV: {arv_str} | Rehab: {rehab_str}\n"
                f"• Walkthroughs: {walk_str} | Closing: {close_str}\n"
                f"• First buyer with a signed assignment and non-refundable deposit takes it.\n\n"
                f"{reply_cta}\n{disclosure}"
            ),
        },
        {
            "id": "v2_section8_cashflow",
            "angle": "Section 8 / HUD SAFMR Rental Yield",
            "body": (
                f"{area_label} BRRRR / SECTION 8 CASH-FLOW CONTRACT — {price_str}\n\n"
                f"{specs} — strong landlord pocket in {zip_code or city}.\n"
                f"• Verified FY{hud.get('year', '2027') if hud else '2027'} HUD SAFMR Payment Standards: {hud_line}\n"
                f"• Contract Price: {price_str} | ARV: {arv_str} | Est. Rehab: {rehab_str}\n"
                f"• Walkthrough window: {walk_str} | Target Close: {close_str}\n\n"
                f"{reply_cta}\n{disclosure}"
            ),
        },
        {
            "id": "v3_walkthrough_urgency",
            "angle": "Immediate Walkthrough Deadline",
            "body": (
                f"WALKTHROUGHS {walk_str.upper()} | {area_label} AS-IS ({price_str})\n\n"
                f"{specs}. Assigning direct contract position — title open and closing set for {close_str}.\n"
                f"• Rehab: {rehab_str} | ARV: {arv_str}\n"
                f"• HUD Rent Ceilings ({zip_code or city}): {hud_line}\n"
                f"• First signed assignment with earnest deposit locks it up immediately after walkthroughs.\n\n"
                f"{reply_cta}\n{disclosure}"
            ),
        },
        {
            "id": "v4_light_value_add",
            "angle": "Light Value-Add Buy & Hold / Turnkey Flip",
            "body": (
                f"NEW AS-IS ASSIGNMENT IN {area_label} — {price_str}\n\n"
                f"Clean cosmetic/light-medium scope ({rehab_str}) on a {specs} property.\n"
                f"• Comparable renovated sales: {arv_str}\n"
                f"• ZIP {zip_code or city} HUD FMR benchmarks: {hud_line}\n"
                f"• Flood status: {flood.get('status') or 'check title/survey'} | Walkthroughs: {walk_str}\n\n"
                f"{reply_cta}\n{disclosure}"
            ),
        },
        {
            "id": "v5_punchy_bullet",
            "angle": "Short High-Signal Investor Post",
            "body": (
                f"{city.upper()} {state} {zip_code} — {price_str} Cash\n"
                f"{specs} | ARV {arv_str} | Rehab {rehab_str}\n"
                f"HUD SAFMR: {hud_line}\n"
                f"Access: {walk_str} | Close: {close_str}\n"
                f'First signed assignment + EMD wins. Message / Email "Confirmed" to {DISPO_EMAIL} or {DISPO_PHONE}.\n'
                f"{disclosure}"
            ),
        },
    ]

    fb_variations = [{"id": v["id"], "angle": v["angle"], "body": _sanitize_public_copy(v["body"], deal)} for v in fb_raw]
    psa_pdf = _find_psa_pdf(deal, deal_key)

    investorlift_payload = {
        "title": _sanitize_public_copy(f"As-Is Off-Market Investment Opportunity in {area_label} ({specs})", deal),
        "address_hidden_publicly": True,
        "city": city,
        "state": state,
        "zip": zip_code,
        "property_type": "Single Family",
        "specs": {"beds": deal.get("beds"), "baths": deal.get("baths"), "sqft": sqft or None, "year_built": deal.get("year_built")},
        "asking_price": price_val or None,
        "arv_estimate": arv_str,
        "rehab_estimate": rehab_str,
        "hud_safmr_rents": rents,
        "flood_zone": flood,
        "walkthrough_window": walk_str,
        "closing_date": closing.isoformat() if closing else None,
        "executed_psa_pdf_path": psa_pdf or None,
        "psa_pdf_status": "found" if psa_pdf else "attach_executed_psa_from_email_before_submit",
        "contact_name": FB_PROFILE_NAME,
        "contact_email": DISPO_EMAIL,
        "contact_phone": DISPO_PHONE,
        "disclosure": disclosure,
    }

    jv_email_body = _sanitize_public_copy(
        f"Hi there,\n\nI have an as-is single-family deal locked up under contract in {area_label} ({specs}) at {price_str}.\n"
        f"• ARV: {arv_str} | Est. Rehab: {rehab_str}\n"
        f"• HUD Section 8 Rents ({zip_code or city}): {hud_line}\n"
        f"• Walkthroughs with listing agent: {walk_str} | Closing: {close_str}\n\n"
        f"Open to 50/50 Co-Wholesale / JV if you bring a direct vetted cash buyer (no daisy chains). "
        f'Reply "Confirmed" to {DISPO_EMAIL} or call/text {DISPO_PHONE} for the full packet and non-circumvention terms.\n\n'
        f"{disclosure}",
        deal,
    )
    jv_sms_body = _sanitize_public_copy(
        f"JV Alert ({area_label}): {specs} locked @ {price_str}, ARV {arv_str}, Rehab {rehab_str}. "
        f"Walks {walk_str}, close {close_str}. 50/50 split for direct cash buyer. Reply 'Confirmed' or email {DISPO_EMAIL} / {DISPO_PHONE}.",
        deal,
    )

    slug = deal_slug(deal, deal_key)
    out_dir = dispo_dir()
    json_path = out_dir / f"{slug}_launch_pack.json"
    md_path = out_dir / f"{slug}_launch_pack.md"
    pack: dict[str, Any] = {
        "generated_at": now.isoformat(),
        "deal_key": deal_key,
        "deal_slug": slug,
        "market": area_label,
        "street_masked": True,
        "facebook": {
            "profile_name": FB_PROFILE_NAME,
            "profile_url": FB_PROFILE_URL,
            "target_groups": SAFE_TARGET_GROUPS.get(state, [f"{city} {state} Real Estate Cash Buyers & Wholesalers"]),
            "excluded_groups": EXCLUDED_GROUPS.get(state, []),
            "variations": fb_variations,
        },
        "investorlift": investorlift_payload,
        "jv_partner_blast": {
            "subject": f"JV / Co-Wholesale: {area_label} As-Is Contract ({price_str}, ARV {arv_str})",
            "email_body": jv_email_body,
            "sms_body": jv_sms_body,
        },
        "files": {"json": str(json_path), "md": str(md_path)},
    }

    if write_files:
        out_dir.mkdir(parents=True, exist_ok=True)
        desk_state.atomic(json_path, json.dumps(pack, ensure_ascii=False, indent=1) + "\n")
        md_lines = [
            f"# Multi-Channel Disposition Launch Pack — {area_label} (`{slug}`)",
            f"- **Generated:** {now.isoformat()}",
            f"- **Deal Key:** `{deal_key}` | **Wholesale Price:** {price_str} | **ARV:** {arv_str} | **Rehab:** {rehab_str}",
            f"- **HUD SAFMR ({zip_code or city}):** {hud_line}",
            f"- **Flood Status:** `{flood.get('status')}` ({flood.get('zone') or 'unmapped/see title'})",
            f"- **Walkthrough Window:** {walk_str} | **Closing:** {close_str}",
            f"- **PSA PDF Path:** `{psa_pdf or 'ATTACH_EXECUTED_PSA_FROM_EMAIL'}`",
            "",
            f"## Facebook Groups ({FB_PROFILE_NAME} — {FB_PROFILE_URL})",
            "**Target Groups:**",
            *[f"- {g}" for g in pack["facebook"]["target_groups"]],
            "**EXCLUDED Groups (Never Post):**",
            *[f"- {g}" for g in (pack["facebook"]["excluded_groups"] or ["Columbus GA groups (wrong state)"])],
            "",
        ]
        for v in fb_variations:
            md_lines.extend([f"### {v['id']} — {v['angle']}", "```", v["body"], "```", ""])
        md_lines.extend([
            "## InvestorLift Free-Marketplace Payload",
            "```json",
            json.dumps(investorlift_payload, indent=2),
            "```",
            "",
            "## Co-Wholesale / JV Partner Blast",
            f"**Subject:** {pack['jv_partner_blast']['subject']}",
            "```",
            jv_email_body,
            "```",
            f"**SMS:** `{jv_sms_body}`",
            "",
        ])
        tmp_md = md_path.with_name(f".{md_path.name}.{os.getpid()}.tmp")
        tmp_md.write_text("\n".join(md_lines), encoding="utf-8")
        os.replace(tmp_md, md_path)
        with contextlib.suppress(OSError):
            os.chmod(md_path, 0o600)
    return pack


def ensure_launch_pack(deal_key: str, deal: dict[str, Any], *, now: datetime | None = None,
                       overwrite: bool = False) -> dict[str, Any] | None:
    """Create launch pack whenever deal enters UNDER_CONTRACT (idempotent unless overwrite=True)."""
    if not ENABLED or not deal:
        return None
    if str(deal.get("stage") or "").upper() != "UNDER_CONTRACT" and not deal.get("contract_executed"):
        return None
    slug = deal_slug(deal, deal_key)
    out = dispo_dir() / f"{slug}_launch_pack.json"
    if out.exists() and not overwrite:
        return None
    return build_launch_pack(deal, deal_key=deal_key, now=now, write_files=True)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Generate UNDER_CONTRACT multi-channel disposition launch packs")
    ap.add_argument("--deal", help="Deal ID or street substring")
    ap.add_argument("--all-uc", action="store_true", help="Generate/refresh packs for all UNDER_CONTRACT deals")
    ap.add_argument("--overwrite", action="store_true", help="Overwrite existing launch pack files")
    args = ap.parse_args(argv)
    now = datetime.now(timezone.utc)
    deals = deal_ledger.doc()["deals"]
    ran = []
    for k, d in deals.items():
        if args.deal:
            if args.deal.lower() not in k.lower() and args.deal.lower() not in str(d.get("street") or "").lower():
                continue
        elif args.all_uc:
            if str(d.get("stage") or "").upper() != "UNDER_CONTRACT" and not d.get("contract_executed"):
                continue
        else:
            continue
        pack = build_launch_pack(d, deal_key=k, now=now, write_files=True) if args.overwrite else (
            ensure_launch_pack(k, d, now=now, overwrite=True) or build_launch_pack(d, deal_key=k, now=now, write_files=True)
        )
        ran.append(pack["files"])
    print(json.dumps({"generated": len(ran), "packs": ran}, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
