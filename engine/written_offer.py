"""v6.2c-3 (b): an agent asks for a written / formal offer and we have no ceiling yet.

Before this, the request only raised [APPROVE-CONTRACT] with "No computed ceiling yet: underwrite before any number goes out", and the
agent waited while nobody underwrote. Now:

1. `start(deal, now)` launches a comps-only underwrite of that one house at once (a detached `python -m engine.written_offer --underwrite
   <deal id>`; at most once per deal per DEDUPE_HOURS). It uses NO model: public parcel / geo / rent facts (engine.public_data_enricher)
   and sold comps (engine.free_lead_sourcing.SoldComps -> _underwrite, the refill's own valuation: renovated-comp median or the 70th
   percentile, the rehab tiers, the dual exit).
2. The agent gets a price-free answer right away (`reply_body` / `sms_body`): a recorded phone video or photos first, and "I'm running
   the sold comps now; the written offer follows." It goes through every normal send gate; it states no number.
3. When the underwrite finishes, its flip / rental / flex buyer max is written into the deal ledger's underwriting (so
   offer_ladder.compute has a ceiling) and ONE [APPROVE-CONTRACT] alert gives the operator the ceiling and the comps. The priced written
   offer is still the operator's (or the AUTO_LOI path's, under its own gates): nothing here ever sends a number or signs anything.
   A house the comps can't value ("needs_comps", a 2-4 unit, a retail listing) gets the same alert saying so.
"""
from __future__ import annotations

import argparse
import json
import logging
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

ROOT = Path(__file__).resolve().parents[1]
LOGGER = logging.getLogger(__name__)
DEDUPE_HOURS = 6
UNDERWRITE_SECONDS = 240                      # the whole comps-only underwrite, enrichment included
SOLD_PULLS = 4                                # at most this many Realtor.com sold pulls for one house
LAUNCH: Callable[[str], Any] | None = None    # test seam: called with the deal id instead of spawning a process
REPLY_LINE = ("Thanks for asking. Could the seller send a short recorded phone video of each room plus the roof, furnace, water heater "
              "and basement, or a few interior photos? I'm running the sold comps on it now, and the written offer will follow.")
REPLY_LINE_MEDIA = ("Thanks for asking, and for the materials. I'm running the sold comps on it now, and the written offer will follow "
                    "shortly.")
SMS_LINE = ("Thanks. I'm running the sold comps now and the written offer will follow. Could the seller send a short recorded phone "
            "video of each room plus the roof, furnace, water heater and basement?")
# v6.7: the listing already shows photos: no photo / video request, the one thing the photos don't show instead
REPLY_LINE_ONLINE = ("Thanks for asking. I've gone through the listing photos and I'm running the sold comps on it now, and the written offer "
                     "will follow. In the meantime, is there anything the listing doesn't show, like the age of the roof, furnace or water "
                     "heater, or any foundation, plumbing or electrical issues?")
SMS_LINE_ONLINE = ("Thanks. I'm running the sold comps now and the written offer will follow. Anything the listing doesn't show, like "
                   "roof, furnace or water heater age?")


def _now() -> datetime:
    return datetime.now(timezone.utc)


def jobs_path() -> Path:
    from engine import desk_state
    return Path(desk_state.directory()) / "written_offer_jobs.json"


def _jobs() -> dict[str, Any]:
    try:
        data = json.loads(jobs_path().read_text())
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _set_job(deal_id: str, **fields: Any) -> None:
    from engine import desk_state
    with desk_state.edit(jobs_path(), {}) as doc:
        doc.setdefault(deal_id, {}).update(fields)


def has_ceiling(deal: dict[str, Any]) -> bool:
    from engine import offer_ladder
    try:
        return bool(offer_ladder.compute(deal).ok)
    except Exception:                                                   # noqa: BLE001 - an unreadable ladder = no ceiling
        return False


def reply_body(first: str, *, has_media: bool = False, photos_online: bool = False) -> str:
    first = (first or "").strip() or "there"
    return f"Hi {first},\n\n{REPLY_LINE_MEDIA if has_media else REPLY_LINE_ONLINE if photos_online else REPLY_LINE}"


def sms_body(photos_online: bool = False) -> str:
    return SMS_LINE_ONLINE if photos_online else SMS_LINE


