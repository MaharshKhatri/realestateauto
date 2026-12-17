#!/usr/bin/env python3
"""Pin one deal's buyer price (and its buyer disclosures) in the deal ledger: v8.2.

    python scripts/pin_buyer_price.py --street "<street>" --price 99500 [--disclosure "<sentence>" ...] [--dry-run]
    python scripts/pin_buyer_price.py --street "<street>" --clear
    python scripts/pin_buyer_price.py --street "<street>" --reveal-address on|off     (v8.2.3: the operator's per-deal flag)

The pin wins over the canonical spec and the dispo ladder in every pitch, text, packet and follow-up, and the ladder never steps a pinned
deal (engine/deal_ledger.pinned_buyer_price). Matching is on the normalized street; it must match exactly one live deal. Prints the deal key
and counts only."""
from __future__ import annotations

import argparse
import re
import sys
from datetime import UTC, datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from engine import deal_ledger, desk_state  # noqa: E402


def _norm(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", str(text or "").lower()).strip()


def match(deals: dict, street: str, state: str = "") -> list[str]:
    want = _norm(street)
    out = []
    for key, d in deals.items():
        if not isinstance(d, dict) or d.get("stage") in ("DEAD", "ASSIGNED_CLOSED"):
            continue
        have = _norm(d.get("street"))
        if have and (have == want or have.startswith(want + " ") or want.startswith(have + " ")):
            if not state or str(d.get("state") or "").upper() == state.upper():
                out.append(key)
    return out


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--street", required=True)
    ap.add_argument("--state", default="")
    ap.add_argument("--price", type=int, default=0)
    ap.add_argument("--disclosure", action="append", default=[])
    ap.add_argument("--clear", action="store_true")
    ap.add_argument("--require-commitment", choices=["on", "off"], default="",
                    help="strict buyer verification: no seller-side number until a buyer committed in writing with proof of funds")
    ap.add_argument("--cold-area", default="", help='v8.2.2: area words for short cold texts, e.g. "North Linden (43211)" (never a street)')
    ap.add_argument("--cold-kind", default="", help='v8.2.2: what it is in a cold text, e.g. "rental" (default "house")')
    ap.add_argument("--reveal-address", choices=["on", "off"], default="",
                    help="v8.2.3: the operator lets buyer e-mails on THIS deal name its street before \"Confirmed\" (never MI / AL / buy-box-only states)")
    ap.add_argument("--front-tag", action="append", default=[],
                    help="v8.2.3: put buyers whose Duet sheet tag is this one at the front of the deal's contract pitches (repeatable)")
    ap.add_argument("--clear-front-tags", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args(argv)
    if re.search(r"\b\d{2,6}\s+[A-Za-z]", args.cold_area or ""):
        print("error: --cold-area is a neighborhood / city (and ZIP), never a street address")
        return 2
    cold_only = bool(args.cold_area or args.cold_kind) and args.price <= 0 and not args.clear and not args.require_commitment
    front_only = (bool(args.front_tag) or args.clear_front_tags) and args.price <= 0 and not args.clear \
        and not args.require_commitment and not args.cold_area and not args.cold_kind and not args.reveal_address
    reveal_only = bool(args.reveal_address) and args.price <= 0 and not args.clear and not args.require_commitment and not cold_only
    if not args.clear and args.price <= 0 and not args.require_commitment and not cold_only and not reveal_only \
            and not front_only:
        print("error: --price must be a positive whole dollar figure (or --clear)")
        return 2
    keys = match(deal_ledger.doc().get("deals") or {}, args.street, args.state)
    if len(keys) != 1:
        print(f"error: {len(keys)} live deals match that street (need exactly 1)")
        return 3
    key = keys[0]
    if args.reveal_address == "on":
        from engine import outreach_policy
        probe = dict(deal_ledger.doc()["deals"][key], reveal_address_pre_confirm=True)
        if not outreach_policy.reveal_address_ok(probe):
            print(f"error: deal {key} is in a state where buyer e-mail may not name a property before \"Confirmed\" (buy-box-only, "
                  "inquiry-only or blocked): flag refused")
            return 4
    if args.dry_run:
        print(f"dry-run: deal {key} would be {'cleared' if args.clear else f'pinned at {args.price}'}; disclosures {len(args.disclosure)}")
        return 0
    with desk_state.edit(deal_ledger.path(), {"deals": {}}) as doc:
        row = doc["deals"][key]
        if args.front_tag or args.clear_front_tags:
            tags = [] if args.clear_front_tags else list(row.get("front_tags") or [])
            for t in args.front_tag:
                t = re.sub(r"[^A-Za-z0-9_\-]", "", t).upper()
                if t and t not in tags:
                    tags.append(t)
            if tags:
                row["front_tags"] = tags
            else:
                row.pop("front_tags", None)
            print(f"ok: deal {key} front_tags={len(tags)}")
            if front_only:
                return 0
        if args.reveal_address:
            if args.reveal_address == "on":
                row["reveal_address_pre_confirm"] = True
                row["reveal_address_set_at"] = datetime.now(UTC).isoformat()
                row["reveal_address_set_by"] = "operator"
            else:
                for k in ("reveal_address_pre_confirm", "reveal_address_set_at", "reveal_address_set_by"):
                    row.pop(k, None)
            print(f"ok: deal {key} reveal_address_pre_confirm={args.reveal_address == 'on'}")
            if reveal_only:
                return 0
        if args.cold_area:
            row["cold_area"] = args.cold_area.strip()
        if args.cold_kind:
            row["cold_kind"] = args.cold_kind.strip()
        if cold_only:
            print(f"ok: deal {key} cold area / kind set")
            return 0
        if args.require_commitment:
            row["require_buyer_commitment"] = args.require_commitment == "on"
            print(f"ok: deal {key} require_buyer_commitment={row['require_buyer_commitment']}")
            if args.price <= 0 and not args.clear:
                return 0
        if args.clear:
            row.pop("buyer_price_pin", None)
            row.pop("buyer_price_pin_at", None)
        else:
            row["buyer_price_pin"] = args.price
            row["buyer_price_pin_at"] = datetime.now(UTC).isoformat()
            row["buyer_price"] = args.price
            row["buyer_price_locked"] = True
            if isinstance(row.get("dispo_ladder"), dict):
                row["dispo_ladder"]["price"] = args.price
            if args.disclosure:
                row["buyer_disclosures"] = list(args.disclosure)
    print(f"ok: deal {key} {'cleared' if args.clear else f'pinned at {args.price}'}; disclosures {len(args.disclosure)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