def start(deal: dict[str, Any], now: datetime | None = None, *, reason: str = "request") -> bool:
    """Launch the comps-only underwrite for a deal with no ceiling. -> True when a job was started now."""
    now = now or _now()
    deal_id = str((deal or {}).get("id") or "")
    if not deal_id:
        return False
    from engine import ceiling_evidence                                 # v6.9: an ask-only guess is not a ceiling worth keeping: run the comps
    if has_ceiling(deal) and not ceiling_evidence.weak(deal):
        return False
    job = _jobs().get(deal_id) or {}
    try:
        last = datetime.fromisoformat(str(job.get("started_at") or ""))
    except ValueError:
        last = None
    if last is not None and now - last < timedelta(hours=DEDUPE_HOURS):
        return False
    _set_job(deal_id, started_at=now.isoformat(), status="running", reason=reason)
    try:
        if LAUNCH is not None:
            LAUNCH(deal_id)
        else:
            subprocess.Popen([sys.executable, "-m", "engine.written_offer", "--underwrite", deal_id], cwd=str(ROOT),  # noqa: S603
                             stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
    except Exception as exc:                                            # noqa: BLE001 - the reply still goes; the operator is told
        _set_job(deal_id, status="launch_failed", error=type(exc).__name__)
        return False
    return True


def _queue_item_for(deal: dict[str, Any]) -> dict[str, Any]:
    """The queue item for this house (listing facts: living area, map point, description), matched on the normalized street + state."""
    try:
        from core.script_loader import load
        na = load("national_autopilot")
        want = na.normalize_street(deal.get("street") or deal.get("address"))
        st = str(deal.get("state") or "").upper()
        for item in na.load_queue():
            if want and na.normalize_street(item.get("street") or item.get("address")) == want and str(item.get("state") or "").upper() == st:
                return item
    except Exception:                                                   # noqa: BLE001 - no queue item: the deal's own facts only
        LOGGER.debug("no queue item for the written-offer underwrite")
    return {}


def candidate(deal: dict[str, Any]) -> dict[str, Any]:
    item = _queue_item_for(deal)
    under = item.get("underwriting") if isinstance(item.get("underwriting"), dict) else {}
    pick = lambda *keys: next((src[k] for k in keys for src in (deal, item) if src.get(k) not in (None, "")), None)  # noqa: E731
    return {"street": pick("street", "address"), "city": pick("city"), "state": str(pick("state") or "").upper(), "zip": pick("zip"),
            "ask": pick("ask", "list_price"), "sqft": pick("sqft"), "beds": pick("beds"), "units": pick("units"), "lat": pick("lat"),
            "lon": pick("lon"), "description": pick("description", "remarks") or "", "county": pick("county") or under.get("county"),
            "county_fips": pick("county_fips"), "year_built": pick("year_built"), "dom": pick("dom"), "price_cut": pick("price_cut"),
            "market": pick("market_key", "market")}


def underwrite(deal_id: str, now: datetime | None = None, *, sold: Any = None, enrich: Callable[..., Any] | None = None) -> dict[str, Any]:
    """Comps-only underwrite of one deal (no model). Writes the ceiling into the deal ledger and alerts the operator once."""
    from engine import deal_ledger, desk_alerts, desk_state, free_lead_sourcing as fls, offer_ladder
    now = now or _now()
    deal = deal_ledger.doc()["deals"].get(deal_id)
    if not deal:
        _set_job(deal_id, status="no_deal", finished_at=now.isoformat())
        return {"status": "no_deal"}
    c = candidate(deal)
    deadline = time.monotonic() + UNDERWRITE_SECONDS
    pdata = None
    if c.get("street") and c.get("state"):
        try:
            pdata = (enrich or fls._enrich)({k: c.get(k) for k in ("street", "city", "state", "zip", "county_fips", "beds", "units")}, 60.0)
        except Exception:                                               # noqa: BLE001 - enrichment is optional
            pdata = None
    pol = fls.policy()
    if not c.get("market"):
        home = fls._market_of_zip(pol, c.get("zip"))
        c["market"] = (home or {}).get("key") or (home or {}).get("city")
    if sold is None:
        sold = fls.SoldComps(now, deadline=deadline, markets=pol.get("markets") or {}, pull_cap=SOLD_PULLS)
    try:
        verdict, uw = fls._underwrite(c, pdata, sold=sold, today=now.astimezone(fls.ET).date())
    except Exception as exc:                                            # noqa: BLE001 - reported, never raised into the sender
        verdict, uw = "error", {"error": type(exc).__name__}
    label = ", ".join(str(c.get(k)) for k in ("street", "city", "state") if c.get(k)) or deal_id
    result: dict[str, Any] = {"status": verdict}
    if verdict in ("ok", "not_viable") and isinstance(uw, dict) and uw.get("arv"):
        flip = int(fls._num(uw.get("flip_buyer_max")) or 0)
        rental = int(fls._num(uw.get("rental_buyer_max")) or 0)
        flex = int(fls._num(uw.get("buyer_max")) or 0)
        summary = {"source": "comps_only", "at": now.isoformat(), "arv": int(float(uw["arv"])), "rehab": int(fls._num(uw.get("rehab")) or 0),
                   "arv_source": uw.get("arv_source"), "comps": int(uw.get("arv_comps_count") or 0), "viable": verdict == "ok"}
        with desk_state.edit(deal_ledger.path(), {"deals": {}}) as doc:
            row = doc["deals"].get(deal_id)
            if row is not None:
                from engine import ceiling_evidence
                guess = ceiling_evidence.weak(row)                  # v6.9: comps replace an ask-only guess; any other underwriting stays
                under = row.setdefault("underwriting", {})
                for key, value in (("flip_max", flip), ("rental_max", rental), ("flex_buyer_max", flex)):
                    if value > 0 and (guess or not under.get(key)):  # never overwrite an evidenced underwriting already on file
                        under[key] = value
                if guess:
                    for key, value in (("flip_max", flip), ("rental_max", rental)):
                        if value <= 0:
                            under.pop(key, None)
                    under["arv"] = summary["arv"]
                    under["rehab"] = summary["rehab"]
                    under["replaced_ask_guess_at"] = now.isoformat()
                if summary["comps"] >= ceiling_evidence.MIN_COMPS:
                    under["ceiling_evidence"] = "comps"
                under["comps_only"] = summary
                deal = row
        lad = offer_ladder.compute(deal)
        result.update(arv=summary["arv"], rehab=summary["rehab"], ceiling=lad.ceiling if lad.ok else 0, buyer_max=lad.buyer_max if lad.ok else 0)
        comps = "\n".join(f"  - {fls_comp_line(comp)}" for comp in (uw.get("arv_nearest_comps") or [])[:3])
        body = (f"{label}: the agent asked for a written offer. Comps-only underwriting (no AI) finished.\n\n"
                f"ARV ${summary['arv']:,} ({summary['arv_source'] or 'comps'}, {summary['comps']} comps); rehab ${summary['rehab']:,}.\n"
                + (f"Buyer max ${lad.buyer_max:,}, ceiling ${lad.ceiling:,}, next rung ${offer_ladder.next_rung(deal) or 0:,}.\n"
                   if lad.ok else "No ceiling came out of it: do not state a number.\n")
                + ("" if verdict == "ok" else "The dual exit is NOT viable at the ask: expect to pass or ask for the seller's net.\n")
                + (f"Nearest comps:\n{comps}\n" if comps else "")
                + "\nSend the written offer at or under the ceiling (Buyer: Maharsh Khatri and/or assigns; 10-business-day inspection with a "
                  "full refund). The agent already got a price-free note that the written offer is coming.")
    else:
        if verdict == "not_viable" and isinstance(uw, dict) and uw.get("reason") == "retail":
            with desk_state.edit(deal_ledger.path(), {"deals": {}}) as doc:     # 2026-12-12: no number on a retail remodel without a bid
                if (row := doc["deals"].get(deal_id)) is not None:
                    row["retail"] = True
        reason = {"needs_comps": "the comps could not value it (2-4 units, no living area, or too few sales)",
                  "not_viable": "it reads as a finished (retail) house"}.get(verdict, "the underwrite failed")
        body = (f"{label}: the agent asked for a written offer. Comps-only underwriting could not produce a ceiling: {reason}.\n\n"
                "Price it by hand before any number goes out. The agent already got a price-free note that the written offer is coming.")
    silent = str((_jobs().get(deal_id) or {}).get("reason") or "") == "backfill"
    try:                                                                # v7.2: nothing to approve on a dead / no-wholesaler / paperwork / signed deal
        from engine import deal_ledger as _dl
        silent = silent or bool(_dl.alert_quiet(_dl.doc()["deals"].get(deal_id) or {}))
    except Exception:                                                   # noqa: BLE001
        pass   # v6.9: a dispo-ladder backfill only replaces the guess
    try:
        if not silent:
            desk_alerts.emit("APPROVE-CONTRACT", f"{label}: written offer requested (comps ready)", body)
    except Exception:                                                   # noqa: BLE001
        LOGGER.warning("written-offer comps alert failed for %s", label)
    _set_job(deal_id, status=verdict, finished_at=now.isoformat())
    return result


def fls_comp_line(comp: dict[str, Any]) -> str:
    price = comp.get("price") or comp.get("sold_price")
    parts = [str(comp.get("street") or comp.get("address") or "comp")]
    if price:
        try:
            parts.append(f"${int(float(price)):,}")
        except (TypeError, ValueError):
            pass
    for key in ("sqft", "sold_date", "distance_mi"):
        if comp.get(key) not in (None, ""):
            parts.append(f"{key} {comp[key]}")
    return ", ".join(parts)


def main(argv: list[str] | None = None) -> int:
    from core.config import load_dotenv
    load_dotenv()
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--underwrite", metavar="DEAL_ID", required=True)
    a = ap.parse_args(argv)
    out = underwrite(a.underwrite)
    print(json.dumps({k: v for k, v in out.items() if k in ("status", "ceiling", "buyer_max")}))
    return 0 if out.get("status") in ("ok", "not_viable", "needs_comps") else 1


if __name__ == "__main__":
    sys.exit(main())
