"""Free lead sourcing for the Dec 2026 funded sprint: keeps the live deal queue stocked with price-free Touch-1 openers on stale or
price-cut listings in the pilot markets. It never sends anything; the sender (scripts/national_autopilot.py) re-checks every gate
before any e-mail goes, and every text in the SMS copy-paste queue is sent by the operator by hand.

What runs here (agent B of the 2026-12-02 build; the policy numbers come from engine.quant_pricing.pilot_policy(), with the
equivalent FALLBACK_* constants below when that file is missing or unreadable):

  * pull_listings: for-sale houses in the pilot ZIPs from Realtor.com through engine.homeharvest_provider (robots.txt checked
    once per process first; a refusal is honored for the provider's whole pause, blocked_cooldown_hours, by this and every later
    process through the run state's "provider_block", never retried around): asks inside the policy band,
    45+ days on the market or a price cut, single family or 2-4 units; never condo / townhome / land / mobile / new construction
    / pending / contingent, never REO / bank-owned / auction / short sale / foreclosure (engine.presend_gate.reo_reasons on the
    listing's own fields) and never an institutional seller or iBuyer.
  * refill: dedupe against the queue, the stop list, bounces and every send on record; enrich (engine.public_data_enricher),
    hard-block (its block_reason or offer_math.pilot_block_reason), underwrite (offer_math.dec2026_dual_exit), find and verify
    the agent's e-mail, build the item and run the sender's own refusal() on it (with its pre-send gate even when refusal() stops at
    the time of day first: gated_refusal). Only an item that passes (or waits only for the time of day or a DNS retry) is appended,
    UNHELD. A catch-all address goes to the SMS copy-paste queue, an invalid one to
    quarantine. Rehab: the listing's condition words (engine.rehab.description_tier) priced with the Midwest $ per sq ft scopes of
    scripts/mi_auto_underwrite.py (SCOPE_PSF / rehab_dollars), at least the medium scope because text alone never proves a
    cosmetic-only house (the same floor mi_auto_underwrite applies with no photos).
  * ARV (comps_arv, SoldComps): the AFTER-repair value from sold listings near the house: the median $ per sq ft of 3+ renovated
    resales (finished renovation or retail wording, no distress word outside it: finished_wording), else the 70th percentile of 5+ sales
    (the MLS closings alone when 5 of them survive the trim), within half a mile, else a mile; held to the highest comp used, to the
    highest of 5+ sales within half a mile when the value came from farther off, and to 2.5x the ask. One sold pull per ZIP per refill
    (180 days, up to 600 rows), kept 3 days in the ledger's cache; a house its own ZIP leaves without a value (the ZIP read, not failed)
    may add a neighbouring ZIP of its market (capped per run); a 429 or 2 failed provider requests in a row stop every later request of
    the process, and failed / cut-short / skipped pulls are counted. Realtor.com's estimate on an active listing and a county's market
    value are AS-IS numbers (about the ask) and are never the ARV: no comps value = needs_comps, a value the comps put at 2.5x the ask =
    needs_comps, a 2-4 unit house (its unit count, its own words such as "side-by-side double" or "2 flat", or the county's two / three
    family class) = needs_comps (the operator prices those), a listing that reads as a finished house = not_viable ("retail"). Every
    valuation detail stays inside item["underwriting"]; nothing here ever sets a queue item's top-level arv_verified / comps /
    operator_verified (the operator verifies before any number reaches an agent).
  * contacts: when the listing's own address is missing or verifies catch-all / unverifiable / invalid and the agent has a full personal
    name, ONE lookup per listing (at most queue.contact_lookups_per_refill a run, only with 120 s of the run left, never in a dry run):
    engine.contact_enrichment.find_agent_email (Hunter found-only, one Serper search, Tavily for agents, the agent's own robots-checked
    pages, the verifier; never a people-search site, data broker, portal or social network), told to skip the catch-all DOMAIN, the
    invalid address and every bounced / stopped one. Only a SAFE_TO_EMAIL answer is used (the item keeps email_source /
    email_evidence_url / email_found_at); otherwise the listing routes exactly as before. discover_email is that lookup cut to its old
    keys, with the direct path (Hunter found-only on a page that is not a denied site, then one Serper search whose denied-site results are
    never read) only while engine.contact_enrichment can't be imported. Each provider sits behind a monthly budget in
    state/lead_sourcing_cache.db, claimed before the call, and every candidate is verified (patiently) by engine.email_verifier.
  * markets (2026-12-03): tier 1 first (the file's order within a tier), each market's first share of the room from
    engine.quant_pricing.pilot_refill_quota; every candidate is asked engine.quant_pricing.pilot_market_for first and an Ohio
    point-of-sale suburb (exclude_zips / exclude_cities, and the sniper's own list) is dropped before any lookup or spend; a market whose
    Realtor.com pull is thin (under 10) or paused is topped up from engine.rentcast_supply when that module is installed.
    2026-12-04: a market whose quota is 0 is never pulled; the tier 3 spillover markets (Memphis, Birmingham) get no room in the first
    pass and are pulled only with the room and time tiers 1-2 leave (pilot_refill_quota(spillover=True)), under their own screen ($50K-
    $195K, 60+ days or a price cut: screen_numbers), with no RentCast top-up and only on a sold-comp ARV.
  * capacity (2026-12-04, the daily cold capacity passing 300): refill_target holds the queue to scripts/capacity_orchestrator.py's own
    night_target when that module imports, else to the policy's capacity_multiple x the mailboxes' next-day cold capacity (floor
    queue.target_depth, ceiling queue.target_depth_max). Overnight (8 PM-8 AM ET, is_overnight / refill_limits) a refill may add
    queue.overnight_max_new_per_refill, pulls each market x queue.overnight_pull_multiple deeper and makes twice the sold pulls; every
    run keeps a hard ceiling on listing-provider calls (provider_call_ceiling) on top of the provider's own throttle.
  * ranking: candidates are pre-sorted and every item's boost is engine.close_probability.score (close_score / close_reasons ride along),
    over the run's buyer density (registry, partner queue, engine.buyer_sourcing's cached repeat buyers); opener_boost when it fails.
  * Apify: apify_run refuses every actor not in ALLOWED_ACTORS, which ships EMPTY, and any run that could take the month past
    the $4.50 ceiling.
  * pacing (the policy's `pacing:` plan): pacing_status per mailbox against the sprint's desired caps; apply_pacing puts pool2 /
    pool3 on a reply-only mailbox hold while their 7-day hard-bounce rate is 2% or more (lifting only its own hold) and keeps the
    primary reserved for live negotiations (primary_reserve.json), never lowering an operator's reserve that runs longer. The
    sender's own na.account_cap still decides every real cap; an 18-a-day cap and the pool5+ warm-up need a change there.
  * run_queue_refill_hook (RUNNER_HOOKS["queue_refill"], off-hours every 240 minutes): its own lock, the cycle start first
    (engine.priority_directives.run_cycle, then engine.research_inbox.process_inbox: cycle_start), the pacing, then a live refill to
    refill_target inside refill_budget_seconds (60 minutes overnight, 40 by day), deferred while scripts/capacity_orchestrator.py is
    running (orchestrator_active: its status file under 30 minutes old), the ranker over the unsent queue, the daily "[SMS-QUEUE]" digest
    of texts to send by hand (to the operator's own inbox), the weekly buyer enrichment once the operator has run it by hand, then one
    line of counts. run_queue_watch_hook (RUNNER_HOOKS["brain_30m"], business hours): returns at once and, at most hourly, starts a
    detached `python -m engine.free_lead_sourcing --queue-watch` that runs the same cycle start and refills only while the eligible depth
    is under refill_target (and the orchestrator isn't running).
  * the SMS copy-paste queue: sms_queue_add / sms_queue_rows / sms_queue_mark_upgraded (a text whose contact now has a verified e-mail
    is marked, never deleted; a street marks only the texts at its place). No text is queued to an agent a found address moved to e-mail,
    and the digest re-reads the stop list (a contact stopped after the text was queued is marked "stopped", never offered again). Nothing
    here ever sends a text.
  * the refill's contact lookups (2026-12-04): a stopped phone stops the listing before any lookup; an address the e-mail verifier can't
    answer for holds the listing (no lookup, text or quarantine) and stops the run's lookups; each lookup is remembered in the ledger
    (lookup_memo: 14 days, a day when it could not fully ask; a SAFE address it found is reused); inside refill_pacing each search /
    page-read provider gets a daily share of 70% of its monthly cap (the rest stays for the importer and the buyer enrichment).

State files (git-ignored state/, LEAD_SOURCING_STATE_DIR for tests; the ledger LEAD_SOURCING_DB) are written atomically, mode 600.
Logs and the hook's line carry counts and codes only, never a contact, an address or a message.
"""
from __future__ import annotations

import contextlib
import copy
import fcntl
import json
import math
import os
import re
import sqlite3
import statistics
import subprocess
import sys
import tempfile
import threading
import time
import warnings
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator
from zoneinfo import ZoneInfo

import requests

ROOT = Path(__file__).resolve().parents[1]
ET = ZoneInfo("America/New_York")

# -- the sprint policy (engine.quant_pricing.pilot_policy() wins; these are the equivalent fallbacks) ----------------------
# The FALLBACK_* values below apply ONLY while the policy is off (config/pilot_policy.yaml missing, unnamed or invalid): the live
# markets, tiers, Ohio point-of-sale exclusions, screen, queue depth and budgets all come from the file. They are kept as the
# sprint's original three tier-1 markets on purpose (never widened to the tier-2 markets: an unreadable policy must not open new
# states or the Cleveland suburbs the file leaves out).
POLICY_NAME = "dec_2026_funded_sprint"
FALLBACK_PRICE_MIN = 60_000
FALLBACK_PRICE_MAX = 230_000
FALLBACK_MIN_DOM = 45
FALLBACK_UNITS = (1, 4)            # non-institutional residential, 1-4 units (listing.units); a policy may narrow it, never widen it
MAX_UNITS = FALLBACK_UNITS[1]      # the screen's unit cap when a caller's policy dict states none (normalize_policy always does)
FALLBACK_QUEUE = {"target_depth": 40, "max_new": 15}
MAX_NEW_CAP = 150                  # a refill never appends more than this, whatever the policy or a caller says (the overnight 100 fits under it)
# The market tiers config/pilot_policy.yaml may name (engine.quant_pricing.MARKET_TIERS): 1 the original markets, 2 the Midwest expansion,
# 3 the public-disclosure spillover markets (Memphis, Birmingham). A tier at or above SPILLOVER_TIER takes no room in a refill's first pass:
# it is pulled only after tiers 1-2 had their turn (first pass and leftover backfill) and room and time remain (refill).
MARKET_TIERS = (1, 2, 3)
SPILLOVER_TIER = 3
# The capacity-driven queue target and the overnight boosts: config/pilot_policy.yaml `queue:`, read with engine.quant_pricing.pilot_knob
# (normalize_policy). These are the shipped numbers, used while a knob is missing, unreadable or outside its sane range.
QUEUE_KNOBS: dict[str, tuple[float, float, float]] = {                 # name -> (shipped value, lowest sane, highest sane)
    "capacity_multiple": (2.0, 0.5, 10.0),                             # target = this x the mailboxes' next-day cold capacity ...
    "target_depth_max": (1000.0, 1.0, 5000.0),                         # ... never above this
    "overnight_max_new_per_refill": (100.0, 0.0, float(MAX_NEW_CAP)),  # 8 PM-8 AM: new items one refill may append
    "overnight_pull_multiple": (2.0, 1.0, 4.0),                        # 8 PM-8 AM: each market's listing pull limit times this
}
OVERNIGHT_HOURS = ((20, 0), (8, 0))      # ET: 8 PM-8 AM (scripts/capacity_orchestrator.py's NIGHT shift), when a refill pulls deeper
SOLD_PULLS_OVERNIGHT_MULTIPLE = 2        # overnight a refill may make twice SOLD_PULLS_PER_RUN sold pulls
# The hard ceiling on listing-provider (Realtor.com, through homeharvest) calls in one refill: every homeharvest call this module makes (a
# ZIP's for-sale search, each 200-row page of a sold pull, an address search) counts once, and none is made past it (provider_call_ceiling).
# A call is one search (a location lookup plus one page of results, what one visitor's search loads), and homeharvest_provider spaces a
# process's calls at least MIN_INTERVAL_S (2 s) apart. A run's ceiling is the lower of the clock's number (PROVIDER_CALLS_PER_RUN by day,
# PROVIDER_CALLS_PER_RUN_OVERNIGHT 8 PM-8 AM) and PROVIDER_CALLS_PER_MINUTE x the run's own time box (refill's budget_seconds): the hooks'
# 40- and 60-minute runs keep 120 / 240, scripts/capacity_orchestrator.py's 12-minute day and 35-minute night refills get 48 / 140, so no
# refill averages more than 4 calls a minute over its time box (240 overnight still covers one sweep of every pilot ZIP, 101 in the ten
# markets on 2026-12-04, plus 32 sold pulls of up to 3 pages, about 200 in all). Across runs and processes (the orchestrator may start a
# night refill 10 minutes after the last one; the hooks, the watch child and the research inbox's lookups run in their own processes):
# every call is claimed BEFORE it is made in the ledger's rolling-24-hour count (PROVIDER_CALLS_PER_DAY; a refill leaves the last
# PROVIDER_LOOKUP_RESERVE of it to the listing lookups outside it), a ZIP's screened for-sale answer is reused FOR_SALE_CACHE_HOURS and its
# sold rows SOLD_CACHE_DAYS, so the same ZIP pages are not asked again and again; robots.txt, a refusal (403: the provider's whole pause),
# a 429 (RATE_LIMIT_COOLOFF_HOURS) and a failing streak (FAILING_COOLOFF_HOURS) stop this process and, remembered in the run state, every
# later one; and the hooks wait out the orchestrator's own refill cooldowns (orchestrator_wait_until).
PROVIDER_CALLS_PER_RUN = 120
PROVIDER_CALLS_PER_RUN_OVERNIGHT = 240
PROVIDER_CALLS_PER_MINUTE = 4            # a refill's ceiling is at most this many calls a minute of its own time box
PROVIDER_CALLS_PER_DAY = 1200            # every process of this module together, in any rolling 24 hours (with 6h for-sale cache + 3d sold cache)
                                         # full sweep plus a cold start's sold pulls (about 500) and the day's address lookups fit
PROVIDER_LOOKUP_RESERVE = 60             # ... of which a refill never takes the last 60 (the importer's / research inbox's listing lookups)
FOR_SALE_CACHE_HOURS = 6.0               # a ZIP's screened for-sale answer is reused this long (the screen wants 45+ days on the market, so
                                         # those listings change slowly; a refill's dry run reads it, never writes it)
FOR_SALE_CACHE_KEY = "forsale:v1:"       # + ZIP:band:days; bump whenever _candidate's shape or the listing screen changes
FALLBACK_MARKETS: dict[str, dict[str, Any]] = {
    "cincinnati": {"label": "Cincinnati", "state": "OH", "county": "Hamilton", "county_fips": "39061",
                   "zips": ["45205", "45211", "45214", "45216", "45217", "45223", "45224", "45225", "45227", "45229", "45237", "45238"]},
    "columbus": {"label": "Columbus", "state": "OH", "county": "Franklin", "county_fips": "39049",
                 "zips": ["43201", "43205", "43206", "43207", "43211", "43219", "43223", "43224", "43227", "43228", "43229", "43232"]},
    "indianapolis": {"label": "Indianapolis", "state": "IN", "county": "Marion", "county_fips": "18097",
                     "zips": ["46201", "46203", "46205", "46208", "46218", "46219", "46221", "46222", "46226"]},
}
EXPANDED_MARKETS: dict[str, dict[str, Any]] = {
    "fort_wayne": {"label": "Fort Wayne", "state": "IN", "county": "Allen", "county_fips": "18003", "tier": 2,
                   "zips": ["46802", "46803", "46804", "46805", "46806", "46807", "46808", "46809", "46815", "46816"]},
    "san_antonio": {"label": "San Antonio", "state": "TX", "county": "Bexar", "county_fips": "48029", "tier": 2,
                    "zips": ["78201", "78202", "78203", "78204", "78207", "78210", "78211", "78212", "78214", "78223"]},
    "houston": {"label": "Houston", "state": "TX", "county": "Harris", "county_fips": "48201", "tier": 2,
                "zips": ["77003", "77009", "77011", "77012", "77016", "77020", "77022", "77026", "77028", "77033"]},
}
# The sprint's mailbox pacing (config/pilot_policy.yaml `pacing:` wins; these are the same numbers): the primary reserved for the
# operator's live negotiations, closings and requested follow-ups; pool1 / pool4 a steady 18 a day; pool2 / pool3 reply-only while
# the 7-day hard-bounce rate is 2% or more, then 12 a day ramping to 18; pool5 and up a 14-day warm-up 3, 5, 10, 15, 20, 30.
STEADY_DAILY = 18                  # pool1 / pool4: cold first touches a day
REPLY_ONLY_RATE = 0.02             # pool2 / pool3: reply-only while the 7-day hard-bounce rate is at or above this ...
RECOVERY_THEN = 12                 # ... then this many a day once it is under it ...
RECOVERY_RAMP_TO = 18              # ... ramping up to this
RECOVERY_STEP_DAYS = 3             # a recovered mailbox: "then" for 3 days, the midpoint for 3 more, then "ramp_to"
WARMUP_STEPS = (3, 5, 10, 15, 20, 30)   # pool5 and up: a new mailbox's daily caps, one step after another ...
WARMUP_DAYS = 14                   # ... over its first 14 days of sending (the last step holds after that)
FALLBACK_PACING: dict[str, Any] = {
    "reserved": ["primary"], "steady": {"pool1": STEADY_DAILY, "pool4": STEADY_DAILY},
    "recovery": {a: {"rate": REPLY_ONLY_RATE, "then": RECOVERY_THEN, "ramp_to": RECOVERY_RAMP_TO} for a in ("pool2", "pool3")},
    "warmup": list(WARMUP_STEPS), "warmup_days": WARMUP_DAYS,
}

# -- paid-provider budgets (calendar month, UTC) ----------------------------------------------------------------------------
HUNTER_MONTHLY_CAP = 45            # searches; the free plan has 50, five kept back
SERPER_MONTHLY_CAP = 1200          # reconciled to live balance 2,196 on 2026-12-22 (keeps ~1,296 reserve above local usage)
APIFY_MONTHLY_CEILING_USD = 4.50   # the whole Apify account's monthly usage, this run included
HUNTER_MIN_SCORE = 70
CACHE_DAYS = 30
HTTP_TIMEOUT = 20
MAX_VERIFY_PER_SOURCE = 3
GENERIC_UA = "acq-opendata-research/1.0 (public records research)"
HUNTER_BASE = "https://api.hunter.io/v2"
SERPER_URL = "https://google.serper.dev/search"
APIFY_BASE = "https://api.apify.com/v2"
# Restrict this fallback to the public page the upstream robots check approved.
ALLOWED_ACTORS: frozenset[str] = frozenset({"apify/website-content-crawler"})

# -- pacing (the sender's own na.account_cap decides what is really allowed; these only report and place holds / the reserve) --
AUTO_HOLD_PREFIX = "auto-pacing"
RESERVE_DAYS = 7
RESERVE_REFRESH_DAYS = 6           # the primary reserve is extended once fewer than this many days of it are left
WEEK_HOURS = 24 * 7

# -- refill -------------------------------------------------------------------------------------------------------------------
ID_PREFIX = "FLS"
SOURCE = "free_lead_sourcing"
REFILL_BUDGET_SECONDS = 40 * 60          # by day: hooks have no timeout, and the next off-hours run is 240 minutes later
REFILL_BUDGET_SECONDS_OVERNIGHT = 60 * 60     # 8 PM-8 AM: the hooks' refill gets an hour (refill_budget_seconds)
DIRECTIVES_BUDGET_SECONDS = 600          # a cycle starts with engine.priority_directives.run_cycle (cycle_start) ...
INBOX_BUDGET_SECONDS = 900               # ... then engine.research_inbox.process_inbox
ORCHESTRATOR_FRESH_MINUTES = 30          # scripts/capacity_orchestrator.py ticks every 10 minutes: a status younger than this = it is running
# ... and a tick it started and has not finished (its updated_at newer than its finished_at) counts as running this long: its longest tick
# is a blitz round (30 minutes) falling back to a buyer round (three steps, 55 minutes), plus its Gmail and verifier reads. Older = hung
# or crashed: the hooks refill again.
ORCHESTRATOR_TICK_MAX_MINUTES = 120
ORCHESTRATOR_WAIT_MAX_HOURS = 24         # a refill_wait_until further ahead than this is no cooldown of the orchestrator's (its longest is 6 h)
ENRICH_SECONDS = 60.0
PER_ZIP_LIMIT = 200
DEFAULT_SQFT_PER_UNIT = 1_400      # rehab is priced on this when the living area is not stated (settings rehab.default_sqft_per_unit)
SAFE = "SAFE_TO_EMAIL"
CATCH_ALL = "CATCH_ALL_OR_SMS_ONLY"
INVALID = "INVALID_BLOCKED"
FAIL_CLOSED = "UNVERIFIED_FAIL_CLOSED"
REALTOR_SEARCH_URL = "https://www.realtor.com/frontdoor/graphql"
HH_TYPES = ("single_family", "multi_family", "duplex_triplex")
OHIO_NOTE = ("Ohio note: before any agreement is signed, the seller gets the R.C. 5301.95 disclosure on its own 12-point page.")

# -- after-repair value from sold comps (comps_arv / SoldComps; calibrated on the 2026-12-02 probe of Cincinnati, Columbus, Indianapolis) --
SOLD_DAYS = 180                    # sold comps from the last 180 days
SOLD_PULL_LIMIT = 600              # rows a ZIP's sold pull may return (3 result pages at most): homeharvest returns the newest first, and 200
                                   # rows covered only 110-159 of the 180 days in 3 of the 6 probed ZIPs
SOLD_CACHE_DAYS = 3                # a ZIP's sold rows are reused this long (the ledger's cache table), then pulled again
SOLD_CACHE_KEY = "sold:v3:"        # + the ZIP; bump the version whenever _slim_sold's row shape, units_of or finished_wording changes
SOLD_PULLS_PER_RUN = 32            # new sold pulls one refill may make, a house's own ZIP and its neighbours together ...
NEIGHBOR_PULLS_PER_RUN = 4         # ... of which at most this many for a neighbouring ZIP of the market (only for a house its own ZIP
NEIGHBOR_ZIPS_PER_HOUSE = 2        # leaves without a value), at most this many for one house, and only for a ZIP where this run saw a
NEIGHBOR_MILES = 2.0               # listing within this distance of the house (a ZIP farther off holds no comp within the mile)
COMP_NEAR_MILES = 0.5              # comps within half a mile first ...
COMP_MAX_MILES = 1.0               # ... widened to a mile when too few sit that close
COMP_SQFT_BAND = 0.25              # a comp's living area within 25% of the subject's
COMP_MIN_SQFT = 400                # a smaller stated area is a record error or one unit, never a house (engine/listing_comps uses 400 too)
COMP_MIN_PRICE = 40_000            # engine.comps.CompHygiene's price band ...
COMP_MAX_PRICE = 2_500_000
COMP_PPSF_MIN = 25.0               # ... and $ per sq ft: these markets' fixers sell from about $25 (CompHygiene's New Jersey floor is 60)
COMP_PPSF_MAX = 850.0
MIN_RENOVATED_COMPS = 3            # renovated resales the renovated median needs
MIN_SOLD_COMPS = 5                 # sold comps the percentile fallback needs (and the local-market ceiling: 5+ sales within half a mile)
SOLD_PERCENTILE = 0.70             # the fallback's $ per sq ft percentile of every valid nearby sale
ARV_ASK_CAP = 2.5                  # an ARV is never above this multiple of the ask, and a value the comps put there is left to the operator
PACKAGE_MILES = 2.0                # a bulk deed's (price, date) pair is counted among the sales within this distance of the house (or with no
                                   # map point): wider than the comp radius, so a deed straddling the mile still marks its rows; an MLS
                                   # closing at the same price on the same day miles away is another house's sale (public-record rows are
                                   # counted wherever they sit: _package_keys)
PROVIDER_FAIL_STOP = 2             # failed provider requests in a row (after homeharvest's own retries) after which nothing more is asked
                                   # this process; a 429 stops it at once, a refusal (403) also for the pause
RENOVATED_METHOD = "renovated_comps"
SOLD_METHOD = "sold_comps_p70"
ARV_METHODS = (RENOVATED_METHOD, SOLD_METHOD)
# The order comps_arv tries: renovated resales within half a mile, then a mile; only then the percentile of every sale within half a mile,
# then a mile. The radius that answered is recorded.
ARV_STEPS: tuple[tuple[str, float], ...] = (("renovated", COMP_NEAR_MILES), ("renovated", COMP_MAX_MILES),
                                            ("sold", COMP_NEAR_MILES), ("sold", COMP_MAX_MILES))
NEAREST_COMP_KEYS = ("address", "sold_price", "sold_date", "sqft", "distance_mi")    # what the operator sees of the 3 nearest comps

_FREE_DOMAINS = {"gmail.com", "googlemail.com", "yahoo.com", "ymail.com", "outlook.com", "hotmail.com", "live.com", "msn.com",
                 "icloud.com", "me.com", "mac.com", "aol.com", "comcast.net", "att.net", "sbcglobal.net", "bellsouth.net",
                 "protonmail.com", "proton.me", "verizon.net", "gmx.com"}
_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+'-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}")
_TEAM_NAME = re.compile(r"(?i)^the(?:\s|$)|\b(?:team|group|office|realty|realtors?|real estate|associates|llc|inc|partners|"
                        r"properties|homes|brokerage|company)\b")
_NAME_SUFFIX = {"jr", "sr", "ii", "iii", "iv", "v"}
# The only holds that still count as "eligible", anchored on the exact text na.refusal() writes for them: the time of day
# ("OH recipients wait until 8:30 AM ET") and a DNS lookup to retry ("pre-send gate [mx_unavailable]: ...").
_TIME_HOLD = re.compile(r"^(?:[A-Z]{2}|this state) recipients wait until \d")
_SOFT_HOLD = re.compile(_TIME_HOLD.pattern + r"|^pre-send gate \[mx_unavailable\]:")
_GUT_WORDS = re.compile(r"(?i)\b(?:gut(?:ted)?|fire damage|shell|tear ?down|uninhabitable|total rehab|full rehab|needs everything|"
                        r"down to the studs)\b")
_NEW_BUILD = re.compile(r"(?i)\bnew construction\b|\bnewly built\b|\bto be built\b|\bunder construction\b|\bbuilder'?s? (?:spec|warranty)\b")
# A SOLD comp's own words for a new build, beyond _NEW_BUILD: "Brand new home!" (mi_auto_underwrite.STRONG_RETAIL would even count it a
# renovated resale), "newly constructed", "new build". Never "brand new home warranty".
_NEW_BUILD_SOLD = re.compile(r"(?i)\bbrand[- ]new (?:home|construction|build)\b(?!\s+warrant)|\bnewly constructed\b|\bnew[- ]build\b")
# Institutional sellers and iBuyers, matched on the advertiser, office and broker names ...
_INSTITUTIONAL_NAME = re.compile(
    r"(?i)\b(?:opendoor|offerpad|redfin\s*now|zillow\s+offers|invitation\s+homes|american\s+homes\s+4\s+rent|tricon|"
    r"progress\s+residential|first\s*key\s+homes|firstkey|main\s+street\s+renewal|amherst\s+(?:holdings|residential)|vinebrook|"
    r"pretium|home\s+partners\s+of\s+america|roofstock|auction\.com|hubzu|xome|fannie\s*mae|homepath|freddie\s*mac|homesteps|"
    r"land\s*bank|hud)\b")
# ... and on what the listing itself says about its seller
_INSTITUTIONAL_TEXT = re.compile(
    r"(?i)\b(?:opendoor|offerpad|redfin\s*now|invitation\s+homes|american\s+homes\s+4\s+rent|tricon|progress\s+residential|"
    r"firstkey|main\s+street\s+renewal|vinebrook|home\s+partners\s+of\s+america|auction\.com|hubzu|xome|homepath|homesteps|"
    r"land\s*bank|government[- ]owned|(?:city|county|state)[- ]owned|corporate[- ]owned|relocation\s+(?:company|property)|"
    r"bank[- ]owned|lender[- ]owned|real\s+estate\s+owned)\b")
# Unit counts the listing states ("2 family rooms" is a single family; a year such as "1950 family home" is not a unit count)
_UNIT_WORDS = (
    (4, re.compile(r"(?i)\bfour-?plex\b|\bquad(?:ru)?-?plex\b|\b(?:four|4)[- ]family\b(?!\s+rooms?)|\b(?:four|4)[- ]units?\b")),
    (3, re.compile(r"(?i)\btri-?plex\b|\b(?:three|3)[- ]family\b(?!\s+rooms?)|\b(?:three|3)[- ]units?\b")),
    (2, re.compile(r"(?i)\bduplex\b|\b(?:two|2)[- ]family\b(?!\s+rooms?)|\b(?:two|2)[- ]units?\b|\bdouble\s+(?:house|home)\b")),
)
_MANY_UNITS = re.compile(r"(?i)\b([5-9]|[1-4]\d)[- ](?:units|unit building|family)\b(?!\s+rooms?)")
# A building of 2+ units described without a count (Realtor.com often types these "single_family"): a multi-family, a side-by-side or
# up / down double, duplex or units, "each unit", "both units", "two separate living units", "both sides rented", a 2 flat, an upper /
# lower unit, a double in the building sense ("a brick double", "this double offers", "full double", "double near campus"). Read on the
# 2026-12-02 probe's listing texts, these never fire on a double garage, lot, corner lot, vanity, oven, door, window or fence, double-hung
# or double-sized anything, "hardwoods up and down", a side-by-side refrigerator, an AC / HVAC / storage / window unit, two flat-screen
# TVs, "zoned multi-family" or "residential and multifamily properties", nor on a "half double" (one side of a double: one unit).
_MULTI_TEXT = re.compile(
    r"(?i)(?<!zoned )(?<!zoning )(?<!and )(?<!or )\bmulti[- ]?family\b(?![\s-]+(?:zon\w*|propert\w*|portfolio|potential|conversion|lots?|"
    r"areas?|neighbo\w*))|"
    r"\bside[- ]by[- ]side\s+(?:doubles?|duplex|units?|two[- ]family|2[- ]family|multi)|"
    r"\bup(?:per)?\s*(?:/|and|&)\s*(?:down|lower)\s+(?:units?|flats?|apartments?|doubles?|duplex)\b|"
    r"\b(?:both|each|two|2|three|3|four|4|separate)\s+(?:(?!(?:a/?c|ac|hvac|storage|window|heating|cooling|furnace|laundry|parking|"
    r"garage|condenser|mini)\b)[\w-]+\s+){0,2}units\b|\beach\s+unit\b|"
    r"\b(?:2|two|3|three|4|four)[- ]?flats?\b(?![\s-]*(?:screens?|panels?|roofs?|tops?|irons?|rates?|fees?|lots?))|"
    r"\b(?:upper|lower)[- ](?:level\s+)?unit\b|"
    r"\b(?:full|whole|entire|brick|frame|up/down|investment|investor|income|rental)\s+double\b|"
    r"\b(?:a|this|the|great|nice|solid|large|spacious)\s+double\b(?=\s*[.,;:!)]|\s*$|\s+(?:with|in|on|near|located|that|which|offers?|"
    r"offering|features?|featuring|has|is|was|for|close|across|just|currently)\b)|"
    r"\bdouble\s+(?:units?|flats?|occupancy)\b|"
    r"\b(?:each|both|either)\s+sides?\s+(?:of\s+(?:the|this)\s+double|ha[sv]e?\s+(?:its|their|a|an|\d|one|two|three)\b|features?|offers?|"
    r"includes?|rent(?:s|ed)?|leased|occupied|currently)\b")
# The county's own record of a building of 2+ units: the Ohio / Indiana land-use class 520 / 530 (two / three family; Indiana's unplatted
# 521-535 too) or 401 (apartments, 4-19 units), or the class description ("TWO-FAMILY DWLG", "Res 2 fam dwelling platted lot").
_PARCEL_MULTI_CODE = re.compile(r"^(?:5[23]\d|401)$")
_PARCEL_MULTI_TEXT = re.compile(r"(?i)\b(?:two|three|four|2|3|4)[- ]?fam(?:ily)?\b|\bduplex\b|\btriplex\b|\bmulti[- ]?family\b")
_RENOVATED = re.compile(
    r"(?i)\b(?:fully|completely|totally|newly|recently|beautifully|tastefully|professionally)\s+(?:renovated|remodeled|rehabbed|"
    r"restored|updated)\b|\b(?:total|full|complete|gut)\s+(?:rehab|renovation|remodel)\b|\bflipped\b|\bnew\s+everything\b")

_LOCAL = threading.local()
_ROBOTS: tuple[bool, str] | None = None            # Realtor.com robots.txt verdict, once per process
_PROVIDER_STOP: str | None = None                  # a refusal, a 429 or a failing streak from the listing provider: no more requests
_PROVIDER_FAILS = 0                                # the listing provider's failed requests in a row (reset by any answer)
_COOLOFF_RECORDED: str | None = None               # the 429 / failing stop this process already recorded for later ones (remember_provider_stop)
_STOPPED: dict[str, str] = {}                      # paid providers that answered 401 / 403 / 429 this process: not asked again
_TAIL_CACHE: dict[tuple[Any, ...], str] = {}
_VERIFIER_FAILS = 0                                # verify_email answers this process that were UNVERIFIED_FAIL_CLOSED
_VERIFY_STREAK = 0                                 # ... of them in a row (a live verdict of any other kind resets it; a cached one doesn't count)
VERIFIER_DOWN_AFTER = 3                            # live verifications in a row that failed closed: the verifier counts as down for this process


class SentUnreadable(RuntimeError):
    """Gmail Sent could not be read: nobody can tell what was already written, so nothing is appended (fail closed)."""


class QueueShapeError(RuntimeError):
    """The deal queue is not the object the sender reads: it is never written as anything else."""


FALLBACK_MIN_SPREAD = 1000   # operator 2026-12-11: any positive fee counts (was 5,000)

def reset_run_state() -> None:
    """Forget the per-process verdicts (robots, provider stop and failure streak, stopped providers, the sign-off cache, any provider-call
    ceiling left set). Tests call it. What the run state and the ledger remember for later processes (a refusal, a 429 cool-off, the day's
    provider calls) stays: that is the point of remembering it."""
    global _ROBOTS, _PROVIDER_STOP, _PROVIDER_FAILS, _VERIFY_STREAK, _COOLOFF_RECORDED
    _ROBOTS = None
    _PROVIDER_STOP = None
    _PROVIDER_FAILS = 0
    _VERIFY_STREAK = 0
    _COOLOFF_RECORDED = None
    _STOPPED.clear()
    _TAIL_CACHE.clear()
    _CALLS.clear()
    _CALLS.update(limit=None, used=0, hit=False)
    _DAY.clear()
    _DAY.update(record=True, hit=False, error=False)


# =============================================================================================================================
# lazy imports (one module failing never breaks another; the sender is a script module, loaded the way auto_negotiator does)
# =============================================================================================================================
def _script(name: str) -> Any:
    from core.script_loader import load                         # thread-safe (v5.6: a half-imported module crashed the SMS worker)
    return load(name)


def _na() -> Any:
    """The national sender's module (its loader, refusal(), locks, atomic writer, state and caps)."""
    return _script("national_autopilot")


def _sniper() -> Any:
    _na()
    return _script("bom_price_drop_sniper")


def _sg() -> Any:
    from engine import send_state_gate as sg
    return sg


def _hc() -> Any:
    from engine import human_copy as hc
    return hc


def _rules() -> Any:
    return _na().state_rules()


def _aware(now: datetime | None) -> datetime:
    if now is None:
        return datetime.now(ET)
    return now if now.tzinfo else now.replace(tzinfo=ET)


def _month(now: datetime | None = None) -> str:
    return _aware(now).astimezone(timezone.utc).strftime("%Y-%m")


def _env_key(name: str) -> str:
    if not os.environ.get(name):
        from core.config import load_dotenv
        load_dotenv()
    return (os.environ.get(name) or "").strip()


# =============================================================================================================================
# policy
# =============================================================================================================================
def _num(v: Any) -> float | None:
    if isinstance(v, bool) or v is None:
        return None
    if isinstance(v, (int, float)):
        return float(v) if math.isfinite(float(v)) else None
    try:
        f = float(str(v).replace(",", "").replace("$", "").strip())
    except ValueError:
        return None
    return f if math.isfinite(f) else None


def _at(raw: dict[str, Any], *paths: tuple[str, ...]) -> Any:
    for path in paths:
        cur: Any = raw
        for key in path:
            cur = cur.get(key) if isinstance(cur, dict) else None
        if cur is not None:
            return cur
    return None


def _band(raw: dict[str, Any]) -> tuple[float | None, float | None]:
    price = _at(raw, ("listing", "price"), ("price",))                 # config/pilot_policy.yaml: listing.price {min, max}
    if isinstance(price, dict):
        return _num(price.get("min")), _num(price.get("max"))
    for key in ("listing_price_band", "price_band", "listing_band"):
        v = _at(raw, (key,), ("listing", key))
        if isinstance(v, (list, tuple)) and len(v) == 2:
            return _num(v[0]), _num(v[1])
        if isinstance(v, dict):
            return _num(v.get("min", v.get("low"))), _num(v.get("max", v.get("high")))
    lo = _num(_at(raw, ("listing", "price_min"), ("listing", "min_price"), ("price_min",), ("listing_price_min",), ("min_price",)))
    hi = _num(_at(raw, ("listing", "price_max"), ("listing", "max_price"), ("price_max",), ("listing_price_max",), ("max_price",)))
    return lo, hi


def _market_key(text: Any) -> str:
    return re.sub(r"[^a-z0-9]+", "_", str(text or "").strip().lower()).strip("_")


def _text_items(value: Any) -> list[Any]:
    """The items of a YAML list (a single string counts as one item; anything else: none)."""
    if isinstance(value, str):
        return [value]
    return list(value) if isinstance(value, (list, tuple)) else []


def _market_screen(v: dict[str, Any]) -> dict[str, int]:
    """A market's OWN listing screen numbers, only those it states and that are sane: "price_min" / "price_max" from its `price`
    ({min, max} or [min, max]: both, 10,000 <= min < max <= 2,000,000) and "min_dom" from its `min_dom` (or min_days_on_market, 0-365).
    {} when it states none: the policy-wide screen applies (screen_numbers)."""
    out: dict[str, int] = {}
    price = v.get("price")
    lo, hi = ((_num(price.get("min")), _num(price.get("max"))) if isinstance(price, dict) else
              (_num(price[0]), _num(price[1])) if isinstance(price, (list, tuple)) and len(price) == 2 else (None, None))
    if lo is not None and hi is not None and 10_000 <= lo < hi <= 2_000_000:
        out.update(price_min=int(lo), price_max=int(hi))
    dom = _num(v.get("min_dom", v.get("min_days_on_market")))
    if dom is not None and 0 <= dom <= 365:
        out["min_dom"] = int(dom)
    return out


def _markets(raw: Any) -> dict[str, dict[str, Any]]:
    """config/pilot_policy.yaml `markets:` -> {key: {"key", "label", "state", "county", "county_fips", "zips", "tier", "exclude_zips",
    "exclude_cities"[, "price_min", "price_max", "min_dom"]}}, in the file's order. `tier` is one of MARKET_TIERS (a missing or unreadable
    tier: 1 for the three FALLBACK_MARKETS keys, the sprint's original markets, else 2: an unreadable tier is never promoted or demoted to
    the spillover tier); exclude_zips / exclude_cities are the Ohio point-of-sale suburbs a market leaves out (the refill asks
    engine.quant_pricing.pilot_market_for about each candidate, which reads the same lists from the raw policy). price_min / price_max /
    min_dom are present only when the market states its own screen (_market_screen; the tier 3 markets' $50K-$195K and 60 days)."""
    pairs: list[tuple[str, Any]] = []
    if isinstance(raw, dict):
        pairs = [(str(k), v) for k, v in raw.items()]
    elif isinstance(raw, list):
        pairs = [(str(v.get("key") or v.get("city") or v.get("name") or v.get("label") or ""), v) for v in raw if isinstance(v, dict)]
    out: dict[str, dict[str, Any]] = {}
    for key, v in pairs:
        if not isinstance(v, dict):
            continue
        k = _market_key(key or v.get("city") or v.get("label"))
        fb = FALLBACK_MARKETS.get(k, {})
        state = str(v.get("state") or fb.get("state") or "").strip().upper()
        zips = [z for z in (re.sub(r"\D", "", str(x))[:5] for x in (v.get("zips") or v.get("zip_codes") or v.get("zip") or [])) if len(z) == 5]
        zips = zips or list(fb.get("zips") or [])
        fips = re.sub(r"\D", "", str(v.get("county_fips") or v.get("fips") or fb.get("county_fips") or ""))
        county = re.sub(r"(?i)\s+county$", "", str(v.get("county") or fb.get("county") or "").strip())
        label = str(v.get("label") or v.get("city") or v.get("name") or fb.get("label") or key.replace("_", " ").title()).strip()
        tier = v.get("tier")
        if isinstance(tier, bool) or not isinstance(tier, int) or tier not in MARKET_TIERS:
            tier = 1 if k in FALLBACK_MARKETS else 2
        ex_zips = list(dict.fromkeys(z for z in (re.sub(r"\D", "", str(x))[:5] for x in _text_items(v.get("exclude_zips"))) if len(z) == 5))
        ex_cities = list(dict.fromkeys(" ".join(x.split()) for x in _text_items(v.get("exclude_cities")) if isinstance(x, str) and x.strip()))
        if k and len(state) == 2 and zips:
            out[k] = {"key": k, "label": label, "state": state, "county": county, "county_fips": fips if len(fips) == 5 else "",
                      "zips": zips, "tier": tier, "exclude_zips": ex_zips, "exclude_cities": ex_cities, **_market_screen(v)}
    return out


def market_tier(m: dict[str, Any] | None) -> int:
    """A normalized market's tier (2 when it carries none it could use)."""
    t = (m or {}).get("tier")
    return t if isinstance(t, int) and not isinstance(t, bool) and t in MARKET_TIERS else 2


SPILLOVER_ROTATE = True     # v7.0c: the spillover markets start at a different market each hour
SPILLOVER_RESERVE = 0.35    # v7.0c: the share of a refill's provider calls and time kept back for the spillover (tier 3) markets


def spillover_reserve() -> float:
    """SPILLOVER_RESERVE, or env SPILLOVER_RESERVE (0 turns the reserve off; clamped to 0-0.8)."""
    raw = os.environ.get("SPILLOVER_RESERVE")
    try:
        val = float(raw) if raw not in (None, "") else float(SPILLOVER_RESERVE)
    except ValueError:
        val = float(SPILLOVER_RESERVE)
    return max(0.0, min(0.8, val))


SPILLOVER_ALTERNATE = True   # v7.0d: every other live refill pulls the spillover markets FIRST, before tiers 1-2
DUP_SKIP = True              # v7.0d: a tier 1-2 ZIP whose last pull was mostly duplicates is not asked again for DUP_SKIP_HOURS
DUP_SKIP_RATIO = 0.8
DUP_SKIP_MIN = 6             # candidates a ZIP must have shown in one run before its ratio counts
DUP_SKIP_HOURS = 12.0


def spill_first_turn(seq: int) -> bool:
    """Does this refill (its sequence number in the run state) pull the spillover markets first? Every other run."""
    return bool(SPILLOVER_ALTERNATE) and int(seq) % 2 == 1


def dup_skip_zips(now: datetime) -> frozenset[str]:
    """The ZIPs still inside their duplicate-skip window (run state "dup_zips"); empty when DUP_SKIP is off or the file is unreadable."""
    if not DUP_SKIP:
        return frozenset()
    doc = _read_private_json(run_state_path(), {})
    out = set()
    for z, rec in (doc.get("dup_zips") or {}).items() if isinstance(doc.get("dup_zips"), dict) else []:
        until = _parse_utc(rec.get("until")) if isinstance(rec, dict) else None
        if until is not None and until > _aware(now) and re.fullmatch(r"\d{5}", str(z)):
            out.add(str(z))
    return frozenset(out)


def dup_skip_update(stats: dict[str, list[int]], now: datetime) -> dict[str, int]:
    """After a live refill: a ZIP that showed DUP_SKIP_MIN+ candidates, DUP_SKIP_RATIO+ of them duplicates, is skipped for DUP_SKIP_HOURS;
    one that showed enough candidates below the ratio is cleared; expired entries are dropped. Returns {"flagged", "cleared"}."""
    res = {"flagged": 0, "cleared": 0}
    if not DUP_SKIP:
        return res
    until = (_aware(now) + timedelta(hours=float(DUP_SKIP_HOURS))).astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    def bump(doc: dict[str, Any]) -> None:
        cur = doc.get("dup_zips") if isinstance(doc.get("dup_zips"), dict) else {}
        for z in list(cur):
            t = _parse_utc((cur.get(z) or {}).get("until")) if isinstance(cur.get(z), dict) else None
            if t is None or t <= _aware(now):
                cur.pop(z, None)
        for z, (n, dup) in stats.items():
            if not re.fullmatch(r"\d{5}", str(z)) or n < DUP_SKIP_MIN:
                continue
            if dup / n >= DUP_SKIP_RATIO:
                cur[z] = {"until": until, "seen": int(n), "dup": int(dup)}
                res["flagged"] += 1
            elif cur.pop(z, None) is not None:
                res["cleared"] += 1
        doc["dup_zips"] = cur
    with contextlib.suppress(OSError, TimeoutError):
        _update_run_state(bump)
    return res


def next_refill_seq() -> int:
    """This live refill's sequence number (run state "refill_seq", counted up by one); 0 when the file can't be written."""
    box = {"seq": 0}

    def bump(doc: dict[str, Any]) -> None:
        box["seq"] = int(_num(doc.get("refill_seq")) or 0) + 1
        doc["refill_seq"] = box["seq"]
    try:
        _update_run_state(bump)
    except (OSError, TimeoutError):
        return 0
    return box["seq"]


def refill_turn_seq(dry: bool) -> int:
    """The sequence number spill_first_turn reads: 0 for a dry run (it writes nothing, so it never takes a turn), else next_refill_seq()."""
    return 0 if dry else next_refill_seq()


def rotate_spillover(markets: list[dict[str, Any]], now: datetime) -> list[dict[str, Any]]:
    """The spillover markets starting at a different one each hour, so a run that runs out of time never starves the same markets."""
    if not markets or not SPILLOVER_ROTATE:
        return list(markets)
    start = int(_aware(now).timestamp() // 3600) % len(markets)
    return markets[start:] + markets[:start]


def spillover(m: dict[str, Any] | None) -> bool:
    """Is this a spillover market (tier 3 and up): no room in a refill's first pass, no RentCast top-up?"""
    return market_tier(m) >= SPILLOVER_TIER


def screen_numbers(pol: dict[str, Any], market: dict[str, Any] | None = None) -> tuple[int, int, int]:
    """(price_min, price_max, min_dom) the listing screen holds a listing to: the market's own numbers where it states them (a tier 3
    market's $50K-$195K and 60+ days), else the policy's. A market's band is used whole (both ends), never mixed with the policy's."""
    m = market if isinstance(market, dict) else {}
    lo, hi = (m["price_min"], m["price_max"]) if m.get("price_min") and m.get("price_max") else (pol["price_min"], pol["price_max"])
    dom = m["min_dom"] if isinstance(m.get("min_dom"), int) and not isinstance(m.get("min_dom"), bool) else pol["min_dom"]
    return int(lo), int(hi), int(dom)


def _market_of_zip(pol: dict[str, Any], zip_code: Any) -> dict[str, Any] | None:
    """The policy's market whose ZIP list holds this ZIP (the first in file order), else None."""
    z = re.sub(r"\D", "", str(zip_code or ""))[:5]
    if len(z) != 5:
        return None
    return next((m for m in (pol.get("markets") or {}).values() if isinstance(m, dict) and z in (m.get("zips") or [])), None)


def _budget_value(raw: Any, *names: str) -> float | None:
    for name in names:
        v = raw.get(name) if isinstance(raw, dict) else None
        if isinstance(v, dict):
            v = v.get("monthly", v.get("cap", v.get("limit")))
        n = _num(v)
        if n is not None and n >= 0:
            return n
    return None


def _whole(v: Any, lo: float, hi: float) -> int | None:
    """A whole number inside [lo, hi], else None (a fraction, a bool, text or an out-of-range value is not a count)."""
    n = _num(v)
    return int(n) if n is not None and n == int(n) and lo <= n <= hi else None


def _units(raw: dict[str, Any]) -> tuple[int, int]:
    """listing.units {min, max} (or [min, max]); the pilot's 1-4 when absent or outside 1 <= min <= max <= 4."""
    v = _at(raw, ("listing", "units"), ("units",))
    pair = (v.get("min"), v.get("max")) if isinstance(v, dict) else tuple(v) if isinstance(v, (list, tuple)) and len(v) == 2 else (None, None)
    lo, hi = _whole(pair[0], 1, 4), _whole(pair[1], 1, 4)
    return (lo, hi) if lo is not None and hi is not None and lo <= hi else FALLBACK_UNITS


def _queue_knob(raw: dict[str, Any], name: str) -> float:
    """One capacity / overnight knob (QUEUE_KNOBS): `queue.<name>` of this raw policy read with engine.quant_pricing.pilot_knob (its own
    shipped value when the policy states none), held to the sane range here; QUEUE_KNOBS' shipped value when it is missing, unreadable or
    out of range (a broken knob falls back, never stops a refill)."""
    shipped, lo, hi = QUEUE_KNOBS[name]
    try:
        from engine import quant_pricing as qp
        value = _num(qp.pilot_knob(f"queue.{name}", raw))
    except Exception:                                           # noqa: BLE001 - an older quant_pricing (no such knob) or a broken reader
        value = None
    return float(value) if value is not None and math.isfinite(value) and lo <= value <= hi else shipped


def _queue_knobs(raw: dict[str, Any]) -> dict[str, Any]:
    """queue.target_depth (the capacity-driven target's floor) and queue.max_new_per_refill (max_new accepted too), with the fallbacks when
    missing or out of range; plus the QUEUE_KNOBS (capacity_multiple, target_depth_max, overnight_max_new_per_refill,
    overnight_pull_multiple) through _queue_knob. Counts are whole numbers, the two multiples may be fractions."""
    q = raw.get("queue") if isinstance(raw.get("queue"), dict) else {}
    depth = _whole(q.get("target_depth"), 0, QUEUE_KNOBS["target_depth_max"][2])
    new = _whole(q.get("max_new_per_refill", q.get("max_new")), 0, MAX_NEW_CAP)
    return {"target_depth": FALLBACK_QUEUE["target_depth"] if depth is None else depth,
            "max_new": FALLBACK_QUEUE["max_new"] if new is None else new,
            "capacity_multiple": _queue_knob(raw, "capacity_multiple"),
            "target_depth_max": int(_queue_knob(raw, "target_depth_max")),
            "overnight_max_new_per_refill": int(_queue_knob(raw, "overnight_max_new_per_refill")),
            "overnight_pull_multiple": _queue_knob(raw, "overnight_pull_multiple")}


def _warmup(raw: dict[str, Any]) -> tuple[list[int], int]:
    steps = raw.get("pool5_plus_ramp")
    caps = [_whole(s, 1, 500) for s in steps] if isinstance(steps, (list, tuple)) and steps else []
    days = _whole(raw.get("pool5_plus_ramp_days"), 1, 365)
    return ([c for c in caps if c is not None] if caps and None not in caps else list(WARMUP_STEPS)), (days or WARMUP_DAYS)


def _pacing_plan(raw: Any) -> dict[str, Any]:
    """config/pilot_policy.yaml `pacing:` -> {"reserved": [account...], "steady": {account: daily}, "recovery": {account: {"rate", "then",
    "ramp_to"}}, "warmup": [daily...], "warmup_days": n}. A mailbox entry is "reserved", a number (a steady daily cap) or
    {reply_only_until_bounce_below, then, ramp_to}; pool5_plus_ramp / pool5_plus_ramp_days set the warm-up. Mailboxes the section does not
    name get no sprint rule; an entry that cannot be read keeps that mailbox's FALLBACK_PACING rule. No section at all = FALLBACK_PACING."""
    if not isinstance(raw, dict) or not raw:
        return copy.deepcopy(FALLBACK_PACING)
    fb = FALLBACK_PACING
    plan: dict[str, Any] = {"reserved": [], "steady": {}, "recovery": {}}
    plan["warmup"], plan["warmup_days"] = _warmup(raw)
    for key, v in raw.items():
        acct = str(key).strip().lower()
        if not re.fullmatch(r"primary|pool\d+", acct):
            continue
        if isinstance(v, str) and v.strip().lower() == "reserved":
            plan["reserved"].append(acct)
            continue
        if isinstance(v, dict):
            rate = _num(v.get("reply_only_until_bounce_below", v.get("rate")))
            then, top = _whole(v.get("then"), 0, 500), _whole(v.get("ramp_to"), 0, 500)
            if rate is not None and 0 < rate < 1 and then is not None and top is not None and then <= top:
                plan["recovery"][acct] = {"rate": rate, "then": then, "ramp_to": top}
                continue
        else:
            n = _whole(v, 0, 500)
            if n is not None:
                plan["steady"][acct] = n
                continue
        if acct in fb["reserved"]:                                       # unreadable: that mailbox's built-in rule, never a looser guess
            plan["reserved"].append(acct)
        elif acct in fb["steady"]:
            plan["steady"][acct] = fb["steady"][acct]
        elif acct in fb["recovery"]:
            plan["recovery"][acct] = dict(fb["recovery"][acct])
    return plan


def normalize_policy(raw: dict[str, Any] | None) -> dict[str, Any]:
    """The pilot policy in one shape, whatever keys config/pilot_policy.yaml uses: a band (listing.price {min, max}; also
    "listing_price_band": [lo, hi] or {"min", "max"}, or price_min / price_max), min_days_on_market (or listing.min_dom), units
    (listing.units {min, max}), "markets" (a mapping or a list of {key / city, state, county, county_fips or fips, zips, tier, price,
    min_dom}), "budgets" (hunter_searches_month / serper_queries_month / apify_usd_month, or hunter / serper / apify_usd), "queue"
    (target_depth, max_new_per_refill and the QUEUE_KNOBS: _queue_knobs) and "pacing" (see _pacing_plan). Anything missing or out of a
    sane range falls back to the FALLBACK_* constants; budgets never exceed the hard caps here. The listing screen is the one the policy's
    `listing:` block states, except where a market states its own price band and min_dom (screen_numbers: the tier 3 markets)."""
    raw = raw if isinstance(raw, dict) else {}
    lo, hi = _band(raw)
    if not (lo and hi and 10_000 <= lo < hi <= 2_000_000):
        lo, hi = float(FALLBACK_PRICE_MIN), float(FALLBACK_PRICE_MAX)
    dom = _num(_at(raw, ("listing", "min_days_on_market"), ("listing", "min_dom"), ("min_days_on_market",), ("min_dom",),
                   ("dom_min",), ("days_on_market_min",)))
    if dom is None or not 0 <= dom <= 365:
        dom = float(FALLBACK_MIN_DOM)
    units_min, units_max = _units(raw)
    markets = _markets(raw.get("markets")) or _markets(copy.deepcopy(FALLBACK_MARKETS))
    budgets_raw = raw.get("budgets") or raw.get("api_budgets") or {}
    hunter = _budget_value(budgets_raw, "hunter_searches_month", "hunter", "hunter_monthly", "hunter_searches_per_month", "hunter_searches")
    serper = _budget_value(budgets_raw, "serper_queries_month", "serper", "serper_monthly", "serper_searches_per_month", "serper_searches")
    apify = _budget_value(budgets_raw, "apify_usd_month", "apify_usd", "apify_monthly_usd", "apify")
    return {"name": str(raw.get("name") or POLICY_NAME), "price_min": int(lo), "price_max": int(hi), "min_dom": int(dom),
            "units_min": units_min, "units_max": units_max, "markets": markets,
            "budgets": {"hunter": int(min(hunter if hunter is not None else HUNTER_MONTHLY_CAP, HUNTER_MONTHLY_CAP)),
                        "serper": int(min(serper if serper is not None else SERPER_MONTHLY_CAP, SERPER_MONTHLY_CAP)),
                        "apify_usd": float(min(apify if apify is not None else APIFY_MONTHLY_CEILING_USD, APIFY_MONTHLY_CEILING_USD))},
            "queue": _queue_knobs(raw), "pacing": _pacing_plan(raw.get("pacing"))}


def policy() -> dict[str, Any]:
    """engine.quant_pricing.pilot_policy(), normalized; merges EXPANDED_MARKETS (Fort Wayne, San Antonio, Houston) when active."""
    raw: Any = {}
    try:
        from engine import quant_pricing as qp
        fn = getattr(qp, "pilot_policy", None)
        raw = fn() if callable(fn) else {}
    except Exception:                                           # noqa: BLE001 - a broken policy file falls back, never stops the refill
        raw = {}
    pol = normalize_policy(raw if isinstance(raw, dict) else {})
    if isinstance(raw, dict) and raw.get("markets"):
        extra = _markets(copy.deepcopy(EXPANDED_MARKETS))
        for k, m in extra.items():
            pol["markets"].setdefault(k, m)
        if REVERSE_MARKETS:                                     # v7.1: metros 2+ locked buy boxes want (engine/reverse_wholesale)
            try:
                from engine import reverse_wholesale
                for k, m in _markets(copy.deepcopy(reverse_wholesale.reverse_markets())).items():
                    pol["markets"].setdefault(k, m)
            except Exception:                                   # noqa: BLE001 - never stops the refill
                pass
    return pol


def band_text(pol: dict[str, Any] | None = None) -> str:
    """"$60K-$230K" from the policy band (rounded to thousands)."""
    pol = pol or policy()
    return f"${int(pol['price_min']) // 1000}K-${int(pol['price_max']) // 1000}K"


# =============================================================================================================================
# Touch-1 copy (e-mail and the operator's hand-sent texts)
# =============================================================================================================================
def greeting_name(name: Any) -> str:
    """The person's first name for "Hi <First>,"; "there" for a team, office or brokerage name, or anything that is not plainly a name."""
    raw = " ".join(re.sub(r"\(.*?\)", " ", str(name or "")).replace(",", " ").split())
    if not raw or _TEAM_NAME.search(raw):
        return "there"
    tok = re.split(r"[\s/&]+", raw)[0].strip(".")
    if len(tok) < 2 or tok.lower() in {"mr", "mrs", "ms", "dr"} or not tok.replace("-", "").replace("'", "").isalpha():
        return "there"
    return tok.capitalize() if tok.isupper() or tok.islower() else tok


def sign_off_tail() -> str:
    """The sign-off exactly as scripts/bom_price_drop_sniper.py builds its openers' (sign_off: the "Thanks," block of an existing queue
    item through the sender's clean_footer, else "Thanks," / first name / "<name>, <postal>" / the opt-out line from the operator's
    settings), with any statutory disclosure lines taken out: those are added per state at the top of the body, never copied from
    another state's item."""
    na = _na()
    hc = _hc()
    try:
        mtime = na.QUEUE_PATH.stat().st_mtime_ns
    except OSError:
        mtime = -1
    op = hc.operator()
    key = (str(na.QUEUE_PATH), mtime, tuple(sorted(op.items())))
    if key in _TAIL_CACHE:
        return _TAIL_CACHE[key]
    try:
        doc = na.read_json(na.QUEUE_PATH, {}) or {}
    except Exception:                                           # noqa: BLE001 - a damaged queue: the operator's settings build the tail
        doc = {}
    items = [i for i in ((doc.get("items") if isinstance(doc, dict) else None) or []) if isinstance(i, dict)]
    protected = _sg().protected_texts(_rules())

    def clean(tail: Any) -> str:
        lines = [ln for ln in str(tail).split("\n") if not any(t in ln for t in protected)]
        return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).rstrip()
    out = clean(_sniper().sign_off(items))
    if not _tail_complete(out):                                 # a copied tail without the postal line or the opt-out: the sniper's own
        out = clean(_sniper().sign_off([]))                     # settings-built tail instead (the refill checks that one before sourcing)
    _TAIL_CACHE.clear()
    _TAIL_CACHE[key] = out
    return out


_POSTAL_LINE = re.compile(r"\b[A-Z]{2}\s+\d{5}\b")


def _tail_complete(tail: str) -> bool:
    """The parts the sender's copy rules require of every cold body's tail: the "Thanks," sign-off, a postal line and an opt-out line."""
    return tail.startswith("Thanks,") and bool(_POSTAL_LINE.search(tail)) and _hc().has_opt_out_line(tail)


def _disclosure_block(state: str) -> list[str]:
    lines = _sg().disclosure_lines(state, _rules())
    return [*lines, ""] if lines else []


TOUCH1_SHORT = True                # v6.6 Part F (tests written before v6.6 pin the numbered three-question opener: conftest `_pre_v66_defaults`)
TOUCH1_CONVERSION_V78 = True       # v7.8: 2-sentence listing-referencing opener + 5-sec vacancy & cash flexibility question (no 3Q homework)
PHOTO_ASK_MAX = 5                  # the listing already shows this many photos: never ask for photos


def photo_count(row: dict[str, Any]) -> int:
    """How many photos the listing payload carries (counted BEFORE the photo fields are stripped; nothing is fetched)."""
    n = 0
    for k, v in (row or {}).items():
        if "photo" not in str(k).lower():
            continue
        if isinstance(v, list):
            n += len(v)
        elif isinstance(v, str) and v.strip():
            n += len([x for x in re.split(r"[,\s]+", v) if x.startswith("http")]) or 1
        elif isinstance(v, int) and "count" in str(k).lower():
            n = max(n, v)
    raw = (row or {}).get("raw")
    return n if n or not isinstance(raw, dict) else photo_count(raw)


def _listing_media():
    from engine import listing_media
    return listing_media


def touch1_listing_body(c: dict[str, Any]) -> str:
    """The price-free Touch-1 opener to a listing agent. c: {"agent_name", "street", "city", "state", "zip"[, "property_class"]}.
    Statutory lines first for a state that requires them (Indiana), the sniper's sign-off last.
    No money, no contract wording, no assignment wording: it passes the sender's copy_problems, the linter and the state gate. A lot
    (property_class "land") gets the same note with lot questions in place of the systems question."""
    hc = _hc()
    state = str(c.get("state") or "").strip().upper()
    raw_street = str(c.get("street") or "").strip()
    street = hc.street(raw_street) or raw_street
    land = str(c.get("property_class") or "").strip().lower() == "land"
    from engine import outreach_policy
    lines: list[str] = [] if outreach_policy.INDIANA_BELOW_SIGNATURE else _disclosure_block(state)
    ESTATE_LISTING = outreach_policy.ESTATE_LISTING
    if TOUCH1_CONVERSION_V78:
        estate = bool(ESTATE_LISTING.search(str(c.get("description") or "")))
        if land:
            ask = "Is it still available, and are utilities at the street?"
        elif estate:
            ask = "Is it currently vacant, and would the estate consider a quick as-is cash offer?"
        else:
            ask = "Is it currently vacant, and would the seller have any flexibility on a fast as-is cash close?"
        lines += [f"Hi {greeting_name(c.get('agent_name'))},", "",
                  f"I saw the {street} listing and buy houses in the area as-is for cash. {ask}",
                  "", sign_off_tail()]
        body = "\n".join(lines)
        if outreach_policy.INDIANA_BELOW_SIGNATURE and (disc := _sg().disclosure_lines(state, _rules())):
            body = outreach_policy.place_disclosure_below_signature(body, "\n".join(disc))
        return body
    if TOUCH1_SHORT:                    # v6.6 Part F: 2 short sentences, ONE question, never the seller's price (the ask is public), no photo
        estate = bool(ESTATE_LISTING.search(str(c.get("description") or "")))      # ask when the listing already shows 5+ photos
        if land:
            ask = "Is it still available, and are water and sewer at the street?"
        elif estate:
            ask = "Is it still available, or still subject to probate approval?"
        elif int(c.get("photo_count") or 0) >= PHOTO_ASK_MAX or _listing_media().listing_has_photos(c):   # v6.7: photos online
            ask = "Is it still available, and is it vacant or tenant-occupied?"
        else:
            ask = "Is it still available, and could the seller share a few interior photos?"
        lines += [f"Hi {greeting_name(c.get('agent_name'))},", "", f"I'm an individual investor interested in {street}, buying as-is for cash. {ask}",
                  "", sign_off_tail()]
        body = "\n".join(lines)
        if outreach_policy.INDIANA_BELOW_SIGNATURE and (disc := _sg().disclosure_lines(state, _rules())):
            body = outreach_policy.place_disclosure_below_signature(body, "\n".join(disc))
        return body
    lines += [f"Hi {greeting_name(c.get('agent_name'))},", "",
              f"I'm an individual investor interested in {street}. Is it still available?", ""]
    estate = bool(ESTATE_LISTING.search(str(c.get("description") or "")))
    if land:
        lines += ["(1) Is this still subject to estate or probate approval?" if estate else "(1) Is the lot vacant?",
                  "(2) Is there a survey, and are water and sewer at the street? Any lot photos?"]
    else:
        lines += ["(1) Is this still subject to estate or probate approval?" if estate else "(1) Is it vacant or tenant-occupied?",
                  "(2) Ages of the roof, furnace and water heater? Interior photos or a short video?"]
    lines += ["(3) What price does the seller have in mind?"]
    lines += ["", sign_off_tail()]
    body = "\n".join(lines)
    if outreach_policy.INDIANA_BELOW_SIGNATURE and (disc := _sg().disclosure_lines(state, _rules())):
        body = outreach_policy.place_disclosure_below_signature(body, "\n".join(disc))
    return body


def band_allowed(state: str) -> bool:
    """A rounded price band may go in a buyer note only for a state whose send-gate entry exists and does not forbid naming a property's
    price (no_property_marketing). No entry (an unlisted state, "US", an unreadable rule file) = no band: the cautious choice."""
    entry = getattr(_rules(), "entries", {}).get(str(state or "").strip().upper())
    return entry is not None and not getattr(entry, "no_property_marketing", False)


TEASER_STATES = {"MI", "AL"}       # v6.2 step 7: the buy-box teaser (area, product, a $25K-rounded band at most where a price may be named)


def band_25k(pol: dict[str, Any] | None = None) -> str:
    """The policy band rounded OUTWARD to $25K: $50K-$230K -> "$50K-$250K"."""
    pol = pol or policy()
    lo = int(pol["price_min"]) // 25_000 * 25
    hi = -(-int(pol["price_max"]) // 25_000) * 25
    return f"${lo}K-${hi}K"


def buy_box_teaser(b: dict[str, Any]) -> str:
    """The Michigan / Alabama buyer note: the area name, the product and (Alabama only: Michigan forbids a price, street or photo in buyer
    marketing) a band rounded to $25K, then the buy-box question. No street, no house's price, no photo, no assignment wording."""
    state = str(b.get("state") or "").strip().upper()
    market = str(b.get("market") or "").strip() or "your market"
    product = str(b.get("product") or "").strip() or "single-family and small multifamily houses that need work"
    band = f" in the {band_25k()} range" if band_allowed(state) else ""
    lines = _disclosure_block(state)
    if b.get("deal"):
        # 2026-12-12 (a Detroit deal: 6 Detroit pitches held as "duplicate_body", the same buy-box question a Detroit deal had sent them):
        # a live deal's note is about THAT house (product, size as the listing states it, the area) and asks for "Confirmed" first.
        # Still no street, price or photo (Michigan); Alabama keeps its rounded band.
        size = []
        if re.fullmatch(r"\d(?:\.\d)?", str(b.get("beds") or "")):
            size.append(f"{b['beds']} bed")
        if re.fullmatch(r"\d(?:\.\d)?", str(b.get("baths") or "")):
            size.append(f"{b['baths']} bath")
        try:
            if int(float(b.get("sqft") or 0)) >= 300:
                size.append(f"about {int(float(b['sqft'])):,} sq ft")
        except (TypeError, ValueError):
            pass
        what = str(b.get("unit") or "single-family house")
        detail = f" ({', '.join(size)})" if size else ""
        lines += [f"Hi {greeting_name(b.get('contact_name'))},", "",
                  f"I have an as-is {what}{detail} around {market}{band} that needs work, and I'm looking for the right cash buyer for it. Reply "
                  "Confirmed if you'll work through Khatri Acquisitions and won't contact the seller or listing agent directly, and I'll "
                  "send the details. If it isn't a fit, what's your buy box?", "", sign_off_tail()]
        return "\n".join(lines)
    lines += [f"Hi {greeting_name(b.get('contact_name'))},", "",
              f"I'm sourcing {product} around {market}{band}, and I'd like to send the ones that fit you first. What's your buy box: "
              "areas, price range, rehab level, and how fast you can close?", "", sign_off_tail()]
    return "\n".join(lines)


def touch1_partner_body(b: dict[str, Any]) -> str:
    """The Touch-1 buy-box question to a cash buyer. b: {"contact_name" or "company", "market", "state"}. No street, no assignment
    wording; the policy's price band only where the state allows a price in buyer marketing."""
    state = str(b.get("state") or "").strip().upper()
    market = str(b.get("market") or "").strip() or "your market"
    band = f", mostly {band_text()}" if band_allowed(state) else ""
    lines = _disclosure_block(state)
    lines += [f"Hi {greeting_name(b.get('contact_name'))},", "",
              f"I'm sourcing as-is houses that need work in {market}{band}, and I'd like to send the ones that fit you first. What's "
              "your buy box: areas, price range, rehab level, and how fast you can close?", "", sign_off_tail()]
    return "\n".join(lines)


def legal_name() -> str:
    """The operator's legal name, from the statutory-disclosure rule (the same source scripts/export_sms_pack.signer uses)."""
    names = [d.legal_name for d in getattr(_rules(), "required", {}).values() if getattr(d, "legal_name", "")]
    if not names:
        raise RuntimeError("no legal name in send_gate.required_disclosures: texts are never written unsigned")
    return names[0]


def sms_listing_text(c: dict[str, Any]) -> str:
    """The hand-sent text to a listing agent: scripts/export_sms_pack.sms_text (EMD terms first, Indiana lines prepended)."""
    esp = _script("export_sms_pack")
    state = str(c.get("state") or "").strip().upper()
    row = {"ListingAgent_Name": c.get("agent_name") or "", "Address": _hc().street(str(c.get("street") or "")) or str(c.get("street") or ""),
           "Market": f"{str(c.get('city') or '').strip()}, {state}"}
    try:
        return esp.sms_text(row, state, _rules())
    except SystemExit as exc:                                   # its signer() exits when no legal name is configured: an error here, not an exit
        raise RuntimeError("no legal name in send_gate.required_disclosures: texts are never written unsigned") from exc


def sms_buyer_text(b: dict[str, Any]) -> str:
    """The hand-sent buy-box text to a cash buyer (Indiana lines first; the band only where buyer marketing may name a price)."""
    state = str(b.get("state") or "").strip().upper()
    market = str(b.get("market") or "").strip() or "your market"
    band = f" ({band_text()})" if band_allowed(state) else ""
    body = (f"Hi {greeting_name(b.get('contact_name'))}, I'm sourcing as-is houses in {market}{band}. What's your buy box: areas, "
            f"price range, rehab level, how fast you close? {legal_name()}.")
    return " ".join([*_sg().disclosure_lines(state, _rules()), body])


# =============================================================================================================================
# private state files (atomic, mode 600) and their lock
# =============================================================================================================================
def state_dir() -> Path:
    return Path(os.environ.get("LEAD_SOURCING_STATE_DIR") or ROOT / "state")


def sms_queue_path() -> Path:
    return state_dir() / "sms_copy_paste_queue.json"


def quarantine_path() -> Path:
    return state_dir() / "quarantine.json"


def flip_agents_path() -> Path:
    return state_dir() / "flip_agents.json"


def run_state_path() -> Path:
    return state_dir() / "lead_sourcing_state.json"


def ledger_path() -> Path:
    return Path(os.environ.get("LEAD_SOURCING_DB") or state_dir() / "lead_sourcing_cache.db")


def _write_private_json(path: Path, data: Any) -> None:
    """temp file in the same folder (mode 600 from mkstemp), fsync, os.replace: a crash never leaves a half-written file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, indent=1, ensure_ascii=False, default=str)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


def _read_private_json(path: Path, default: Any, *, set_aside: bool = False) -> Any:
    """Missing = a copy of `default`. Unreadable or the wrong shape = a copy of `default`; with `set_aside` (a read-modify-write that is
    about to replace the file) the damaged file is first moved to <name>.corrupt-<time> (kept, never deleted), so the rewrite never loses
    it. A plain read changes nothing on disk (a dry run writes nothing)."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return copy.deepcopy(default)
    except (OSError, ValueError):
        data = None
    if isinstance(data, type(default)) and not (isinstance(default, dict) and "rows" in default and not isinstance(data.get("rows", []), list)):
        return data
    if set_aside:
        with contextlib.suppress(OSError):
            os.replace(path, path.with_name(f"{path.name}.corrupt-{datetime.now(timezone.utc):%Y%m%dT%H%M%SZ}"))
    return copy.deepcopy(default)


@contextlib.contextmanager
def _state_lock(name: str = "lead_sourcing", timeout: float = 20.0) -> Iterator[None]:
    """An exclusive flock on <state_dir>/.<name>.lock around a read-modify-write of one of this module's files; re-entrant per thread."""
    held = getattr(_LOCAL, "held", None)
    if held is None:
        held = _LOCAL.held = {}
    if held.get(name):
        held[name] += 1
        try:
            yield
        finally:
            held[name] -= 1
        return
    state_dir().mkdir(parents=True, exist_ok=True)
    fh = open(state_dir() / f".{name}.lock", "a+")
    deadline = time.monotonic() + timeout
    try:
        while True:
            try:
                fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError:
                if time.monotonic() > deadline:
                    raise TimeoutError(f"the {name} lock is held by another process")
                time.sleep(0.02)
        held[name] = 1
        try:
            yield
        finally:
            held.pop(name, None)
            with contextlib.suppress(Exception):
                fcntl.flock(fh, fcntl.LOCK_UN)
    finally:
        fh.close()


def _run_state() -> dict[str, Any]:
    return _read_private_json(run_state_path(), {})


def _update_run_state(fn: Callable[[dict[str, Any]], None]) -> None:
    with _state_lock():
        doc = _read_private_json(run_state_path(), {}, set_aside=True)
        fn(doc)
        _write_private_json(run_state_path(), doc)


# =============================================================================================================================
# the paid-provider ledger (monthly budgets, 30-day cache, Apify spend)
# =============================================================================================================================
LEDGER_TIMEOUT = 30.0            # v5.8: seconds to wait for another process's lock (the sender, the orchestrator and the SMS refill worker share it)


def _ledger() -> sqlite3.Connection:
    """The ledger in WAL mode with a 30 s busy wait. v5.8: it was a rollback-journal file with a 10 s wait, shared by three processes, and
    the SMS service's refill worker died on "database is locked" ("Worker cycle failed (OperationalError)")."""
    path = ledger_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(path, timeout=LEDGER_TIMEOUT, isolation_level=None)
    try:
        con.execute(f"PRAGMA busy_timeout={int(LEDGER_TIMEOUT * 1000)}")
        with contextlib.suppress(sqlite3.Error):                # another process mid-write: it stays as it is, WAL next time
            if str(con.execute("PRAGMA journal_mode").fetchone()[0]).lower() != "wal":
                con.execute("PRAGMA journal_mode=WAL")
        _ledger_tables(con)
    except sqlite3.Error:
        con.close()
        raise
    with contextlib.suppress(OSError):
        os.chmod(path, 0o600)
    return con


def _ledger_tables(con: sqlite3.Connection) -> None:
    con.execute("CREATE TABLE IF NOT EXISTS usage (provider TEXT, month TEXT, calls INTEGER, PRIMARY KEY (provider, month))")
    con.execute("CREATE TABLE IF NOT EXISTS cache (key TEXT PRIMARY KEY, at TEXT, value TEXT)")
    con.execute("CREATE TABLE IF NOT EXISTS spend (provider TEXT, month TEXT, usd REAL, PRIMARY KEY (provider, month))")
    con.execute("CREATE TABLE IF NOT EXISTS daily (provider TEXT, day TEXT, scope TEXT, calls INTEGER, PRIMARY KEY (provider, day, scope))")
    con.execute("CREATE TABLE IF NOT EXISTS provider_calls (hour TEXT PRIMARY KEY, calls INTEGER)")    # Realtor.com calls by UTC hour
    # v7.0d: the spillover (tier 3) markets' share of those calls by UTC hour, so the core markets' claim can leave them their rolling-day share
    con.execute("CREATE TABLE IF NOT EXISTS provider_lane_calls (hour TEXT, lane TEXT, calls INTEGER, PRIMARY KEY (hour, lane))")


@contextlib.contextmanager
def _ledger_read() -> Iterator[sqlite3.Connection | None]:
    """The ledger opened read-only (None when it does not exist yet): a read never creates or changes it."""
    path = ledger_path()
    try:
        con = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=LEDGER_TIMEOUT) if path.exists() else None
    except sqlite3.Error:
        con = None
    try:
        yield con
    finally:
        if con is not None:
            con.close()


def _ledger_value(sql: str, args: tuple[Any, ...]) -> Any:
    """One value from the ledger, read-only; None when the ledger or its table is not there yet."""
    with _ledger_read() as con:
        if con is None:
            return None
        try:
            row = con.execute(sql, args).fetchone()
        except sqlite3.Error:
            return None
    return row[0] if row else None


def provider_caps() -> dict[str, int]:
    b = policy()["budgets"]
    return {"hunter": int(min(b["hunter"], HUNTER_MONTHLY_CAP)), "serper": int(min(b["serper"], SERPER_MONTHLY_CAP))}


def used(provider: str, now: datetime | None = None) -> int:
    """This month's calls on record for a provider (read-only)."""
    return int(_ledger_value("SELECT calls FROM usage WHERE provider=? AND month=?", (provider, _month(now))) or 0)


# The search and page-read providers a contact lookup spends. Inside refill_pacing() (the refill's own lookups) each is held to a DAILY
# share of what the refill may take this month, so the hourly business-hours watch can't spend the month's caps in the first days and leave
# the importer's waterfall and the weekly buyer enrichment (which never pace) with nothing.
PACED_PROVIDERS = frozenset({"hunter", "serper", "tavily", "jina", "firecrawl"})
REFILL_RESERVE_SHARE = 0.30            # of each paced provider's monthly cap the refill never takes (kept for the importer and the buyer enrichment)


def _day_key(now: datetime | None = None) -> str:
    return _aware(now).astimezone(timezone.utc).strftime("%Y-%m-%d")      # UTC, like _month: the days add up to the ledger's month


def days_left_in_month(now: datetime | None = None) -> int:
    """Days left in the ledger's (UTC) month, today included (>= 1)."""
    u = _aware(now).astimezone(timezone.utc)
    first_next = (u.replace(day=28) + timedelta(days=4)).replace(day=1)
    return max(1, (first_next.date() - u.date()).days)


def refill_allows(month_calls: int, today_all: int, today_refill: int, cap: int, days_left: int) -> bool:
    """May the refill take one more call of a paced provider now? Never into the reserve (REFILL_RESERVE_SHARE of the month's cap), and
    never above today's share: what is left of the refill's part of the month at the start of today, spread evenly over the days left
    (today included, rounded up, so an unspent day leaves more for the next)."""
    share = int(cap) * (1.0 - REFILL_RESERVE_SHARE)
    if month_calls >= share:
        return False
    before_today = max(0, int(month_calls) - int(today_all))
    allowance = math.ceil(max(0.0, share - before_today) / max(1, int(days_left)))
    return int(today_refill) < allowance


@contextlib.contextmanager
def refill_pacing() -> Iterator[dict[str, int]]:
    """Inside this block (this thread), claim() also holds every PACED_PROVIDERS call to the refill's daily share (refill_allows). Yields
    {provider: calls refused by the pace} (a refused call is simply not made: contact_enrichment moves on to its next step)."""
    prev = getattr(_LOCAL, "pace", None)
    refused: dict[str, int] = {}
    _LOCAL.pace = refused
    try:
        yield refused
    finally:
        _LOCAL.pace = prev


def _daily_calls(con: sqlite3.Connection, provider: str, day: str, scope: str) -> int:
    row = con.execute("SELECT calls FROM daily WHERE provider=? AND day=? AND scope=?", (provider, day, scope)).fetchone()
    return int(row[0]) if row else 0


def claim(provider: str, cap: int, now: datetime | None = None) -> bool:
    """Atomically take one call from this month's allowance BEFORE the call (a crash can never overrun it). False = the budget is spent.
    A paced provider's call is also counted for the day ("all"; and "refill" inside refill_pacing, where the refill's daily share is
    checked in the same transaction). v5.8: a ledger that stays locked (or can't be opened) is False, never an exception: no paid call is
    made without its claim, and the caller's worker keeps running."""
    try:
        con = _ledger()
    except (sqlite3.Error, OSError):
        return False
    try:
        con.execute("BEGIN IMMEDIATE")
        row = con.execute("SELECT calls FROM usage WHERE provider=? AND month=?", (provider, _month(now))).fetchone()
        calls = int(row[0]) if row else 0
        if calls >= int(cap):
            con.execute("ROLLBACK")
            return False
        paced = provider in PACED_PROVIDERS
        pace = getattr(_LOCAL, "pace", None) if paced else None
        day = _day_key(now)
        if pace is not None and not refill_allows(calls, _daily_calls(con, provider, day, "all"), _daily_calls(con, provider, day, "refill"),
                                                  int(cap), days_left_in_month(now)):
            con.execute("ROLLBACK")
            pace[provider] = pace.get(provider, 0) + 1
            return False
        con.execute("INSERT OR REPLACE INTO usage VALUES (?,?,?)", (provider, _month(now), calls + 1))
        if paced:
            for scope in ("all", "refill") if pace is not None else ("all",):
                con.execute("INSERT OR REPLACE INTO daily VALUES (?,?,?,?)", (provider, day, scope, _daily_calls(con, provider, day, scope) + 1))
        con.execute("COMMIT")
        return True
    except sqlite3.Error:
        with contextlib.suppress(sqlite3.Error):
            con.execute("ROLLBACK")
        return False
    finally:
        con.close()


def _cached(key: str, now: datetime | None = None, *, max_age_days: float | None = None) -> Any:
    """A provider answer stored under `key` less than CACHE_DAYS (or `max_age_days`) old, else None (read-only)."""
    limit = CACHE_DAYS if max_age_days is None else max_age_days
    with _ledger_read() as con:
        try:
            row = con.execute("SELECT at, value FROM cache WHERE key=?", (key,)).fetchone() if con is not None else None
        except sqlite3.Error:
            row = None
    if not row:
        return None
    try:
        at = datetime.fromisoformat(row[0])
        if _aware(now).astimezone(timezone.utc) - at.astimezone(timezone.utc) >= timedelta(days=limit):
            return None
        return json.loads(row[1])
    except (TypeError, ValueError):                             # a damaged cache row is a miss, never an answer
        return None


def _store(key: str, value: Any, now: datetime | None = None) -> None:
    """Cache one answer. v5.8: a locked ledger leaves it uncached (asked again next time), never an exception after a paid answer."""
    try:
        con = _ledger()
    except (sqlite3.Error, OSError):
        return
    try:
        con.execute("INSERT OR REPLACE INTO cache VALUES (?,?,?)", (key, _aware(now).astimezone(timezone.utc).isoformat(), json.dumps(value)))
    except sqlite3.Error:
        pass
    finally:
        con.close()


def _book_spend(provider: str, usd: float, now: datetime | None = None) -> None:
    con = _ledger()
    try:
        con.execute("BEGIN IMMEDIATE")
        row = con.execute("SELECT usd FROM spend WHERE provider=? AND month=?", (provider, _month(now))).fetchone()
        con.execute("INSERT OR REPLACE INTO spend VALUES (?,?,?)", (provider, _month(now), float(row[0] if row else 0.0) + float(usd)))
        con.execute("COMMIT")
    finally:
        con.close()


def budget_status(now: datetime | None = None) -> dict[str, Any]:
    """This month's use against each budget (counts and dollars only)."""
    caps = provider_caps()
    booked = _ledger_value("SELECT usd FROM spend WHERE provider='apify' AND month=?", (_month(now),))
    return {"hunter": {"used": used("hunter", now), "cap": caps["hunter"]}, "serper": {"used": used("serper", now), "cap": caps["serper"]},
            "apify_usd": {"booked": round(float(booked or 0.0), 4), "ceiling": policy()["budgets"]["apify_usd"]}}


def _http(method: str, url: str, **kw: Any) -> Any:
    """Every outbound API request (the one seam tests replace). A timeout is always set."""
    kw.setdefault("timeout", HTTP_TIMEOUT)
    return requests.request(method, url, **kw)


# =============================================================================================================================
# contacts: verify, discover (Hunter found-only, then one Serper search)
# =============================================================================================================================
def _verify_patiently(ev: Any, email: str, cache: Path | None) -> Any:
    """ev.verify(..., patient=True): this module never runs in the sender's send path, so the verifier may wait out a slow provider.
    A verifier without the keyword (TypeError naming it, raised before any provider is asked) gets the plain call instead."""
    try:
        return ev.verify(email, cache_path=cache, patient=True)
    except TypeError as exc:
        if "patient" not in str(exc):
            raise
        return ev.verify(email, cache_path=cache)


def verify_email(email: str) -> str:
    """The engine.email_verifier verdict for an address (SAFE_TO_EMAIL, CATCH_ALL_OR_SMS_ONLY, INVALID_BLOCKED, UNVERIFIED_FAIL_CLOSED).
    Its own 30-day cache (state/email_verify_cache.db; env EMAIL_VERIFY_CACHE points it elsewhere, for tests). Asked patiently.
    Every UNVERIFIED_FAIL_CLOSED (no provider could answer: out of credit, unfunded, unreachable) is counted for this process
    (verifier_fail_count), so the refill can tell that the lookups it pays for can no longer be verified."""
    global _VERIFIER_FAILS, _VERIFY_STREAK
    cached = False
    try:
        from engine import email_verifier as ev
        cache = os.environ.get("EMAIL_VERIFY_CACHE")
        res = _verify_patiently(ev, email, Path(cache) if cache else None) or {}
        verdict = str(res.get("verdict") or FAIL_CLOSED)
        cached = bool(res.get("cached"))
    except Exception:                                           # noqa: BLE001 - a verifier failure is never "safe"
        verdict = FAIL_CLOSED
    if verdict == FAIL_CLOSED:
        _VERIFIER_FAILS += 1
        _VERIFY_STREAK += 1                                     # never cached: always a live answer
    elif not cached:
        _VERIFY_STREAK = 0                                      # a provider answered just now: the verifier is up
    return verdict


def verifier_down() -> bool:
    """Has the e-mail verifier failed closed VERIFIER_DOWN_AFTER times in a row in this process (every provider out of credit or
    unreachable)? Then nothing found by a paid contact lookup could be verified either: engine.contact_enrichment buys no more steps and the
    refill starts no lookup until a live verification answers again (a new process starts with a clean count)."""
    return _VERIFY_STREAK >= VERIFIER_DOWN_AFTER


def verifier_fail_count() -> int:
    """How many verify_email answers in this process were UNVERIFIED_FAIL_CLOSED (the verifier could not answer)."""
    return _VERIFIER_FAILS


def _name_parts(name: Any) -> tuple[str, str]:
    toks = [t for t in re.findall(r"[A-Za-z][A-Za-z'\-]*", re.sub(r"\(.*?\)", " ", str(name or ""))) if t.lower().strip(".") not in _NAME_SUFFIX]
    toks = [t for t in toks if len(t) > 1]
    if len(toks) < 2:
        return "", ""
    return toks[0].lower(), toks[-1].lower()


def _clean_domain(domain: Any) -> str:
    d = str(domain or "").strip().lower()
    if "@" in d:
        d = d.rsplit("@", 1)[1]
    d = re.sub(r"^https?://", "", d).split("/")[0]
    return re.sub(r"^www\.", "", d)


# People-search sites, contact-data brokers, real-estate portals and social networks: no contact is ever taken from (or evidenced only
# on) one of them. engine.contact_enrichment.DENIED_DOMAINS is the full list; this short copy answers only when that module can't load.
_DENIED_FALLBACK = frozenset({
    "truepeoplesearch.com", "fastpeoplesearch.com", "cyberbackgroundchecks.com", "whitepages.com", "spokeo.com", "beenverified.com",
    "radaris.com", "peoplefinders.com", "intelius.com", "instantcheckmate.com", "truthfinder.com", "mylife.com", "thatsthem.com",
    "nuwber.com", "clustrmaps.com", "usphonebook.com", "searchpeoplefree.com", "fastbackgroundcheck.com", "zoominfo.com", "rocketreach.co",
    "apollo.io", "lusha.com", "signalhire.com", "contactout.com", "seamless.ai", "zillow.com", "trulia.com", "redfin.com", "realtor.com",
    "homes.com", "homesnap.com", "movoto.com", "har.com", "fastexpert.com", "homelight.com", "linkedin.com", "facebook.com", "instagram.com",
    "x.com", "twitter.com", "tiktok.com", "youtube.com", "pinterest.com", "nextdoor.com", "reddit.com", "yelp.com"})


def _ce() -> Any | None:
    """engine.contact_enrichment, or None when it can't be imported (the old Hunter -> one Serper search path answers then). It imports
    this module at its top, so it is only ever imported here lazily, inside a call."""
    try:
        from engine import contact_enrichment as ce
    except Exception:                                           # noqa: BLE001 - a broken module: the old path, never no check at all
        return None
    return ce


def denied_host(host: Any) -> bool:
    """Is this host (or an e-mail's domain) a people-search site, a contact-data broker, a portal or a social network?"""
    ce = _ce()
    if ce is not None:
        with contextlib.suppress(Exception):
            return bool(ce.denied_host(host))
    h = str(host or "").strip().lower().rstrip(".").rsplit("@", 1)[-1]
    return bool(h) and any(h == d or h.endswith("." + d) for d in _DENIED_FALLBACK)


def _host_of(url: Any) -> str:
    from urllib.parse import urlsplit
    try:
        return (urlsplit(str(url or "").strip()).hostname or "").lower().rstrip(".")
    except ValueError:
        return ""


def _source_host(source: Any) -> str:
    """The host of one Hunter source ({"uri", "domain"} or a bare URL): the page's own host, else the source's domain."""
    if isinstance(source, str):
        return _host_of(source) if source.startswith(("http://", "https://")) else _clean_domain(source)
    if not isinstance(source, dict):
        return ""
    uri = str(source.get("uri") or "")
    host = _host_of(uri) if uri.startswith(("http://", "https://")) else ""
    return host or _clean_domain(source.get("domain"))


def hunter_acceptable(entry: Any) -> bool:
    """Only an address Hunter SAW on a public page: provenance "found", at least one source on a domain that is not denied (denied_host:
    a people-search site, a data broker, a portal or a social network proves nothing we may use), a score / confidence of 70+.
    "inferred" (a pattern guess from the name and the company's format) is never used."""
    if not isinstance(entry, dict):
        return False
    email = entry.get("email") or entry.get("value")
    if not email or "@" not in str(email):
        return False
    if str(entry.get("provenance") or "").strip().lower() != "found":
        return False
    sources = entry.get("sources")
    if not isinstance(sources, list) or not sources:
        return False
    if not any((h := _source_host(s)) and not denied_host(h) for s in sources):
        return False
    score = _num(entry.get("score") if entry.get("score") is not None else entry.get("confidence"))
    return score is not None and score >= HUNTER_MIN_SCORE


def _hunter_get(path: str, params: dict[str, Any], now: datetime | None = None) -> dict[str, Any] | None:
    if "hunter" in _STOPPED:
        return None
    key = _env_key("HUNTER_API_KEY")
    if not key:
        return None
    ck = f"hunter:{path}:" + json.dumps(params, sort_keys=True).lower()
    hit = _cached(ck, now)
    if hit is not None:
        return hit
    from engine import contact_enrichment as _ce                # v7.4: Hunter is kept for Columbus / Detroit buyer domains
    if _ce.HUNTER_BUYERS_ONLY:
        return None
    if not claim("hunter", provider_caps()["hunter"], now):
        return None
    try:
        resp = _http("GET", f"{HUNTER_BASE}/{path}", params=params, headers={"X-API-KEY": key, "User-Agent": GENERIC_UA, "Accept": "application/json"})
    except requests.RequestException:
        return None
    if resp.status_code in (401, 403, 429):
        _STOPPED["hunter"] = f"http_{resp.status_code}"
        return None
    if resp.status_code != 200:
        if resp.status_code in (400, 404, 422):
            _store(ck, {"data": None}, now)                     # a definite "nothing there" is not paid for twice
        return None
    try:
        data = resp.json()
    except ValueError:
        return None
    if not isinstance(data, dict):
        return None
    _store(ck, data, now)
    return data


def _serper_search(query: str, now: datetime | None = None) -> dict[str, Any] | None:
    if "serper" in _STOPPED:
        return None
    key = _env_key("SERPER_API_KEY")
    if not key or not query.strip():
        return None
    ck = "serper:" + query.strip().lower()
    hit = _cached(ck, now)
    if hit is not None:
        return hit
    if not claim("serper", provider_caps()["serper"], now):
        return None
    try:
        resp = _http("POST", SERPER_URL, headers={"X-API-KEY": key, "Content-Type": "application/json", "User-Agent": GENERIC_UA},
                     data=json.dumps({"q": query}))
    except requests.RequestException:
        return None
    if resp.status_code in (401, 403, 429):
        _STOPPED["serper"] = f"http_{resp.status_code}"
        return None
    if resp.status_code != 200:
        return None
    try:
        data = resp.json()
    except ValueError:
        return None
    if not isinstance(data, dict):
        return None
    _store(ck, data, now)
    return data


# Local parts a brokerage routes to several people (cold_guard.risky_address already refuses info@ / office@ / admin@ / sales@ ...): an
# address carrying one of these words is never taken for one agent's own, even when the agent's name is in it too.
_SHARED_LOCAL = frozenset({"desk", "frontdesk", "frontoffice", "listings", "listing", "team", "teams", "reception", "receptionist", "agents",
                           "staff", "admin", "showings", "closings", "transactions"})


def _letters(text: Any) -> str:
    return re.sub(r"[^a-z]", "", str(text or "").lower())


def name_local_match(local: str, first: str, last: str) -> bool:
    """Does an e-mail local part spell this agent's FULL name? The last name as its own token together with the first name or the first
    initial (sam.tester, s.tester, tester.sam, sam_tester, sam-tester.realtor), or the two run together (samtester, stester,
    testersam); trailing digits are fine (samtester2). Never a first name or a surname alone, never a name inside a longer word
    ("joanne" is not "ann"), never a shared inbox (desk, listings, team ...)."""
    first, last = _letters(first), _letters(last)
    if len(first) < 2 or len(last) < 2:
        return False
    local = str(local or "").lower().split("+", 1)[0]               # sub-addressing (name+tag@) is the same mailbox
    toks = [t for t in (_letters(p) for p in re.split(r"[._-]+", local)) if t]
    if not toks or any(t in _SHARED_LOCAL for t in toks):
        return False
    if last in toks and (first in toks or first[0] in toks):
        return True
    return _letters(local) in {first + last, first[0] + last, last + first}


def office_domain_match(edom: str, domain: str) -> bool:
    """Is this address on the listing office's OWN e-mail domain (or a subdomain of it)? Never a brand alias: kw.com belongs to every
    Keller Williams agent in the country, so a franchise-wide domain proves nothing about whose address it is."""
    edom, dom = _clean_domain(edom), _clean_domain(domain)
    return bool(dom) and dom not in _FREE_DOMAINS and (edom == dom or edom.endswith("." + dom))


def extract_serper_emails(data: Any, *, first: str, last: str, domain: str = "", brokerage: str = "") -> list[str]:
    """E-mail addresses printed in the organic results' titles and snippets that are THIS agent's: the local part spells the agent's
    full name (name_local_match), and the domain is free webmail or the listing office's own e-mail domain (`domain`, from the
    listing's office record; office_domain_match). A domain alone never makes an address the agent's (a colleague, the front desk or
    a stranger at the same brokerage), and neither does a first name or a surname alone. Role inboxes and relays never.
    `brokerage` (the office's name) is not used for matching: a brand's domain is shared by every office of the brand. A result on a
    denied site (denied_host: people-search, data broker, portal, social network) is never read, not even its snippet."""
    from engine import cold_guard
    out: list[str] = []
    for o in (data or {}).get("organic") or [] if isinstance(data, dict) else []:
        if not isinstance(o, dict):
            continue
        link = str(o.get("link") or "").strip()
        if link and denied_host(_host_of(link if "://" in link else f"https://{link}")):
            continue
        text = f"{o.get('title') or ''} {o.get('snippet') or ''}"
        for m in _EMAIL_RE.finditer(text):
            e = m.group(0).strip(".").lower()
            local, _, edom = e.rpartition("@")
            if not local or "." not in edom or cold_guard.risky_address(e) or not name_local_match(local, first, last):
                continue
            if edom in _FREE_DOMAINS or office_domain_match(edom, domain):
                out.append(e)
    return list(dict.fromkeys(out))


_RANK = {SAFE: 0, CATCH_ALL: 1, FAIL_CLOSED: 2, INVALID: 3}


def discover_email(name: str, *, brokerage: str | None = None, domain: str | None = None) -> dict[str, Any]:
    """{"email", "verdict", "provenance", "source", "checked"} for a listing agent (email None when nothing usable). When
    engine.contact_enrichment imports, this IS its find_agent_email (Hunter found-only, one Serper search, Tavily for agents, the agent's
    own robots-checked pages, the verifier; never a denied site), asked for an e-mail only, with its answer cut back to these five keys;
    otherwise the direct path below (_discover_email_direct). Never raises."""
    ce = _ce()
    if ce is None:
        return _discover_email_direct(name, brokerage=brokerage, domain=domain)
    out: dict[str, Any] = {"email": None, "verdict": None, "provenance": None, "source": None, "checked": 0}
    try:
        res = ce.find_agent_email(str(name or ""), brokerage=brokerage, office_domain=domain, want_phone=False)
    except Exception:                                           # noqa: BLE001 - its contract is never to raise; if it does: nothing found
        return out
    if not isinstance(res, dict):
        return out
    out["checked"] = int(_num(res.get("checked")) or 0)
    email = str(res.get("email") or "").strip().lower()
    if email:
        out.update(email=email, verdict=res.get("verdict") or FAIL_CLOSED, provenance=res.get("provenance") or "found", source=res.get("source"))
    return out


def _discover_email_direct(name: str, *, brokerage: str | None = None, domain: str | None = None) -> dict[str, Any]:
    """The direct path (used only while engine.contact_enrichment can't be imported): {"email", "verdict", "provenance", "source",
    "checked"} for a listing agent with no e-mail on the listing (email None when nothing usable).
    Hunter's email finder (the brokerage domain, else the brokerage name) and, for a known domain, its domain search matched on the
    agent's full name, accepting only found-on-a-page results; then ONE Serper search ("<full name>" <brokerage> email), keeping only
    addresses whose local part spells the agent's full name on free webmail or on `domain` (extract_serper_emails: never a colleague's
    or a shared inbox at the same brokerage). Every candidate is verified; a SAFE_TO_EMAIL address wins, else the best of catch-all /
    unverified / invalid is returned so the caller can route it (SMS, skip, quarantine). Nothing found = email None, so the listing goes
    to the SMS queue (a phone on it) or is skipped. Spends nothing once a budget is reached or a provider refused us."""
    out: dict[str, Any] = {"email": None, "verdict": None, "provenance": None, "source": None, "checked": 0}
    first, last = _name_parts(name)
    if not first or not last:
        return out                                              # a full name is needed: nothing is ever guessed from a first name
    dom = _clean_domain(domain)
    if dom in _FREE_DOMAINS:
        dom = ""
    best: tuple[int, str, str, str] | None = None               # (rank, email, verdict, source)
    tried: set[str] = set()

    def consider(cands: list[str], source: str) -> bool:
        nonlocal best
        for e in cands[:MAX_VERIFY_PER_SOURCE]:
            if e in tried:
                continue
            tried.add(e)
            verdict = verify_email(e)
            out["checked"] += 1
            rank = _RANK.get(verdict, 2)
            if best is None or rank < best[0]:
                best = (rank, e, verdict, source)
            if verdict == SAFE:
                return True
        return False

    hunter_cands: list[str] = []
    if dom or brokerage:
        params: dict[str, Any] = {"first_name": first, "last_name": last}
        params.update({"domain": dom} if dom else {"company": str(brokerage).strip()})
        found = ((_hunter_get("email-finder", params) or {}).get("data")) or {}
        if hunter_acceptable(found):
            hunter_cands.append(str(found.get("email")).strip().lower())
        elif dom:
            emails = (((_hunter_get("domain-search", {"domain": dom, "limit": 10}) or {}).get("data")) or {}).get("emails") or []
            for e in emails:
                if (isinstance(e, dict) and str(e.get("first_name") or "").strip().lower() == first and str(e.get("last_name") or "").strip().lower() == last
                        and str(e.get("type") or "personal").lower() != "generic" and hunter_acceptable(e)):
                    hunter_cands.append(str(e.get("value")).strip().lower())
    if not consider(hunter_cands, "hunter"):
        query = f'"{first.title()} {last.title()}" {str(brokerage or "").strip() or "real estate agent"} email'
        consider(extract_serper_emails(_serper_search(query), first=first, last=last, domain=dom, brokerage=str(brokerage or "")), "serper")
    if best is not None:
        out.update(email=best[1], verdict=best[2], provenance="found", source=best[3])
    return out


def route_contact(email: str | None, verdict: str | None, phone: str | None) -> str:
    """Where a candidate goes: "queue" (a verified-safe address), "sms" (catch-all or unverifiable, or no address, with a phone the
    operator can text by hand), "quarantine" (an invalid address), or "skip" (nothing usable)."""
    if email and verdict == SAFE:
        return "queue"
    if email and verdict == INVALID:
        return "quarantine"
    return "sms" if phone else "skip"


# =============================================================================================================================
# Apify (never enabled for a scraper; a hard ceiling on the month's spend)
# =============================================================================================================================
def apify_run(actor_id: str, run_input: dict[str, Any], *, max_charge_usd: float, timeout_s: int, memory_mb: int) -> dict[str, Any]:
    """Start one Apify actor run, only when the actor is in ALLOWED_ACTORS (EMPTY: see the comment there) and the account's month so
    far plus this run's maximum charge stays within APIFY_MONTHLY_CEILING_USD. The run carries maxTotalChargeUsd, timeout and memory,
    and its usageTotalUsd is booked in the ledger. Returns {"ok", "reason", "run"}; never raises."""
    actor = str(actor_id or "").strip()
    if actor not in ALLOWED_ACTORS:
        return {"ok": False, "reason": "actor_not_allowed", "run": None}
    charge = _num(max_charge_usd)
    if charge is None or charge <= 0:
        return {"ok": False, "reason": "bad_max_charge", "run": None}
    try:
        mem, secs = int(memory_mb), int(timeout_s)
    except (TypeError, ValueError):
        return {"ok": False, "reason": "bad_limits", "run": None}
    if mem < 128 or mem & (mem - 1):
        return {"ok": False, "reason": "bad_memory", "run": None}
    if secs <= 0:
        return {"ok": False, "reason": "bad_timeout", "run": None}
    token = _env_key("APIFY_API_TOKEN")
    if not token:
        return {"ok": False, "reason": "no_token", "run": None}
    headers = {"Authorization": f"Bearer {token}", "User-Agent": GENERIC_UA}
    try:
        resp = _http("GET", f"{APIFY_BASE}/users/me/limits", headers=headers)
        current = _num((((resp.json() or {}).get("data") or {}).get("current") or {}).get("monthlyUsageUsd")) if resp.status_code == 200 else None
    except (requests.RequestException, ValueError, AttributeError):
        current = None
    if current is None:
        return {"ok": False, "reason": "limits_unreadable", "run": None}
    ceiling = min(policy()["budgets"]["apify_usd"], APIFY_MONTHLY_CEILING_USD)
    if current + charge > ceiling + 1e-9:
        return {"ok": False, "reason": "over_budget", "run": None, "monthly_usage_usd": round(current, 4)}
    params = {"timeout": secs, "memory": mem, "maxTotalChargeUsd": charge, "waitForFinish": min(60, secs)}
    try:
        resp = _http("POST", f"{APIFY_BASE}/acts/{actor.replace('/', '~')}/runs", params=params, data=json.dumps(run_input or {}),
                     headers={**headers, "Content-Type": "application/json"}, timeout=max(HTTP_TIMEOUT, min(60, secs) + 15))
        run = (resp.json() or {}).get("data") if resp.status_code in (200, 201) else None
    except (requests.RequestException, ValueError, AttributeError):
        run = None
    if not isinstance(run, dict):
        return {"ok": False, "reason": "run_failed", "run": None}
    usage = _num(run.get("usageTotalUsd")) or 0.0
    _book_spend("apify", usage)
    return {"ok": True, "reason": "started", "run": {"id": run.get("id"), "status": run.get("status"),
                                                      "defaultDatasetId": run.get("defaultDatasetId"), "usageTotalUsd": usage}}


# =============================================================================================================================
# listings (Realtor.com through engine.homeharvest_provider)
# =============================================================================================================================
PROVIDER_BLOCK_KEY = "provider_block"   # run state: {"until": ISO UTC, "reason": short code, "at"}: a refusal every later process honors
# run state: {"until", "reason": rate_limited | failing, "at"}: a 429 or a failing streak a refill met, which every later process waits out
# (the hooks start a fresh process every run, and the orchestrator's own 6-hour cooldown lives only in its status file)
PROVIDER_COOLOFF_KEY = "provider_cooloff"
RATE_LIMIT_COOLOFF_HOURS = 6.0           # after a 429: scripts/capacity_orchestrator.py's own PROVIDER_COOLDOWN
FAILING_COOLOFF_HOURS = 1.0              # after PROVIDER_FAIL_STOP failed requests in a row (a 5xx streak, the network): a short cool-off


def _parse_utc(text: Any) -> datetime | None:
    try:
        when = datetime.fromisoformat(str(text or "").strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    return when if when.tzinfo else when.replace(tzinfo=timezone.utc)


def _remembered(key: str, default_reason: str, now: datetime | None = None) -> tuple[str, datetime] | None:
    """(reason code, end) of a provider pause an earlier process recorded under `key` in the run state that is still in force, else None."""
    rec = _run_state().get(key)
    if not isinstance(rec, dict):
        return None
    until = _parse_utc(rec.get("until"))
    if until is None or until <= _aware(now).astimezone(timezone.utc):
        return None
    return str(rec.get("reason") or default_reason)[:80], until


def _remembered_refusal(now: datetime | None = None) -> tuple[str, datetime] | None:
    """(reason code, end of the pause) for a listing-provider refusal an earlier process recorded and that is still in force, else None."""
    return _remembered(PROVIDER_BLOCK_KEY, "refused", now)


def _remembered_cooloff(now: datetime | None = None) -> tuple[str, datetime] | None:
    """(rate_limited | failing, end) for a 429 or a failing streak an earlier process's refill met whose cool-off has not ended, else None."""
    held = _remembered(PROVIDER_COOLOFF_KEY, "rate_limited", now)
    if held is None:
        return None
    return ("failing" if held[0] == "failing" else "rate_limited"), held[1]


def _remember_cooloff(code: str, hours: float) -> None:
    """Record a 429 ("rate_limited") or a failing streak ("failing") for every later process to wait out (`hours` from now; an existing
    cool-off is only ever extended, never shortened). Like a refusal it is written even by a dry run: honoring the provider is not
    optional. It is not a refusal: homeharvest_provider.mark_blocked is not told (the daily sniper and the 12-hour pause are untouched).
    Best effort: an unwritable state file never turns it into a crash (this process still stops in memory)."""
    if hours <= 0:
        return
    now = datetime.now(timezone.utc)
    until = now + timedelta(hours=hours)
    reason = "failing" if code == "failing" else "rate_limited"

    def put(doc: dict[str, Any]) -> None:
        old = doc.get(PROVIDER_COOLOFF_KEY)
        prior = _parse_utc(old.get("until")) if isinstance(old, dict) else None
        keep = prior is not None and prior > until
        doc[PROVIDER_COOLOFF_KEY] = {"until": (prior if keep else until).strftime("%Y-%m-%dT%H:%M:%SZ"),
                                     "reason": str(old.get("reason")) if keep and isinstance(old, dict) else reason,
                                     "at": now.strftime("%Y-%m-%dT%H:%M:%SZ")}
    with contextlib.suppress(OSError, TimeoutError):
        _update_run_state(put)


def remember_provider_stop() -> str | None:
    """This process's own 429 or failing streak (_PROVIDER_STOP) recorded once for every later process (_remember_cooloff:
    RATE_LIMIT_COOLOFF_HOURS / FAILING_COOLOFF_HOURS) -> the code recorded, else None. refill() calls it when its provider work ends and
    cycle_start after the research inbox's listing lookups. A refusal is remembered where it happens (_remember_refusal); a robots.txt
    answer is read again by each process; a pause this process only honored (remembered by another) is never extended by it."""
    global _COOLOFF_RECORDED
    why = _PROVIDER_STOP
    code = provider_stop_code(why) if why else None
    if code not in ("rate_limited", "failing") or _COOLOFF_RECORDED == why:
        return None
    _remember_cooloff(code, RATE_LIMIT_COOLOFF_HOURS if code == "rate_limited" else FAILING_COOLOFF_HOURS)
    _COOLOFF_RECORDED = why
    return code


def _remember_refusal(code: str) -> None:
    """Record a refusal (ProviderBlocked) in the run state for homeharvest_provider.pause_hours() (blocked_cooldown_hours, 12): the refill
    hook starts in a fresh process every 240 minutes and the research-pack importer is its own process, so a refusal kept only in
    memory would be asked again inside the pause the provider module promises is never evaded. Written even by a dry run: honoring a
    refusal is not optional. An existing pause is only ever extended, never shortened. Best effort: an unwritable state file never turns
    the refusal into a crash (this process still honors it in memory)."""
    try:
        from engine import homeharvest_provider as hh
        hours = float(hh.pause_hours())
    except Exception:                                           # noqa: BLE001 - the provider module's own default
        hours = 12.0
    if hours <= 0:
        return
    now = datetime.now(timezone.utc)
    until = now + timedelta(hours=hours)

    def put(doc: dict[str, Any]) -> None:
        old = doc.get(PROVIDER_BLOCK_KEY)
        prior = _parse_utc(old.get("until")) if isinstance(old, dict) else None
        end = max(until, prior) if prior else until
        doc[PROVIDER_BLOCK_KEY] = {"until": end.strftime("%Y-%m-%dT%H:%M:%SZ"), "reason": re.sub(r"[^A-Za-z0-9_:.-]+", "_", str(code))[:80],
                                   "at": now.strftime("%Y-%m-%dT%H:%M:%SZ")}
    with contextlib.suppress(OSError, TimeoutError):
        _update_run_state(put)


def provider_blocked() -> str | None:
    """Why the listing provider is not asked now, else None: a refusal (or robots.txt), a 429 or a failing streak seen in this process, a
    refusal an earlier process recorded whose pause has not ended, or a 429 / failing streak an earlier process's refill recorded whose
    cool-off has not ended (the refill hook, the watch child, the orchestrator's refills, the research-pack importer's listing_audit and
    pull_recent_flips all read them). A remembered refusal is also handed to homeharvest_provider.mark_blocked, so nothing in this process
    can reach the provider before the pause ends; a remembered cool-off is this module's alone."""
    if _PROVIDER_STOP:
        return _PROVIDER_STOP
    try:
        from engine import homeharvest_provider as hh
    except Exception:                                           # noqa: BLE001 - the provider module missing is not a refusal
        hh = None
    held = _remembered_refusal()
    if held:
        reason, until = held
        if hh is not None:
            with contextlib.suppress(Exception):
                hh.mark_blocked(f"provider refused earlier ({reason})", until=until.timestamp())
        return f"provider refused earlier ({reason}): paused until {until:%Y-%m-%dT%H:%MZ}"
    cool = _remembered_cooloff()
    if cool:                                                    # provider_stop_code reads "rate-limited" / "failing" in these words
        reason, until = cool
        return f"provider {'failing' if reason == 'failing' else 'rate-limited'} earlier ({reason}): paused until {until:%Y-%m-%dT%H:%MZ}"
    try:
        return hh.blocked() if hh is not None else None
    except Exception:                                           # noqa: BLE001
        return None


def _realtor_robots() -> tuple[bool, str]:
    """Realtor.com's robots.txt, read once per process (engine.public_data_enricher.robots_ok, the one strict policy; the sniper's own
    check when that module is not available). Unreadable is never permission."""
    global _ROBOTS
    if _ROBOTS is None:
        verdict: tuple[bool, str]
        try:
            from engine import public_data_enricher as pde
            ok, why = pde.robots_ok(REALTOR_SEARCH_URL)
            verdict = (bool(ok), str(why or ""))
        except (ImportError, AttributeError):
            try:
                bpd = _sniper()
                ok = bpd.robots_allows(bpd.fetch_robots())
                verdict = (bool(ok), "allowed" if ok else "robots.txt does not allow the search path")
            except Exception as exc:                            # noqa: BLE001
                verdict = (False, f"robots.txt unreadable ({type(exc).__name__})")
        except Exception as exc:                                # noqa: BLE001
            verdict = (False, f"robots check failed ({type(exc).__name__})")
        _ROBOTS = verdict
    return _ROBOTS


class ProviderCallCeiling(RuntimeError):
    """The refill's hard ceiling on listing-provider calls is reached: no request was made. Our own limit, never a provider failure."""


# This refill's provider-call ceiling (provider_call_ceiling sets it for the run; outside a refill there is none): every homeharvest call
# this module makes goes through _provider_scrape, which counts it and refuses one past the limit.
_CALLS: dict[str, Any] = {"limit": None, "used": 0, "hit": False}
# The rolling day's count (PROVIDER_CALLS_PER_DAY, every process together): whether this block's calls are recorded (a refill's dry run only
# checks it: it writes nothing of this module's own), and whether the day's budget stopped a call ("hit") or could not be read ("error").
_DAY: dict[str, Any] = {"record": True, "hit": False, "error": False, "lane": None}

# v7.0d (2026-12-11, 4 AM ET: 0 new sellers in 4 runs, 497 pulled, 455 duplicates, spillover skipped "day_budget" every time): the
# provider allowance is a ROLLING 24-hour window, so there is no daily reset and the tier 1-2 markets drained it on every run; v7.0c's
# per-run share only split what was left. SPILLOVER_DAY_SHARE of PROVIDER_CALLS_PER_DAY is now held for the spillover markets INSIDE the
# rolling window: a call made in the "core" lane (the refill's tier 1-2 pass) may not take the part of the window the spillover lane has not
# used yet. The spillover lane itself, and every caller outside a refill, still has the whole allowance.
SPILLOVER_DAY_SHARE = 0.25


def spillover_day_share() -> float:
    """SPILLOVER_DAY_SHARE, or env SPILLOVER_DAY_SHARE (0 turns the hold off; clamped to 0-0.6)."""
    raw = os.environ.get("SPILLOVER_DAY_SHARE")
    try:
        val = float(raw) if raw not in (None, "") else float(SPILLOVER_DAY_SHARE)
    except ValueError:
        val = float(SPILLOVER_DAY_SHARE)
    return max(0.0, min(0.6, val))


def spill_day_used(now: datetime | None = None, con: sqlite3.Connection | None = None) -> int:
    """Spillover-lane provider calls on record in the rolling 24 hours (0 with no ledger)."""
    sql, args = "SELECT COALESCE(SUM(calls), 0) FROM provider_lane_calls WHERE lane='spill' AND hour >= ?", (_day_since(now),)
    if con is not None:
        try:
            return int(con.execute(sql, args).fetchone()[0] or 0)
        except sqlite3.Error:
            return 0
    return int(_num(_ledger_value(sql, args)) or 0)


def spill_hold(now: datetime | None = None, con: sqlite3.Connection | None = None) -> int:
    """The part of the rolling day still held for the spillover lane: its share less what it used. 0 outside the core lane."""
    if _DAY.get("lane") != "core":
        return 0
    share = int(int(PROVIDER_CALLS_PER_DAY) * spillover_day_share())
    return max(0, share - spill_day_used(now, con))


@contextlib.contextmanager
def provider_lane(lane: str | None) -> Iterator[None]:
    """Calls inside the block are made in this lane ("core": the tier 1-2 pass, which leaves the spillover hold; "spill": recorded as the
    spillover lane's own; None: no lane)."""
    saved = _DAY.get("lane")
    _DAY["lane"] = lane
    try:
        yield
    finally:
        _DAY["lane"] = saved


def provider_calls_left() -> float:
    """Listing-provider calls this refill may still make (math.inf outside a refill)."""
    lim = _CALLS["limit"]
    return math.inf if lim is None else max(0, int(lim) - int(_CALLS["used"]))


def _hour_key(t: datetime) -> str:
    return t.astimezone(timezone.utc).strftime("%Y-%m-%dT%H")


def _day_since(now: datetime | None = None) -> str:
    """The oldest UTC hour the rolling day counts: this hour and the 23 before it."""
    return _hour_key(_aware(now) - timedelta(hours=23))


def provider_day_used(now: datetime | None = None) -> int:
    """Listing-provider calls on record in the rolling 24 hours, every process of this module together (read-only; 0 with no ledger)."""
    return int(_num(_ledger_value("SELECT COALESCE(SUM(calls), 0) FROM provider_calls WHERE hour >= ?", (_day_since(now),))) or 0)


def _day_cap() -> int:
    """The rolling day's allowance for the caller at hand: PROVIDER_CALLS_PER_DAY, less PROVIDER_LOOKUP_RESERVE inside a refill (a
    provider_call_ceiling block), so the refills never take the listing lookups' last calls. Read at call time (tests change it)."""
    reserve = int(PROVIDER_LOOKUP_RESERVE) if _CALLS["limit"] is not None else 0
    return max(0, int(PROVIDER_CALLS_PER_DAY) - reserve)


def provider_day_left(now: datetime | None = None) -> int:
    """Listing-provider calls the caller at hand may still make in the rolling day (read-only). In the core lane the spillover hold
    (spill_hold) is left out."""
    return max(0, _day_cap() - spill_hold(now) - provider_day_used(now))


def _claim_provider_call() -> bool | None:
    """Take one call from the rolling day's allowance BEFORE the request (a crash can never overrun it): True = taken, False = the day's
    budget is spent, None = the ledger could not be read or written (the call is then not made: fail closed). Rows older than 48 hours
    are dropped on the way. The real clock: Realtor.com sees real requests."""
    now = datetime.now(timezone.utc)
    try:
        con = _ledger()
    except (sqlite3.Error, OSError):
        return None
    try:
        con.execute("BEGIN IMMEDIATE")
        used = int(con.execute("SELECT COALESCE(SUM(calls), 0) FROM provider_calls WHERE hour >= ?", (_day_since(now),)).fetchone()[0] or 0)
        if used >= _day_cap() - spill_hold(now, con):
            con.execute("ROLLBACK")
            return False
        hour = _hour_key(now)
        row = con.execute("SELECT calls FROM provider_calls WHERE hour=?", (hour,)).fetchone()
        con.execute("INSERT OR REPLACE INTO provider_calls VALUES (?,?)", (hour, int(row[0] if row else 0) + 1))
        if _DAY.get("lane") == "spill":
            lrow = con.execute("SELECT calls FROM provider_lane_calls WHERE hour=? AND lane='spill'", (hour,)).fetchone()
            con.execute("INSERT OR REPLACE INTO provider_lane_calls VALUES (?,?,?)", (hour, "spill", int(lrow[0] if lrow else 0) + 1))
        con.execute("DELETE FROM provider_calls WHERE hour < ?", (_hour_key(now - timedelta(hours=48)),))
        con.execute("DELETE FROM provider_lane_calls WHERE hour < ?", (_hour_key(now - timedelta(hours=48)),))
        con.execute("COMMIT")
        return True
    except sqlite3.Error:
        with contextlib.suppress(sqlite3.Error):
            con.execute("ROLLBACK")
        return None
    finally:
        con.close()


def _calls_room(n: int = 1) -> bool:
    """Is there room for `n` more provider calls under this refill's ceiling AND in the rolling day's budget (read-only)? A no marks which
    one stopped it (_CALLS["hit"] / _DAY["hit"], counted in the refill's line)."""
    if provider_calls_left() < n:
        _CALLS["hit"] = True
        return False
    if provider_day_left() < n:
        _DAY["hit"] = True
        return False
    return True


@contextlib.contextmanager
def provider_call_ceiling(limit: int | None, *, record: bool = True) -> Iterator[dict[str, Any]]:
    """At most `limit` listing-provider calls inside the block (None: no ceiling); yields the live counter {"limit", "used", "hit"}. The
    previous ceiling comes back afterwards, so a refill never leaves one behind for another caller in the same process. `record` False (a
    refill's dry run) checks the rolling day's budget without recording the block's calls in it."""
    saved, saved_day = dict(_CALLS), dict(_DAY)
    _CALLS.update(limit=None if limit is None else max(0, int(limit)), used=0, hit=False)
    _DAY.update(record=bool(record), hit=False, error=False)
    try:
        yield _CALLS
    finally:
        _CALLS.clear()
        _CALLS.update(saved)
        _DAY.clear()
        _DAY.update(saved_day)


def _provider_scrape(**kwargs: Any) -> list[dict[str, Any]]:
    """homeharvest_provider._scrape (its own throttle and 403 handling), counted against the refill's ceiling and claimed in the rolling
    day's budget first (_claim_provider_call; not recorded inside a dry refill): past either, or with a ledger that can't be written,
    nothing is asked (ProviderCallCeiling: our own limit, never a provider failure). The one way this module asks the listing provider
    anything."""
    from engine import homeharvest_provider as hh
    if not _calls_room(1):
        raise ProviderCallCeiling("the listing-provider call ceiling (the run's or the day's) is reached")
    if _DAY["record"]:
        took = _claim_provider_call()
        if not took:
            _DAY["hit" if took is False else "error"] = True
            raise ProviderCallCeiling("the day's listing-provider budget is spent" if took is False else "the provider-call ledger is unreadable")
    _CALLS["used"] += 1
    return hh._scrape(**kwargs)


def _fetch_for_sale(zip_code: str, lo: int, hi: int, limit: int) -> list[dict[str, Any]]:
    """One server-side filtered search (for sale, our types, the band, pending left out) for a ZIP; normalized, one row per property."""
    from engine import homeharvest_provider as hh
    raw_rows = _provider_scrape(location=zip_code, listing_type="for_sale", property_type=list(HH_TYPES), price_min=int(lo),
                                price_max=int(hi), exclude_pending=True, limit=int(limit))
    best: dict[str, dict[str, Any]] = {}
    for r in (hh._normalize(x, "for_sale") for x in raw_rows):
        k = str(r.get("property_id") or r.get("url") or r.get("address"))
        if k not in best or hh._richness(r) > hh._richness(best[k]):
            best[k] = r
    return list(best.values())


class SoldPullIncomplete(RuntimeError):
    """homeharvest stopped a multi-page sold search early (a later page failed after its own retries) and kept the pages it had: `rows`
    may value houses this run but are never cached as the ZIP's pull. `kind` is the failure's exception name (or "StoppedEarly");
    `rate_limited` is True when that failure was a 429, which stops every later request of this process."""

    def __init__(self, rows: list[dict[str, Any]], why: str, *, kind: str = "StoppedEarly", rate_limited: bool = False) -> None:
        super().__init__(why)
        self.rows = rows
        self.kind = kind
        self.rate_limited = rate_limited


_PAGE_REFUSED = re.compile(r"AuthenticationError|\b403 Forbidden\b")     # homeharvest's own words for a 403 on a later page
SOLD_PAGE = 200                    # homeharvest's result page: a sold pull asks one page per call, so each passes the provider's throttle


def _fetch_sold(zip_code: str, days: int, limit: int) -> list[dict[str, Any]]:
    """A ZIP's sold rows of our types from the last `days` days (normalized, newest first; at most `limit`). One SOLD_PAGE page per
    homeharvest_provider._scrape call (offset 0, 200, 400 ...), until a short page or `limit`: every request waits out the provider's
    throttle and meets its own 403 check, never a burst of pages inside one call. The first page is the very call this module always
    made (no `offset` argument), so a homeharvest that takes no `offset` still answers it; later pages pass `offset`. A refusal on any
    page is ProviderBlocked (honored by the caller like any other); any other failure after the first page raises SoldPullIncomplete
    with the rows that did arrive (its `rate_limited` set for a 429, which the caller turns into a stop for the process). Should
    homeharvest itself ever stop a search early, it only WARNS ("HomeHarvest stopped early: ..."): a refusal in such a warning is a
    refusal here (homeharvest_provider.mark_blocked, then ProviderBlocked), and any other such warning makes the pull incomplete."""
    from engine import homeharvest_provider as hh
    rows: list[dict[str, Any]] = []
    offset = 0
    while offset < int(limit):
        size = min(SOLD_PAGE, int(limit) - offset)
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            try:
                page = _provider_scrape(location=zip_code, listing_type="sold", past_days=int(days), property_type=list(HH_TYPES),
                                        limit=size, **({"offset": offset} if offset else {}))
            except Exception as exc:
                if rows and not _blocked_exc(exc):
                    kind = _exc_kind(exc)
                    raise SoldPullIncomplete(rows, f"page {offset // SOLD_PAGE + 1} of the sold search failed ({kind})", kind=kind,
                                             rate_limited=_rate_limited(exc)) from exc
                raise
        rows += [hh._normalize(x, "sold") for x in page]
        early = [str(w.message) for w in caught if "stopped early" in str(w.message)]
        if any(_PAGE_REFUSED.search(text) for text in early):
            why = "Realtor.com refused a page of the sold search"
            hh.mark_blocked(why)
            raise hh.ProviderBlocked(why)
        if early:
            limited = any(_RATE_LIMITED.search(text) for text in early)
            raise SoldPullIncomplete(rows, "homeharvest stopped the sold search early", kind="RateLimitError" if limited else "StoppedEarly",
                                     rate_limited=limited)
        if len(page) < size:
            break
        offset += size
    return rows


def _fetch_address(location: str) -> list[dict[str, Any]]:
    from engine import homeharvest_provider as hh
    return [hh._normalize(x, "for_sale") for x in _provider_scrape(location=location, listing_type="for_sale", limit=10)]


def sold_pages_per_pull() -> int:
    """Provider calls one full sold pull may make (SOLD_PULL_LIMIT rows, SOLD_PAGE a call): a pull starts only with that much ceiling left."""
    return max(1, math.ceil(int(SOLD_PULL_LIMIT) / int(SOLD_PAGE)))


def _blocked_exc(exc: BaseException) -> bool:
    return type(exc).__name__ == "ProviderBlocked"


# homeharvest's RateLimitError (a 429 still answered after its own back-off and retries), raised by its scrape or named in its "stopped
# early" warning; homeharvest_provider._scrape wraps it as ProviderError("RateLimitError: ...").
_RATE_LIMITED = re.compile(r"\bRateLimitError\b|\b429 Too Many Requests\b")
_EXC_NAME = re.compile(r"^([A-Z][A-Za-z0-9_]{2,60}):")
_IDENT = re.compile(r"[A-Z][A-Za-z0-9_]{2,60}")


def _rate_limited(exc: BaseException) -> bool:
    return (getattr(exc, "rate_limited", False) is True or type(exc).__name__ == "RateLimitError"
            or bool(_RATE_LIMITED.search(str(exc))))


def _exc_kind(exc: BaseException) -> str:
    """The failure's exception name, never its message: a SoldPullIncomplete's own `kind`, and homeharvest_provider's
    ProviderError("NetworkError: ...") wrapper names the error it wrapped, so that inner name is the kind (RateLimitError,
    HTTPStatusError, NetworkError, TypeError ...)."""
    kind = getattr(exc, "kind", None)
    if isinstance(kind, str) and _IDENT.fullmatch(kind):
        return kind
    name = type(exc).__name__
    if name == "ProviderError":
        m = _EXC_NAME.match(str(exc))
        if m:
            return m.group(1)
    return name


def _stop_provider(why: str, *, refusal_code: str = "") -> None:
    """No more provider requests in this process. A refusal (a ProviderBlocked: `refusal_code`) is also remembered for the next processes
    here (_remember_refusal); a 429 or a failing streak is remembered for them when the refill's provider work ends (or after the cycle
    start's lookups: remember_provider_stop); a robots.txt answer is read again by each process."""
    global _PROVIDER_STOP
    _PROVIDER_STOP = why[:200]
    if refusal_code:
        _remember_refusal(refusal_code)


def _refused(exc: BaseException) -> None:
    """The provider refused us (ProviderBlocked): stop for this process and remember it for the pause."""
    _stop_provider(f"provider refused ({type(exc).__name__})", refusal_code=f"refused:{type(exc).__name__}")


# Failure kinds of our own call, not of the provider: a homeharvest without the `offset` keyword raises TypeError before it sends the
# later page's request, so a sold pull cut short that way says nothing about Realtor.com (_provider_cut_short); the refill's own call
# ceiling (ProviderCallCeiling) stops a pull before any request is made.
_CLIENT_SIDE = frozenset({"TypeError", "AttributeError", "KeyError", "ValueError", "IndexError", "NameError", "NotImplementedError",
                          "ProviderCallCeiling"})


def _provider_answered() -> None:
    """A provider request was answered (an empty answer included): the failure streak starts over."""
    global _PROVIDER_FAILS
    _PROVIDER_FAILS = 0


def _provider_cut_short(exc: SoldPullIncomplete) -> None:
    """A sold pull whose first pages arrived and whose later page failed: a 429 stops the process, a provider-side failure (5xx, the
    network, homeharvest stopping early) counts as one failed request, and a failure of our own call (_CLIENT_SIDE) counts as answered."""
    if _rate_limited(exc) or _exc_kind(exc) not in _CLIENT_SIDE:
        _provider_failed(exc)
    else:
        _provider_answered()


def _provider_failed(exc: BaseException) -> None:
    """One provider request (a for-sale, sold or address search) failed after homeharvest's own retries. A refusal (ProviderBlocked)
    stops this process and is remembered for the pause (_refused); a 429 stops this process at once (asking again only digs the hole
    deeper, and a 403 would also stop the daily sniper); any other failure (a 5xx, the network, a homeharvest shape change) counts toward
    PROVIDER_FAIL_STOP in a row, after which nothing more is asked this process. A 429 or a failing streak met by a refill (or by the
    cycle start's lookups) is then waited out by later processes too (remember_provider_stop: RATE_LIMIT_COOLOFF_HOURS /
    FAILING_COOLOFF_HOURS). The refill's own call ceiling or the day's budget (ProviderCallCeiling: nothing was asked) is none of these and
    changes nothing."""
    global _PROVIDER_FAILS
    if isinstance(exc, ProviderCallCeiling):
        return
    if _blocked_exc(exc):
        _refused(exc)
        return
    if _rate_limited(exc):
        _stop_provider("provider rate-limited (429)")
        return
    _PROVIDER_FAILS += 1
    if _PROVIDER_FAILS >= PROVIDER_FAIL_STOP:
        _stop_provider(f"provider failing ({_PROVIDER_FAILS} failed requests in a row, last {_exc_kind(exc)})")


def provider_stop_code(why: str | None) -> str | None:
    """The short code of a provider_blocked() answer for a log line: refused | robots | rate_limited | failing | paused."""
    if not why:
        return None
    if "refused" in why:
        return "refused"
    if why.startswith("robots"):
        return "robots"
    if "rate-limited" in why:
        return "rate_limited"
    if "failing" in why:
        return "failing"
    return "paused"


def _prune_raw(raw: dict[str, Any], description: Any) -> dict[str, Any]:
    """The listing evidence the sender's pre-send gate reads (audit.raw), shaped like the sniper's: details, tags, flags, description."""
    return {"details": raw.get("details") or [], "tags": raw.get("tags") or [], "flags": raw.get("flags") or {},
            "description": {"text": description if isinstance(description, str) else None}}


def price_cut(row: dict[str, Any]) -> bool:
    """The listing's own evidence of a cut: the provider's flag, a negative last price change, a plausible stated original price, or the tag."""
    if row.get("price_reduced") is True:
        return True
    raw = row.get("raw") or {}
    amt = _num(raw.get("last_price_change_amount"))
    if amt is not None and amt < 0:
        return True
    orig, price = _num(row.get("original_list_price")), _num(row.get("list_price"))
    if orig and price and 0.5 <= price / orig < 1.0:
        return True
    return "price_reduced" in [str(t) for t in raw.get("tags") or []]


def units_of(row: dict[str, Any]) -> int | None:
    """Units from the type and the listing's own words: 1 for a single family, 2-4 from duplex / triplex / fourplex / "3 unit" wording,
    the stated number for 5+ (screened out), 2 for a multi-family that states no count, and 2 for a "single family" whose own words
    describe a building of 2+ units without a count (_MULTI_TEXT: a side-by-side or up / down double, "each unit", a 2 flat ...):
    Realtor.com types many of those single_family, and a 2-4 unit house is never priced off single-family sales."""
    text = str(row.get("description") or "")
    many = _MANY_UNITS.search(text)
    if many:
        return int(many.group(1))
    stated = next((n for n, rx in _UNIT_WORDS if rx.search(text)), None)
    ptype = str(row.get("property_type") or "").lower()
    if ptype == "single_family":
        return stated or (2 if _MULTI_TEXT.search(text) else 1)
    if ptype in ("multi_family", "duplex_triplex"):
        return stated or 2
    return stated


def screen_listing(row: dict[str, Any], pol: dict[str, Any], *, now: datetime | None = None,
                   market: dict[str, Any] | None = None) -> str | None:
    """Why a normalized listing is not a pilot candidate (a short code), else None. Pure: reads the row and the policy. The ask band and
    the days on the market are the market's own where it states them (screen_numbers: `market`, else the policy's market holding the
    row's ZIP), else the policy's."""
    ptype = str(row.get("property_type") or "").lower()
    if ptype not in HH_TYPES:
        return f"type:{ptype or 'unknown'}"
    raw = row.get("raw") or {}
    flags = raw.get("flags") or {}
    status = str(row.get("status") or "").lower()
    if status in ("pending", "contingent", "sold", "off_market", "coming_soon") or flags.get("is_pending") or flags.get("is_contingent") \
            or flags.get("is_coming_soon"):
        return "status"
    mls = str(row.get("mls_status") or "")
    if mls and _sniper().BAD_MLS.search(mls):
        return "status"
    lo, hi, min_dom = screen_numbers(pol, market if market is not None else _market_of_zip(pol, row.get("zip")))
    price = _num(row.get("list_price"))
    if not price or price < lo or price > hi:
        return "price"
    year = _num(row.get("year_built"))
    this_year = _aware(now).year
    if flags.get("is_new_construction") or _NEW_BUILD.search(str(row.get("description") or "")) or (year and year >= this_year - 1):
        return "new_construction"
    if int(_num(row.get("days_on_market")) or 0) < min_dom and not price_cut(row):
        return "fresh"
    units = units_of(row)
    if units is None or units < int(pol.get("units_min", FALLBACK_UNITS[0])) or units > int(pol.get("units_max", MAX_UNITS)):
        return "units"
    from engine import presend_gate as pg
    if pg.reo_reasons(_prune_raw(raw, row.get("description"))):
        return "reo"
    agent = _sniper().agent_of(row)
    names = " ".join(str(agent.get(k) or "") for k in ("name", "office", "broker"))
    if _INSTITUTIONAL_NAME.search(names) or _INSTITUTIONAL_TEXT.search(str(row.get("description") or "")):
        return "institutional"
    return None


def candidate_units(c: dict[str, Any]) -> int | None:
    """A ready-made candidate's unit count as units_of reads a Realtor.com row: the stated count, else 1 for a single family and 2 for a
    multi-family / duplex-triplex with no count (a building of 2+ units is never priced off single-family sales)."""
    n = _num(c.get("units"))
    if n is not None:
        return int(n) if n == int(n) else None
    ptype = str(c.get("property_type") or "").lower()
    return 1 if ptype == "single_family" else 2 if ptype in ("multi_family", "duplex_triplex") else None


def screen_candidate(c: dict[str, Any], pol: dict[str, Any], *, now: datetime | None = None,
                     market: dict[str, Any] | None = None) -> str | None:
    """screen_listing's checks held against a candidate that arrived already shaped (engine.rentcast_supply's), a short code or None:
    its type, the ask band, a new build, 45+ days or a cut, the unit range, REO / bank-owned / short-sale / auction evidence in its own
    fields (engine.presend_gate.reo_reasons) and an institutional seller or iBuyer in its agent, office, broker or words. The same
    exclusions as a Realtor.com row: no supply ever comes in around them. The band and the days are the market's own where it states them
    (`market`, else the policy's market the candidate names, else the one holding its ZIP), else the policy's."""
    if str(c.get("property_type") or "").lower() not in HH_TYPES:
        return "type"
    if market is None:
        named = (pol.get("markets") or {}).get(_market_key(c.get("market"))) if c.get("market") else None
        market = named if isinstance(named, dict) else _market_of_zip(pol, c.get("zip"))
    lo, hi, min_dom = screen_numbers(pol, market)
    ask = _num(c.get("ask"))
    if not ask or ask < lo or ask > hi:
        return "price"
    text = str(c.get("description") or "")
    raw = c.get("raw") if isinstance(c.get("raw"), dict) else {}
    year = _num(c.get("year_built"))
    if (raw.get("flags") or {}).get("is_new_construction") or _NEW_BUILD.search(text) or (year and year >= _aware(now).year - 1):
        return "new_construction"
    if int(_num(c.get("dom")) or 0) < min_dom and c.get("price_cut") is not True:
        return "fresh"
    units = candidate_units(c)
    if units is None or units < int(pol.get("units_min", FALLBACK_UNITS[0])) or units > int(pol.get("units_max", MAX_UNITS)):
        return "units"
    from engine import presend_gate as pg
    if pg.reo_reasons(_prune_raw(raw, text or (raw.get("description") or {}).get("text"))):
        return "reo"
    office = c.get("office") if isinstance(c.get("office"), dict) else {}
    broker = c.get("broker") if isinstance(c.get("broker"), dict) else {}
    names = " ".join(str(x or "") for x in (c.get("agent_name"), office.get("name"), broker.get("name")))
    if _INSTITUTIONAL_NAME.search(names) or _INSTITUTIONAL_TEXT.search(text):
        return "institutional"
    return None


def _candidate(row: dict[str, Any], market: dict[str, Any]) -> dict[str, Any]:
    """A normalized listing -> the candidate shape refill and build_deal_item read (photo fields dropped, the gate's evidence kept)."""
    bpd = _sniper()
    photos = photo_count(row)
    raw = bpd.strip_photos(row.get("raw") or {})
    agent = bpd.agent_of({**row, "raw": raw})
    location = raw.get("location") if isinstance(raw.get("location"), dict) else {}
    county = location.get("county") if isinstance(location.get("county"), dict) else {}
    fips = re.sub(r"\D", "", str(county.get("fips_code") or ""))
    return {
        "street": _hc().street(str(row.get("address") or "")), "city": str(row.get("city") or "").strip(),
        "state": str(row.get("state") or "").strip().upper(), "zip": re.sub(r"\D", "", str(row.get("zip") or ""))[:5],
        "county_fips": fips if len(fips) == 5 else market.get("county_fips") or "", "county": market.get("county") or "",
        "ask": _num(row.get("list_price")), "dom": row.get("days_on_market"), "price_cut": price_cut({**row, "raw": raw}),
        "beds": row.get("beds"), "baths": row.get("baths"), "sqft": row.get("sqft"), "year_built": row.get("year_built"),
        "units": units_of(row), "property_type": row.get("property_type"), "photo_count": photos,
        "agent_name": agent.get("name") or "", "agent_email": agent.get("email") or "", "agent_phone": agent.get("phone") or "",
        "office": {"name": agent.get("office") or "", "email": agent.get("office_email") or ""}, "broker": {"name": agent.get("broker") or ""},
        "raw": _prune_raw(raw, row.get("description")),
        "listing_id": str(row.get("property_id") or row.get("mls") or ""), "url": row.get("url"),
        "property_id": str(row.get("property_id") or ""), "lat": _num(row.get("lat")), "lon": _num(row.get("lon")),
        "estimated_value": _num(row.get("estimated_value")), "original_list_price": _num(row.get("original_list_price")),
        "description": row.get("description") if isinstance(row.get("description"), str) else "",
        "distress": list(row.get("distress_keywords") or []), "market": market.get("key"), "market_label": market.get("label"),
        "last_sale_price": _num(row.get("last_sale_price")), "last_sale_date": row.get("last_sale_date"),
    }


def _rank_key(c: dict[str, Any]) -> tuple[Any, ...]:
    return (not c.get("price_cut"), -(int(_num(c.get("dom")) or 0)), -len(c.get("distress") or []), c.get("ask") or 0, c.get("street") or "")


REVERSE_MARKETS = True      # v7.1: policy() adds the reverse-wholesale markets (locked buy boxes) as tier 2
LOCKED_ZIPS_FIRST = True    # v7.1: ZIPs named in a locked buy box are pulled first in every market


def _zip_order(market: dict[str, Any]) -> list[str]:
    zips = list(market.get("zips") or [])
    if not zips:
        return []
    start = int((_run_state().get("zip_cursor") or {}).get(market["key"], 0)) % len(zips)
    order = zips[start:] + zips[:start]
    if LOCKED_ZIPS_FIRST:
        try:
            from engine import reverse_wholesale
            wanted = reverse_wholesale.priority_zips()
        except Exception:                                       # noqa: BLE001
            wanted = set()
        if wanted:
            order = [z for z in order if z in wanted] + [z for z in order if z not in wanted]
    return order


def _for_sale_key(zip_code: str, lo: int, hi: int, dom: int) -> str:
    """The ledger cache key of a ZIP's screened for-sale answer: the ZIP, the server-side band and the days on the market it was screened with."""
    return f"{FOR_SALE_CACHE_KEY}{zip_code}:{int(lo)}-{int(hi)}:{int(dom)}"


def _bump(stats: dict[str, int] | None, key: str) -> None:
    if stats is not None:
        stats[key] = stats.get(key, 0) + 1


def pull_listings(market_key: str, *, limit: int = 60, deadline: float | None = None, advance_cursor: bool = True, use_cache: bool = False,
                  store: bool = False, stats: dict[str, int] | None = None, skip_zips: Iterable[str] | None = None) -> list[dict[str, Any]]:
    """Pilot candidates in one market, best first (a price cut, then the longest on the market): ZIP by ZIP from a rotating cursor
    until `limit` candidates or the ZIP list is done. Robots.txt first; a ProviderBlocked, a 429 or PROVIDER_FAIL_STOP failed requests
    in a row (_provider_failed) stop this and every later pull in the process, and the refill's call ceiling or the rolling day's budget
    (provider_call_ceiling, PROVIDER_CALLS_PER_DAY) stops the ZIP loop before a request past it. Rows from another state or another ZIP
    than the market's are dropped. The server-side band and the screen are the market's own where it states them (screen_numbers: a tier 3
    market's $50K-$195K and 60 days).
    The refill's for-sale cache (2026-12-04 review: each night refill had asked every ZIP page again): with `use_cache`, a ZIP whose
    screened answer the ledger kept less than FOR_SALE_CACHE_HOURS ago (_for_sale_key: the ZIP, the band, the days) is served from it with
    no request (each candidate screened again: screen_candidate, so a narrower policy holds at once), and with `store` every ZIP asked keeps
    its screened candidates there (the refill passes store=not dry: a dry run reads the cache, never writes it). A cache hit still moves the
    ZIP cursor. `stats` (a dict) counts for_sale_cache_hits / for_sale_cached."""
    pol = policy()
    market = pol["markets"].get(_market_key(market_key))
    if not market or provider_blocked():
        return []
    ok, why = _realtor_robots()
    if not ok:
        _stop_provider(f"robots: {why}")
        return []
    lo, hi, _dom = screen_numbers(pol, market)
    zips = set(market["zips"])
    skip = frozenset(skip_zips or ())                           # v7.0d: ZIPs whose recent pulls were mostly listings we already have
    out: dict[str, dict[str, Any]] = {}
    pulled = 0

    def add(c: dict[str, Any]) -> None:
        key = _na().normalize_street(c.get("street")) + "|" + str(c.get("zip") or "")
        if c.get("street") and key not in out:
            out[key] = c

    for z in _zip_order(market):
        if len(out) >= limit or (deadline is not None and time.monotonic() > deadline):
            break
        if z in skip:
            _bump(stats, "dup_zips_skipped")
            continue
        cache_key = _for_sale_key(z, lo, hi, _dom)
        hit = _cached(cache_key, max_age_days=FOR_SALE_CACHE_HOURS / 24.0) if use_cache else None
        if isinstance(hit, list):                               # asked under FOR_SALE_CACHE_HOURS ago: no request, no call counted
            pulled += 1
            _bump(stats, "for_sale_cache_hits")
            for c in hit:
                if (isinstance(c, dict) and str(c.get("state") or "").upper() == market["state"] and str(c.get("zip") or "")[:5] in zips
                        and screen_candidate(c, pol, market=market) is None):
                    add(c)
            continue
        if provider_blocked() or not _calls_room(1):
            break
        try:
            rows = _fetch_for_sale(z, lo, hi, PER_ZIP_LIMIT)
        except ProviderCallCeiling:                             # nothing was asked: the ceiling stops this market's loop
            break
        except Exception as exc:                                # noqa: BLE001 - one ZIP failing never stops the market; a refusal does
            _provider_failed(exc)
            if _blocked_exc(exc):
                break
            pulled += 1
            continue
        _provider_answered()
        pulled += 1
        kept: list[dict[str, Any]] = []
        for row in rows:
            if str(row.get("state") or "").upper() != market["state"] or re.sub(r"\D", "", str(row.get("zip") or ""))[:5] not in zips:
                continue
            if screen_listing(row, pol, market=market) is None:
                c = _candidate(row, market)
                kept.append(c)
                add(c)
        if store:
            try:
                _store(cache_key, kept)
                _bump(stats, "for_sale_cached")
            except (sqlite3.Error, OSError, TypeError, ValueError):     # a cache that can't be written only costs a request next time
                pass
    if advance_cursor and pulled:
        mk = market["key"]
        n = len(market["zips"])

        def bump(doc: dict[str, Any]) -> None:
            cur = doc.setdefault("zip_cursor", {})
            cur[mk] = (int(cur.get(mk, 0)) + pulled) % n
        with contextlib.suppress(OSError, TimeoutError):
            _update_run_state(bump)
    return sorted(out.values(), key=_rank_key)[:limit]


def flip_evidence(row: dict[str, Any]) -> str | None:
    """Why a SOLD listing reads as a renovated flip: renovation words in its description, or a prior sale within 18 months at no more
    than 80% of this price (from the listing's own property history, when the provider returned one)."""
    m = _RENOVATED.search(str(row.get("description") or ""))
    if m:
        return "renovation words"
    price, sold = _num(row.get("sold_price")), str(row.get("sold_date") or "")
    hist = (row.get("raw") or {}).get("property_history") or []
    try:
        sold_day = date.fromisoformat(sold[:10])
    except ValueError:
        return None
    for ev in hist if isinstance(hist, list) and price else []:
        if not isinstance(ev, dict) or "sold" not in str(ev.get("event_name") or "").lower():
            continue
        try:
            d = date.fromisoformat(str(ev.get("date") or "")[:10])
        except ValueError:
            continue
        p = _num(ev.get("price"))
        if p and timedelta(days=30) <= sold_day - d <= timedelta(days=548) and p <= 0.80 * price:
            return "prior sale within 18 months at 80% or less"
    return None


def pull_recent_flips(market_key: str, *, days: int = 180, limit: int = 200) -> dict[str, Any]:
    """Sold listings in the market that read as flips -> the flip-active listing agents in state/flip_agents.json (name, email, phone,
    office, count, last_seen). A registry for the operator's own buyer outreach; nothing here is ever enqueued."""
    pol = policy()
    market = pol["markets"].get(_market_key(market_key))
    result: dict[str, Any] = {"flips": 0, "agents": 0}
    if not market or provider_blocked():
        return result
    ok, why = _realtor_robots()
    if not ok:
        _stop_provider(f"robots: {why}")
        return result
    bpd = _sniper()
    seen: dict[str, dict[str, Any]] = {}
    flips = 0
    for z in market["zips"]:
        if flips >= limit or provider_blocked():
            break
        try:
            rows = _fetch_sold(z, days, PER_ZIP_LIMIT)
        except SoldPullIncomplete as exc:                       # the pages that did arrive still name flips; the failed page counts
            rows = exc.rows
            _provider_cut_short(exc)
        except Exception as exc:                                # noqa: BLE001
            _provider_failed(exc)
            continue
        else:
            _provider_answered()
        for row in rows:
            if flips >= limit or str(row.get("state") or "").upper() != market["state"] or not flip_evidence(row):
                continue
            agent = bpd.agent_of({**row, "raw": bpd.strip_photos(row.get("raw") or {})})
            if not (agent.get("name") or agent.get("email")):
                continue
            flips += 1
            key = (agent.get("email") or f"{agent.get('name')}|{agent.get('office')}").lower()
            e = seen.setdefault(key, {"name": agent.get("name") or "", "email": agent.get("email") or "", "phone": agent.get("phone") or "",
                                      "office": agent.get("office") or "", "count": 0, "last_seen": "", "listings": []})
            lid = str(row.get("property_id") or row.get("url") or "")
            if lid and lid not in e["listings"]:
                e["listings"].append(lid)
                e["count"] += 1
            e["last_seen"] = max(e["last_seen"], str(row.get("sold_date") or ""))
    if seen:
        def merge(doc: dict[str, Any]) -> None:
            agents = doc.setdefault("agents", {})
            for key, new in seen.items():
                cur = agents.get(key) or {"name": new["name"], "email": new["email"], "phone": new["phone"], "office": new["office"],
                                          "count": 0, "last_seen": "", "listings": []}
                for lid in new["listings"]:
                    if lid not in cur["listings"]:
                        cur["listings"].append(lid)
                        cur["count"] = int(cur.get("count") or 0) + 1
                cur["listings"] = cur["listings"][-50:]
                for f in ("name", "email", "phone", "office"):
                    cur[f] = cur.get(f) or new[f]
                cur["last_seen"] = max(str(cur.get("last_seen") or ""), new["last_seen"])
                cur["market"] = market["key"]
                agents[key] = cur
            doc["updated"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        with _state_lock():
            doc = _read_private_json(flip_agents_path(), {}, set_aside=True)
            merge(doc)
            _write_private_json(flip_agents_path(), doc)
    result.update(flips=flips, agents=len(seen))
    return result


# A unit designator on a street line ("Apt 2", "Unit 3B", "# 2", "Ste 100"): two lines that both carry one must carry the same one.
_UNIT_TOKEN = re.compile(r"(?i)(?:#\s*|\b(?:apt|apartment|unit|ste|suite|bldg|building|fl|floor|rm|room|lot|trlr|spc)\b\.?\s*#?\s*)([a-z0-9-]+)\b")


def _unit_token(text: Any) -> str:
    """The unit of a street line ("123 Oak St Apt 2B" -> "2b"), "" when it names none (only the part before the first comma is read).
    A unit holds a digit or is one or two letters ("Apt B"): a word after one of those designators is a street name ("123 Lot Ave"),
    never a unit."""
    for m in _UNIT_TOKEN.finditer(str(text or "").split(",")[0]):
        tok = m.group(1).lower().strip("-")
        if tok and (re.search(r"\d", tok) or re.fullmatch(r"[a-z]{1,2}", tok)):
            return tok
    return ""


def _street_line(text: Any) -> str:
    return str(text or "").split(",")[0].strip()


# The whole house number at the start of a street line: digits with a letter suffix ("123A"), a range ("123-125") and a fraction token
# after it ("123 1/2": the rear house of a Cincinnati, Columbus or Dayton lot). public_data_enricher.parse_street keeps only the leading
# digits, so the loose match below compares this too.
_HOUSE_NO = re.compile(r"(?i)^\s*(\d+[a-z]?(?:\s*-\s*\d+[a-z]?)?)(?:\s+(\d+\s*/\s*\d+))?(?![a-z0-9/])")


def _house_number(line: Any) -> str:
    """"123 1/2 Oak St" -> "123 1/2", "123A Oak St" -> "123a", "123-125 Oak St" -> "123-125", "Oak St" -> ""."""
    m = _HOUSE_NO.match(str(line or ""))
    if not m:
        return ""
    num = re.sub(r"\s+", "", m.group(1)).lower()
    frac = re.sub(r"\s+", "", m.group(2) or "")
    return f"{num} {frac}" if frac else num


STREET_EXACT, STREET_LOOSE = 2, 1


def street_match_level(ours: Any, theirs: Any) -> int:
    """How surely a provider row's street line is this house's: STREET_EXACT (the sender's normalized street key is the same),
    STREET_LOOSE (engine.public_data_enricher.same_street on the parsed lines: the same name, spelled or numeric ordinals alike, "123 First
    St" / "123 1st St", a suffix one side leaves out), else 0. Never 0 < level when the units differ or only one line names a unit (unit 2
    is not unit 3, and "123 Oak St" may be another unit of the building); the loose match also needs the WHOLE house number ("123 1/2" is
    the rear house, "123A" and "123-125" are other numbers), the same post-direction (NW is not SW) and a pre-direction both lines state
    or neither ("123 Oak St" is not "123 N Oak St")."""
    a, b = _street_line(ours), _street_line(theirs)
    if not a or not b or _unit_token(a) != _unit_token(b):
        return 0
    na = _na()
    if na.normalize_street(a) == na.normalize_street(b):
        return STREET_EXACT
    try:
        from engine import public_data_enricher as pde
        pa, pb = pde.parse_street(a), pde.parse_street(b)
        if pa is None or pb is None or not pde.same_street(pa, pb):
            return 0
    except Exception:                                           # noqa: BLE001 - no parser: only the exact normalized key matches
        return 0
    if _house_number(a) != _house_number(b) or pa.predir != pb.predir or pa.postdir != pb.postdir:
        return 0
    return STREET_LOOSE


def same_listing_street(ours: Any, theirs: Any) -> bool:
    """Is a provider row's street line this house's (street_match_level: exactly, or loosely with the same whole number, directions and
    unit)?"""
    return street_match_level(ours, theirs) > 0


def _audit_of(row: dict[str, Any]) -> dict[str, Any]:
    """A provider row -> the sniper-style evidence {office, broker, raw, listing} the sender's pre-send gate reads."""
    bpd = _sniper()
    raw = bpd.strip_photos(row.get("raw") or {})
    agent = bpd.agent_of({**row, "raw": raw})
    return {"office": {"name": agent.get("office") or "", "email": agent.get("office_email") or ""}, "broker": {"name": agent.get("broker") or ""},
            "raw": _prune_raw(raw, row.get("description")),
            "listing": {"listing_id": str(row.get("property_id") or row.get("mls") or ""), "url": row.get("url"), "status": row.get("status"),
                        "mls_status": row.get("mls_status"), "list_price": row.get("list_price"), "days_on_market": row.get("days_on_market"),
                        "agent_name": agent.get("name") or "", "agent_email": agent.get("email") or "", "agent_phone": agent.get("phone") or ""}}


def listing_lookup(street: str, city: str, state: str, zip_code: str) -> dict[str, Any]:
    """The listing record for one address -> {"status": "ok" | "no_record" | "error", "audit": dict | None, "error": str | None,
    "matched": {"city", "state", "zip"} | None}.

    One provider search for "street, city, ST zip"; on a miss, ONE more for "street zip" without the city (the provider's suggestion
    search resolves a suburb-labelled city to the whole city and answers with unrelated rows, so the postal city can hide the house).
    A row matches when its street line is this house's (street_match_level: the sender's normalized key, or spelled and numeric ordinals
    alike with the same whole house number, directions and unit) AND its ZIP is this ZIP (with no ZIP given: the same state and city). In
    each answer an exact match wins over a loose one, whatever the provider's order (the front house "123 Oak St" listed before the rear
    house "123 1/2 Oak St" never lends the rear house its evidence). "ok" carries the evidence (_audit_of) and the listing's OWN city /
    state / ZIP in "matched" (a suburb's postal city the caller may not have had). "no_record" only when every search answered and none
    matched; a provider exception, a pause after a refusal, a robots.txt refusal or the refill's call ceiling ("call_ceiling") is "error"
    with the exception's name or a short code (retryable: never read as "the listing is gone")."""
    out: dict[str, Any] = {"status": "error", "audit": None, "error": None, "matched": None}
    if provider_blocked():
        out["error"] = "provider_paused"
        return out
    ok, why = _realtor_robots()
    if not ok:
        _stop_provider(f"robots: {why}")
        out["error"] = "robots"
        return out
    zip5 = re.sub(r"\D", "", str(zip_code or ""))[:5]
    st = str(state or "").strip().upper()
    city_key = " ".join(str(city or "").lower().split())
    queries = [", ".join(p for p in (str(street or "").strip(), str(city or "").strip(), f"{st} {zip5}".strip()) if p)]
    if len(zip5) == 5:
        queries.append(f"{_street_line(street)} {zip5}")
    for query in dict.fromkeys(queries):
        if not _calls_room(1):                                  # the refill's call ceiling: not asked, retryable like any error
            out["error"] = "call_ceiling"
            return out
        try:
            rows = _fetch_address(query)
        except Exception as exc:                                # noqa: BLE001 - a failed search says nothing about the listing: retry later
            _provider_failed(exc)
            out["error"] = _exc_kind(exc)
            return out
        _provider_answered()
        best: tuple[int, dict[str, Any], str, str] | None = None
        for row in rows or []:
            level = street_match_level(street, row.get("address")) if isinstance(row, dict) else 0
            if not level or (best is not None and level <= best[0]):
                continue
            rzip = re.sub(r"\D", "", str(row.get("zip") or ""))[:5]
            rstate = str(row.get("state") or "").strip().upper()
            if len(zip5) == 5:
                if rzip != zip5:
                    continue
            elif rstate != st or " ".join(str(row.get("city") or "").lower().split()) != city_key:
                continue
            best = (level, row, rzip, rstate)
            if level == STREET_EXACT:
                break
        if best is not None:
            _level, row, rzip, rstate = best
            out.update(status="ok", audit=_audit_of(row), error=None,
                       matched={"city": str(row.get("city") or "").strip(), "state": rstate, "zip": rzip})
            return out
    out["status"] = "no_record"
    return out


def listing_audit(street: str, city: str, state: str, zip_code: str) -> dict[str, Any] | None:
    """listing_lookup's evidence {office, broker, raw, listing}, or None when it found no record or could not ask (a thin wrapper kept for
    older callers: a caller that must tell "not listed" from "ask again later" reads listing_lookup's status)."""
    res = listing_lookup(street, city, state, zip_code)
    return res["audit"] if res.get("status") == "ok" else None


# =============================================================================================================================
# rehab (condition words + the Midwest scopes of scripts/mi_auto_underwrite.py)
# =============================================================================================================================
_SCOPES = ("light", "medium", "heavy", "gut")


def estimate_rehab(sqft: Any, text: str | None, *, units: int = 1) -> dict[str, Any]:
    """Rehab dollars from the living area and the listing's condition words: engine.rehab.description_tier reads the words, the scope
    is priced with scripts/mi_auto_underwrite.rehab_dollars (light 15 / medium 35 / heavy 60 / gut 85 $ per sq ft, at least $8,000).
    Never under the medium scope: with no photos, text alone cannot prove a cosmetic-only house."""
    from engine import rehab as rh
    mi = _script("mi_auto_underwrite")
    tier, why = rh.description_tier(text or "")
    scope = {"LIGHT": "light", "MEDIUM": "medium", "HEAVY": "heavy"}.get(str(getattr(tier, "value", tier) or ""), "medium")
    if _GUT_WORDS.search(text or ""):
        scope = "gut"
    if _SCOPES.index(scope) < _SCOPES.index("medium"):
        scope = "medium"
    area = _num(sqft)
    assumed = not (area and area > 300)
    if assumed:
        area = float(DEFAULT_SQFT_PER_UNIT * max(1, int(units or 1)))
    return {"rehab": int(mi.rehab_dollars(scope, float(area), {})), "scope": scope, "sqft_used": int(area), "sqft_assumed": assumed,
            "basis": why or "no condition words (text alone: medium)", "helper": "mi_auto_underwrite.rehab_dollars + rehab.description_tier"}


# =============================================================================================================================
# after-repair value from sold comps (comps_arv is pure; SoldComps holds one refill's sold rows: one pull per ZIP, cached 3 days)
# =============================================================================================================================
# Why: Realtor.com's estimate on an ACTIVE listing is an as-is number (0.98-1.15x the ask on the 2026-12-02 probe, median 1.01), so with
# ARV = that estimate the flip exit reached 0.70 of the ask on 9 of 255 pilot houses, all of them at an estimate of 1.40x the ask or more
# (more likely a data error than a bargain). Renovated resales near the house are the after-repair price. Valued leave-one-out from the
# other sales of their market, the probe's renovated resales came out 1.4% low at the median with a median error of 12.5% under the first
# rules (the renovated median alone -0.6% / 11.5%, the 70th-percentile fallback -4.1% / 19.8%), where the every-sale median ran 9% low and
# engine/listing_comps' top-30% median 10% high. Re-run offline on the same probe rows after the 2026-12-02 review's fixes (the
# local-market ceiling, the MLS switch after the trim, package deeds near the house, the wording rules below, doubles and 2 flats typed
# single family): 175 of the 195 renovated single-family resales valued, -2.3% at the median with a median error of 11.2% (renovated
# median -2.3% / 10.8%, 70th percentile -2.3% / 16.0%; before the fixes 168 of 194, -1.7% / 12.5%, the 70th percentile -5.8% / 20.1%).
# On the 9 the local-market ceiling held, the value without it ran 12.7% high at the median (median error 12.7%), with it 8.6% low (10.4%):
# a conservative cap. The candidates: 28 of 267 viable, 84 read as retail, 50 left to the operator (2-4 units, no living area, too few
# comps, comps at 2.5x the ask; before the fixes 29 / 82 / 52, 4 of the 29 viable only at that cap).
#
# A renovation or retail phrase (_RENOVATED, scripts/mi_auto_underwrite.STRONG_RETAIL) is finished work only when nothing around it reads
# it as work still to do (_done):
#   * the last three words before it (no sentence or clause break, a dash included, in between): work to do ("needs a full rehab", "ready
#     for a total renovation", "calls for a full renovation"), a negation ("is not move-in ready", "hasn't been fully updated", "won't be
#     move-in ready", "doesn't qualify as turnkey", "far from / nowhere near / anything but move-in ready", "almost turnkey") or a
#     hypothetical ("could easily be move-in ready", "must be fully renovated", "has to be completely remodeled", "make it turnkey", never
#     "must be the most ..."); "will be" right before it ("will be move-in ready"); "needs ... to be" earlier in its sentence;
#   * what follows it: "needed / required / necessary" ("full rehab needed"), a condition ("move-in ready once the furnace is replaced"),
#     a system ("recently updated roof and furnace": the systems were updated, not the house; also a system right before it, "the furnace
#     was recently updated") and, after a rehab / renovation / remodel NOUN, "opportunity / project / potential / candidate / special";
#   * a rehab / renovation / remodel noun counts only with a word in its sentence that says it was done ("completed", "new", a year,
#     "move-in", "turnkey" ...): "Full rehab." alone or "with a full remodel you could double the value" is not finished work, while
#     "full rehab completed", "after a full renovation in 2025" and "with a fully renovated kitchen" are.
# Distress words count only OUTSIDE those phrases ("full rehab completed" is finished, "needs a full rehab" is not), and a listing that
# negates any such phrase outright ("Not move-in ready, but the kitchen was fully renovated in 2010") is not a finished house.
_W = r"[\w'’][^\s.,;:!?()\[\]–—]*"      # one word: it starts with a letter, digit or apostrophe and holds no sentence or clause break
_NEGATION = (r"not(?!\s+(?:only|just|merely|simply)\b)|(?:is|was|are|were|has|have|had)n['’]?t|"
             r"(?:wo|ca|do|does|did)n['’]?t\s+(?:be|been|qualify|count|look|seem|feel|come)|never|no longer|far from|nowhere near|"
             r"anything but|almost|nearly")
_NOT_DONE_BEFORE = re.compile(
    r"(?i)\b(?:needs?|needing|in need of|requires?|ready for|perfect for|great for|ideal for|candidate for|awaiting|waiting for|bring your|"
    r"could use|calls for|without|make it|" + _NEGATION + r"|"
    r"(?:could|can|would|must|should|has to|have to)(?:\s+\w+ly)?\s+be(?!\s+(?:the\s+)?(?:most|best|more|better|one|among)\b))\b"
    r"(?:\s+" + _W + r"){0,3}\s*$|"
    r"\bwill\s+be\s*$|\b(?:needs?|needing|requires?)\b[^.!?;]{0,60}\bto\s+be\s*$")
_NEGATED_BEFORE = re.compile(r"(?i)\b(?:" + _NEGATION + r")\b(?:\s+" + _W + r"){0,3}\s*$")
_NOT_DONE_AFTER = re.compile(r"(?i)^\s*(?:is\s+|are\s+|was\s+)?(?:needed|required|necessary)\b|"
                             r"^[^.,;:!?]{0,40}\bonce\b(?![\s-]+(?:again|more|in)\b)")
_NOUN_NOT_DONE_AFTER = re.compile(r"(?i)^\s*(?:" + _W + r"\s+)?(?:opportunity|project|potential|candidate|special)\b")
_COMPONENTS = (r"roofs?|furnaces?|hvac|a/c|ac|air conditioning|electrical|electric|panel|plumbing|windows?|water heaters?|siding|"
               r"gutters?|porch|deck|driveway|fence|boiler|sewer")
_COMPONENT_AFTER = re.compile(r"(?i)^\s+(?:" + _W + r"\s+){0,2}?(?:" + _COMPONENTS + r")\b")
_COMPONENT_BEFORE = re.compile(r"(?i)\b(?:" + _COMPONENTS + r")\s+(?:(?:was|were|is|are|has been|have been|had been)\s+)?$")
_NOUN_FORM = re.compile(r"(?i)\b(?:rehab|renovation|remodel)$")
_DONE_CUE = re.compile(r"(?i)\b(?:completed?|done|finished|just|recent(?:ly)?|new(?:ly)?|updated|(?:19|20)\d\d|throughout|top to bottom|"
                       r"move[- ]in|turn[- ]?key)\b")
_SENTENCE_END = re.compile(r"[.!?;]")
WORDING_WINDOW = 80                # characters of text before a phrase that the before-rules read
# Distress words beyond scripts/mi_auto_underwrite.DISTRESS (as-is, TLC, fixer, rehab, gut, fire damage, estate sale ...): on the probe the
# renovation hits that also said "investor" sold at a median $117 per sq ft against $175 for the rest. A bare "fire" is a fire pit.
_MORE_DISTRESS = re.compile(r"(?i)\binvestors?\b|\bfire[- ]?damaged?\b|\bsmoke[- ]?damaged?\b|\b(?:after|from) (?:a|the) fire\b|"
                            r"\bburn(?:ed|t)[- ](?:out|down)\b|\bfire (?:loss|sale|restoration)\b")
# A sold lot or teardown is the land's price, not a house's.
_LOT_SOLD = re.compile(r"(?i)\b(?:vacant lot|lot only|land only|buildable lot|empty lot|value (?:is )?in the land|land value|lot value|"
                       r"tear[- ]?down)\b")


def _zip5(value: Any) -> str:
    return re.sub(r"\D", "", str(value or ""))[:5]


def _day(value: Any) -> date | None:
    try:
        return date.fromisoformat(str(value or "")[:10])
    except ValueError:
        return None


def _addr_key(street: Any, zip_code: Any) -> str:
    """"123 EXAMPLE ST|45205" (core.text.normalize_street: "Street" and "St" alike), "" without a street."""
    from core.text import normalize_street
    s = normalize_street(str(street or ""))
    return f"{s}|{_zip5(zip_code)}" if s else ""


def _unit_class(units: Any) -> str | None:
    """"1" for a single family, "2-4" for a 2-4 unit building, None for anything else (5+, a fraction, unknown)."""
    n = _num(units)
    if n is None or n != int(n):
        return None
    return "1" if n == 1 else "2-4" if 2 <= n <= 4 else None


def _parcel_multi(parcel: Any) -> bool:
    """Does the county's parcel record (engine.public_data_enricher: class_code / land_use) describe a building of 2+ units?"""
    if not isinstance(parcel, dict):
        return False
    code = re.match(r"\s*(\d{3})(?:\.0+)?\s*$", str(parcel.get("class_code") or ""))
    return bool(code and _PARCEL_MULTI_CODE.match(code.group(1))) or bool(_PARCEL_MULTI_TEXT.search(str(parcel.get("land_use") or "")))


def _distress(text: str) -> bool:
    return bool(_script("mi_auto_underwrite").DISTRESS.search(text) or _MORE_DISTRESS.search(text))


def _distress_outside_phrases(text: str) -> bool:
    """A distress word (mi_auto_underwrite.DISTRESS, _MORE_DISTRESS) outside the renovation / retail phrases themselves: DISTRESS holds a
    bare "rehab" and "gut", which would otherwise void "full rehab completed" and "gut renovated". "Needs a full rehab" is left to _done."""
    mi = _script("mi_auto_underwrite")
    return _distress(mi.STRONG_RETAIL.sub(" ", _RENOVATED.sub(" ", text)))


def _sentence_around(text: str, start: int, end: int) -> str:
    """The rest of the sentence a phrase sits in (text[start:end] left out): from the last . ! ? or ; before it to the next one after it."""
    lo = max((m.end() for m in _SENTENCE_END.finditer(text, 0, start)), default=0)
    nxt = _SENTENCE_END.search(text, end)
    return text[lo:start] + " " + text[end:nxt.start() if nxt else len(text)]


def _done(text: str, m: re.Match[str]) -> bool:
    """Does this match of a renovation / retail phrase read as work already done (the rules above the patterns)?"""
    before, after = text[max(0, m.start() - WORDING_WINDOW):m.start()], text[m.end():m.end() + 60]
    if (_NOT_DONE_BEFORE.search(before) or _NOT_DONE_AFTER.search(after) or _COMPONENT_AFTER.search(after)
            or _COMPONENT_BEFORE.search(before)):
        return False
    if _NOUN_FORM.search(m.group(0)):
        return not _NOUN_NOT_DONE_AFTER.search(after) and bool(_DONE_CUE.search(_sentence_around(text, m.start(), m.end())))
    return True


def finished_wording(text: Any) -> str | None:
    """"renovation words" (fully / beautifully / recently renovated, remodeled, updated, a full rehab completed, flipped ...) or "retail
    wording" (scripts/mi_auto_underwrite.STRONG_RETAIL: move-in ready, turnkey, gut renovated, brand new kitchen ...) when listing text
    reads as FINISHED work, else None: no distress word outside those phrases (mi_auto_underwrite.DISTRESS plus investor and fire / smoke
    damage), none of them negated outright, and at least one of them that reads as work already done (_done: not work still to do, not
    negated, not hypothetical, not a system alone; a rehab noun only with a word in its sentence that says it was done). The one reading of
    a listing's words for both a sold comp (renovated_evidence) and the house itself (subject_reads_retail)."""
    t = str(text or "")
    if not t or _distress_outside_phrases(t):
        return None
    mi = _script("mi_auto_underwrite")
    found = [*_RENOVATED.finditer(t), *mi.STRONG_RETAIL.finditer(t)]
    if any(_NEGATED_BEFORE.search(t[max(0, m.start() - WORDING_WINDOW):m.start()]) for m in found):
        return None
    if any(_done(t, m) for m in _RENOVATED.finditer(t)):
        return "renovation words"
    if any(_done(t, m) for m in mi.STRONG_RETAIL.finditer(t)):
        return "retail wording"
    return None


def renovated_evidence(row: dict[str, Any]) -> str | None:
    """Why a SOLD listing's price is an after-repair price, else None: finished_wording on its description, else (its description holds
    no distress word and no renovation / retail phrase at all: a phrase that did not read as done is work still to do) a prior sale within
    18 months at 80% or less of this one (flip_evidence's history branch, when the provider returned a history; a fixer resold at a
    wholesale markup carries that history too). On the probe, renovation words also fired on houses sold still needing the work (about $70
    per sq ft against $172 for the clean ones): the negation and distress rules are what leave those out."""
    text = str(row.get("description") or "")
    words = finished_wording(text)
    if words:
        return words
    if text and (_distress(text) or _RENOVATED.search(text) or _script("mi_auto_underwrite").STRONG_RETAIL.search(text)):
        return None
    return flip_evidence({**row, "description": ""})


def subject_reads_retail(text: Any) -> bool:
    """Does a FOR-SALE listing read as an already-finished house (finished_wording: renovated / move-in-ready wording, not negated or
    hypothetical, and no distress word)? A renovated house is a retail sale, not a wholesale deal: it is never priced or pulled for."""
    return finished_wording(text) is not None


def _slim_sold(row: dict[str, Any]) -> dict[str, Any]:
    """A normalized homeharvest sold row -> the facts comps_arv reads (the ledger caches these): no description text, no advertiser, no
    raw payload. The unit count (units_of: a "single family" whose words describe 2+ units is a 2-4 unit sale), the renovated evidence,
    the lot and the new-construction flags (its flag, _NEW_BUILD or _NEW_BUILD_SOLD wording) are read from the listing here, once."""
    desc = row.get("description") if isinstance(row.get("description"), str) else ""
    raw = row.get("raw") if isinstance(row.get("raw"), dict) else {}
    flags = raw.get("flags") if isinstance(raw.get("flags"), dict) else {}
    return {"address": str(row.get("address") or "").strip(), "zip": _zip5(row.get("zip")), "state": str(row.get("state") or "").strip().upper(),
            "lat": _num(row.get("lat")), "lon": _num(row.get("lon")), "property_type": str(row.get("property_type") or "").strip().lower(),
            "units": units_of(row), "sqft": _num(row.get("sqft")), "year_built": _num(row.get("year_built")),
            "sold_price": _num(row.get("sold_price")), "sold_date": str(row.get("sold_date") or "")[:10], "mls": bool(row.get("mls")),
            "property_id": str(row.get("property_id") or ""), "evidence": renovated_evidence(row) or "", "lot": bool(_LOT_SOLD.search(desc)),
            "new_build": bool(_NEW_BUILD.search(desc) or _NEW_BUILD_SOLD.search(desc) or flags.get("is_new_construction"))}


def _slimmed(rows: Any) -> list[dict[str, Any]]:
    """Sold rows in the _slim_sold shape (rows already in it, e.g. from the cache, are kept as they are)."""
    return [r if "evidence" in r else _slim_sold(r) for r in (rows or []) if isinstance(r, dict)]


def _package_keys(rows: list[dict[str, Any]]) -> set[tuple[float, str]]:
    """(price, sold date) pairs recorded on 2+ different addresses: one bulk deed whose total is printed on every parcel it covered (on the
    probe one deed's total sat on 52 Cincinnati public-record rows up to 3.5 miles apart). screen_comps hands in, before any other filter,
    the rows near the house (within PACKAGE_MILES, or with no map point) and, separately, every public-record (non-MLS) row: a package
    that is partly outside the size band or the comp radius still marks the rows inside it, while an MLS closing at one house's round
    price on the same day as another's miles away marks nothing (engine.comps.package_deed_keys for these rows)."""
    seen: dict[tuple[float, str], set[str]] = {}
    for r in rows:
        price, day = _num(r.get("sold_price")), _day(r.get("sold_date"))
        if price and day:
            key = _addr_key(r.get("address"), r.get("zip")) or f"pid:{r.get('property_id') or id(r)}"
            seen.setdefault((float(price), day.isoformat()), set()).add(key)
    return {k for k, addrs in seen.items() if len(addrs) >= 2}


def _subject_problem(subject: dict[str, Any], *, need_ask: bool = True) -> str | None:
    """Why no comps value can be had for this house at all (so no sold pull is made for it), else None."""
    sqft = _num(subject.get("sqft"))
    if not sqft:
        return "no living area on record (a value per sq ft is never invented)"
    if sqft < COMP_MIN_SQFT:
        return f"a stated living area under {COMP_MIN_SQFT} sq ft is no house's"
    if _unit_class(subject.get("units") if subject.get("units") is not None else 1) is None:
        return "not a 1-4 unit house"
    if _num(subject.get("lat")) is None or _num(subject.get("lon")) is None:
        return "no map point for the house: comps can't be held to a radius"
    ask = _num(subject.get("ask"))
    if need_ask and (not ask or ask <= 0):
        return f"no ask: the {ARV_ASK_CAP:g}x-ask cap can't be held"
    return None


def screen_comps(subject: dict[str, Any], sold_rows: list[dict[str, Any]], *, today: date) -> tuple[list[dict[str, Any]], dict[str, int]]:
    """(the valid comps for `subject`, nearest first; the drop counts by reason). subject: {sqft, units, lat, lon, street, zip[, state,
    year_built, property_id]}; sold_rows: normalized homeharvest sold rows or _slim_sold rows. A comp is a residential sale (HH_TYPES:
    never a condo, townhome, lot or mobile home) of the subject's unit class (single family vs 2-4 units), in its state, never the
    subject's own address or record, $40K-$2.5M and $25-$850 per sq ft (engine.comps.CompHygiene with this market's floor), a stated
    living area of 400+ sq ft within 25% of the subject's, sold in the last SOLD_DAYS days (never a future date), not a row of a package
    deed (_package_keys: over the sales within PACKAGE_MILES, and over the public-record sales anywhere), not a lot or teardown, not new
    construction (its own words or flag; engine.comps.kind_mismatch for an older house by year; built in the last
    engine.comps.NEW_BUILD_YEARS when the subject's year is unknown), at a known point within COMP_MAX_MILES, counted once. Pure: no
    network, no files."""
    from core.geo import haversine_miles
    from engine.comps import NEW_BUILD_YEARS, CompHygiene, SubjectKind, kind_mismatch
    rows = _slimmed(sold_rows)
    drops: dict[str, int] = {}
    if _subject_problem(subject, need_ask=False):
        return [], drops
    hygiene = CompHygiene(min_price=COMP_MIN_PRICE, max_price=COMP_MAX_PRICE, ppsf_min=COMP_PPSF_MIN, ppsf_max=COMP_PPSF_MAX)
    sqft, lat, lon = float(_num(subject["sqft"]) or 0), float(_num(subject["lat"]) or 0), float(_num(subject["lon"]) or 0)
    cls = _unit_class(subject.get("units") if subject.get("units") is not None else 1)
    state = str(subject.get("state") or "").strip().upper()
    own, own_pid = _addr_key(subject.get("street"), subject.get("zip")), str(subject.get("property_id") or "")
    year = _num(subject.get("year_built"))
    kind = SubjectKind(year_built=int(year) if year and year >= 1750 else None)
    recent = today.year - NEW_BUILD_YEARS                # a comp built this year or later is new construction for a house of unknown age

    def near(r: dict[str, Any]) -> bool:
        clat, clon = _num(r.get("lat")), _num(r.get("lon"))
        return clat is None or clon is None or haversine_miles(lat, lon, clat, clon) <= PACKAGE_MILES
    # a bulk deed: its (price, date) on 2+ addresses near the house, or on 2+ public-record (non-MLS) rows anywhere (a deed's total is a
    # public-record artifact; MLS closings miles apart at one round price on one day are two flips, not one deed)
    packages = _package_keys([r for r in rows if near(r)]) | _package_keys([r for r in rows if not r.get("mls")])
    lo, hi = sqft * (1 - COMP_SQFT_BAND), sqft * (1 + COMP_SQFT_BAND)
    seen: set[tuple[str, str, float]] = set()
    out: list[dict[str, Any]] = []

    def drop(why: str) -> None:
        drops[why] = drops.get(why, 0) + 1
    for r in rows:
        ptype = str(r.get("property_type") or "").lower()
        if ptype not in HH_TYPES:
            drop("type")
            continue
        if _unit_class(r.get("units")) != cls:
            drop("unit_class")
            continue
        if state and str(r.get("state") or "").strip().upper() != state:
            drop("state")
            continue
        key = _addr_key(r.get("address"), r.get("zip"))
        if (own and key == own) or (own_pid and str(r.get("property_id") or "") == own_pid):
            drop("subject")
            continue
        price, day, area = _num(r.get("sold_price")), _day(r.get("sold_date")), _num(r.get("sqft"))
        if not price or not hygiene.price_ok(price):
            drop("price")
            continue
        if day is None or day > today or (today - day).days > SOLD_DAYS:
            drop("sold_date")
            continue
        if not area or area < COMP_MIN_SQFT:
            drop("no_sqft")
            continue
        if not hygiene.ppsf_ok(price, area):
            drop("ppsf")
            continue
        if not lo <= area <= hi:
            drop("sqft_band")
            continue
        if (float(price), day.isoformat()) in packages:
            drop("package_deed")
            continue
        if r.get("lot"):
            drop("lot")
            continue
        built = _num(r.get("year_built"))
        built_year = int(built) if built and built >= 1750 else None
        if r.get("new_build") or kind_mismatch(kind, ptype, built_year, today=today) or (
                kind.year_built is None and built_year is not None and built_year >= recent):
            drop("new_construction")
            continue
        clat, clon = _num(r.get("lat")), _num(r.get("lon"))
        if clat is None or clon is None:
            drop("no_location")
            continue
        miles = haversine_miles(lat, lon, clat, clon)
        if miles > COMP_MAX_MILES:
            drop("radius")
            continue
        once = (key or f"pid:{r.get('property_id') or id(r)}", day.isoformat(), float(price))
        if once in seen:
            drop("duplicate")
            continue
        seen.add(once)
        out.append({"address": str(r.get("address") or ""), "zip": _zip5(r.get("zip")), "sold_price": int(round(price)),
                    "sold_date": day.isoformat(), "sqft": int(round(area)), "distance_mi": miles, "ppsf": price / area,
                    "renovated": bool(r.get("evidence")), "mls": bool(r.get("mls"))})
    out.sort(key=lambda c: (c["distance_mi"], c["sold_date"]))
    return out, drops


def _trim(comps: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """engine/listing_comps' trimming of a comp set by $ per sq ft: the IQR fence (5+ comps), nothing under 0.4x the median, then the
    0.6-1.6x band around the median (3+ comps; it catches the one outlier in four that an IQR can't see)."""
    from engine.comps import iqr_filter, ppsf_outliers
    if not comps:
        return []
    vals = [c["ppsf"] for c in comps]
    lo, hi = iqr_filter(vals)
    med = sorted(vals)[len(vals) // 2]
    kept = [c for c in comps if lo <= c["ppsf"] <= hi and c["ppsf"] >= 0.4 * med]
    band_lo, band_hi = ppsf_outliers([c["ppsf"] for c in kept])
    return [c for c in kept if band_lo <= c["ppsf"] <= band_hi]


def _local_ceiling(comps: list[dict[str, Any]], used: list[dict[str, Any]]) -> float | None:
    """The highest price the house's own pocket supports when the value came from beyond half a mile: the highest of the MIN_SOLD_COMPS+
    trimmed valid sales within COMP_NEAR_MILES, never under a comp the value itself used within that distance (the trim drops a pocket's
    few renovated resales as outliers among its fixers). None when fewer than MIN_SOLD_COMPS sold that close: no local market to hold to."""
    near = [c for c in comps if c["distance_mi"] <= COMP_NEAR_MILES]
    local = _trim(near)
    if len(local) < MIN_SOLD_COMPS:
        return None
    return float(max([c["sold_price"] for c in local] + [c["sold_price"] for c in used if c["distance_mi"] <= COMP_NEAR_MILES]))


def _public_comp(c: dict[str, Any]) -> dict[str, Any]:
    return {"address": c["address"], "zip": c["zip"], "sold_price": c["sold_price"], "sold_date": c["sold_date"], "sqft": c["sqft"],
            "distance_mi": round(float(c["distance_mi"]), 2), "price_per_sqft": round(float(c["ppsf"]), 1), "renovated": c["renovated"],
            "mls": c["mls"]}


def comps_arv(subject: dict[str, Any], sold_rows: list[dict[str, Any]], *, today: date | None = None) -> dict[str, Any]:
    """The after-repair value of one house from sold comps. Pure: no network, no files.
    subject: {sqft, units, lat, lon, ask, street, zip[, state, year_built, property_id]}; sold_rows: normalized homeharvest sold rows (or
    _slim_sold rows). -> {"arv": float | None, "method": RENOVATED_METHOD | SOLD_METHOD | None, "comps_used": [...] nearest first,
    "radius": 0.5 | 1.0 | None, "notes": [...], "caps": [...], "drops": {reason: count}, "rate": $ per sq ft | None}.

    The comps are screen_comps'. ARV_STEPS are tried in order and the first with enough comps after engine/listing_comps' $ per sq ft
    trimming (_trim) answers: renovated resales (renovated_evidence; MIN_RENOVATED_COMPS) within half a mile, then a mile, at their MEDIAN
    $ per sq ft; else every valid sale (the trimmed MLS closings alone when MIN_SOLD_COMPS of them remain, else every trimmed sale;
    MIN_SOLD_COMPS) within half a mile, then a mile, at their SOLD_PERCENTILE. The rate times the living area (never more than
    engine.comps.SQFT_SCALE_CAP x the comps' median area) is held to the highest comp price used; when the answer came from beyond half a
    mile, to the local market too ("local_market": the highest price among the 5+ trimmed sales within half a mile, or a comp used there,
    when that many sold there: renovated resales a mile off never value a pocket where nothing near sold that high); and to ARV_ASK_CAP x
    the ask ("ask_multiple": a disagreement _underwrite leaves to the operator). Each cap that bites is listed in "caps"; the value is
    floored to the $500. No living area, no map point, no ask or too few comps = no value (arv None): nothing is invented."""
    from engine.comps import SQFT_SCALE_CAP, percentile
    today = today or datetime.now(ET).date()
    out: dict[str, Any] = {"arv": None, "method": None, "comps_used": [], "radius": None, "notes": [], "caps": [], "drops": {}, "rate": None}
    notes, caps = out["notes"], out["caps"]
    problem = _subject_problem(subject)
    if problem:
        notes.append(f"no comps value: {problem}")
        return out
    comps, out["drops"] = screen_comps(subject, sold_rows, today=today)
    chosen: tuple[str, float, list[dict[str, Any]]] | None = None
    misses: list[str] = []
    for kind, radius in ARV_STEPS:
        need = MIN_RENOVATED_COMPS if kind == "renovated" else MIN_SOLD_COMPS
        pool = [c for c in comps if c["distance_mi"] <= radius and (kind == "sold" or c["renovated"])]
        if kind == "sold":                                      # the MLS closings alone only when enough of them survive the trim
            mls = _trim([c for c in pool if c["mls"]])
            pool = mls if len(mls) >= need else _trim(pool)
        else:
            pool = _trim(pool)
        if len(pool) >= need:
            chosen = (kind, radius, pool)
            break
        misses.append(f"{len(pool)} {kind} comp{'' if len(pool) == 1 else 's'} within {radius:g} mi (need {need})")
    if chosen is None:
        notes.append("no comps value: " + "; ".join(misses))
        return out
    kind, radius, used = chosen
    sqft, ask = float(_num(subject["sqft"]) or 0), float(_num(subject["ask"]) or 0)
    rates = [c["ppsf"] for c in used]
    rate = statistics.median(rates) if kind == "renovated" else percentile(rates, SOLD_PERCENTILE)
    area = min(sqft, SQFT_SCALE_CAP * statistics.median(c["sqft"] for c in used))
    if area < sqft:
        caps.append("living_area")
        notes.append(f"living area held to {SQFT_SCALE_CAP:g}x the comps' median ({area:,.0f} of {sqft:,.0f} sq ft)")
    arv = rate * area
    top = float(max(c["sold_price"] for c in used))
    if arv > top:
        arv = top
        caps.append("highest_comp_price")
    local_top = _local_ceiling(comps, used) if radius > COMP_NEAR_MILES else None
    if local_top is not None and arv > local_top:
        arv = local_top
        caps.append("local_market")
    if arv > ARV_ASK_CAP * ask:
        arv = ARV_ASK_CAP * ask
        caps.append("ask_multiple")
    arv = float(math.floor(arv / 500) * 500)
    method = RENOVATED_METHOD if kind == "renovated" else SOLD_METHOD
    label = "renovated resales, median" if kind == "renovated" else f"sales, {round(SOLD_PERCENTILE * 100)}th percentile"
    notes.append(f"{len(used)} {label} within {radius:g} mi: ${rate:,.0f} per sq ft x {area:,.0f} sq ft"
                 + (", held to the highest comp price" if "highest_comp_price" in caps else "")
                 + (f", held to the highest of the sales within {COMP_NEAR_MILES:g} mi" if "local_market" in caps else "")
                 + (f", held to {ARV_ASK_CAP:g}x the ask" if "ask_multiple" in caps else "") + f" = ${arv:,.0f}")
    out.update(arv=arv, method=method, radius=radius, rate=round(rate, 2),
               comps_used=[_public_comp(c) for c in sorted(used, key=lambda c: (c["distance_mi"], c["sold_date"]))])
    return out


class SoldComps:
    """The sold rows one refill values its candidates with. A ZIP is pulled at most ONCE per run (_fetch_sold: SOLD_DAYS, SOLD_PULL_LIMIT)
    and kept in the ledger's cache (state/lead_sourcing_cache.db, key SOLD_CACHE_KEY + ZIP, _slim_sold rows) for SOLD_CACHE_DAYS, so every
    candidate in that ZIP, this run and the next runs inside the window, is valued from that one pull. Before a pull: the refill's deadline,
    provider_blocked(), the per-run caps and robots.txt (_realtor_robots). A failed pull goes through _provider_failed() exactly as
    pull_listings' does: a ProviderBlocked stops the process and the pause is remembered, a 429 stops the process, and PROVIDER_FAIL_STOP
    failures in a row stop it too. Failures are counted by kind (`failed`, exception names only) and cut-short pulls in `incomplete`, so the
    refill's counts tell a broken provider from a thin market. A `dry` run reads the cache but never writes it (the ledger is this module's
    own file); an empty or incomplete answer is used for this run only.

    value(): a house's pool is its own ZIP's rows plus those of its market's other ZIPs already on hand (this run or the cache: no request);
    only when that leaves no comps value AND the house's own ZIP was read (pulled, even empty, or cached: a failed or skipped pull says
    nothing about the ZIP) are neighbouring ZIPs of the market pulled, nearest first: a ZIP where this run saw a listing within
    NEIGHBOR_MILES of the house (note_points), at most NEIGHBOR_ZIPS_PER_HOUSE for one house and NEIGHBOR_PULLS_PER_RUN in all. comps_arv's
    radius keeps only the sales within a mile."""

    def __init__(self, now: datetime, *, dry: bool = False, deadline: float | None = None,
                 markets: dict[str, dict[str, Any]] | None = None, pull_cap: int | None = None) -> None:
        self.now, self.dry, self.deadline, self.markets = _aware(now), dry, deadline, markets or {}
        # sold pulls this run may make: SOLD_PULLS_PER_RUN (read when the run starts), twice that overnight (refill passes pull_cap)
        self.pull_cap = SOLD_PULLS_PER_RUN if pull_cap is None else max(0, int(pull_cap))
        self.pulls = 0                                  # provider requests for sold rows this run (a failed one counts: it was asked)
        self.neighbor_pulls = 0                         # of those, a neighbouring ZIP pulled for a house its own ZIP left without a value
        self.cache_hits = 0                             # ZIPs served from the ledger's cache
        self.skipped: dict[str, int] = {}               # pulls not made, by reason (deadline, provider, robots, cap, neighbor_cap, ceiling)
        self.failed: dict[str, int] = {}                # pulls that returned nothing, by exception name (_exc_kind: never a message)
        self.incomplete = 0                             # pulls cut short after some pages (used this run, never cached)
        self.incomplete_kinds: dict[str, int] = {}      # ... by the failed page's exception name
        self._rows: dict[str, list[dict[str, Any]]] = {}
        self._looked: set[str] = set()                  # ZIPs whose cache row was read this run
        self._asked: set[str] = set()                   # ZIPs pulled this run (once each, whatever the answer)
        self._points: dict[str, list[tuple[float, float]]] = {}     # where this run's listings sit, by ZIP

    def note_points(self, cands: list[dict[str, Any]]) -> None:
        """Remember where this run's listings sit, by ZIP: the only way a neighbouring ZIP is known to be near a house."""
        for c in cands or []:
            lat, lon, z = _num(c.get("lat")), _num(c.get("lon")), _zip5(c.get("zip"))
            if lat is not None and lon is not None and len(z) == 5:
                self._points.setdefault(z, []).append((lat, lon))

    def _skip(self, neighbor: bool) -> str | None:
        if self.deadline is not None and time.monotonic() > self.deadline:
            return "deadline"
        if provider_blocked():
            return "provider"
        if self.pulls >= self.pull_cap:
            return "cap"
        if neighbor and self.neighbor_pulls >= NEIGHBOR_PULLS_PER_RUN:
            return "neighbor_cap"
        if not _calls_room(sold_pages_per_pull()):             # a pull starts only when all its pages fit under the refill's call ceiling
            return "ceiling"
        return None

    def rows(self, zip_code: Any, *, fetch: bool = True, neighbor: bool = False) -> list[dict[str, Any]]:
        """A ZIP's sold rows: this run's, else the cache's, else (`fetch`) its one pull this run; [] when they can't be had."""
        z = _zip5(zip_code)
        if len(z) != 5:
            return []
        if z in self._rows:
            return self._rows[z]
        if z not in self._looked:
            self._looked.add(z)
            hit = _cached(SOLD_CACHE_KEY + z, self.now, max_age_days=SOLD_CACHE_DAYS)
            rows = _slimmed(hit) if isinstance(hit, list) else []
            if rows:
                self._rows[z] = rows
                self.cache_hits += 1
                return rows
        if not fetch or z in self._asked:
            return []
        why = self._skip(neighbor)
        if why is None:
            ok, robots_why = _realtor_robots()
            if not ok:
                _stop_provider(f"robots: {robots_why}")
                why = "robots"
        if why:
            self.skipped[why] = self.skipped.get(why, 0) + 1
            if why in ("provider", "robots", "ceiling", "cap") and not self.dry:
                try:
                    from engine import listing_waterfall as lw
                    fb = _slimmed(lw.pull_fallback_sold_comps(z, now=self.now, dry=self.dry))
                    if fb:
                        self._rows[z] = fb
                        with contextlib.suppress(Exception):
                            from engine import lead_recovery_queue as lrq
                            lrq.notify_comps_available(z, now=self.now)
                        return fb
                except Exception:  # noqa: BLE001
                    pass
            return []
        self._asked.add(z)
        self.pulls += 1
        self.neighbor_pulls += int(neighbor)
        complete = True
        try:
            raw = _fetch_sold(z, SOLD_DAYS, SOLD_PULL_LIMIT)
        except SoldPullIncomplete as exc:                       # the pages that arrived value houses this run; the failed page counts
            raw, complete = exc.rows, False
            kind = _exc_kind(exc)
            self.incomplete += 1
            self.incomplete_kinds[kind] = self.incomplete_kinds.get(kind, 0) + 1
            _provider_cut_short(exc)
        except ProviderCallCeiling:                             # nothing was asked (the refill's call ceiling): a skip, never a failure
            self._asked.discard(z)
            self.pulls -= 1
            self.neighbor_pulls -= int(neighbor)
            self.skipped["ceiling"] = self.skipped.get("ceiling", 0) + 1
            if not self.dry:
                try:
                    from engine import listing_waterfall as lw
                    fb = _slimmed(lw.pull_fallback_sold_comps(z, now=self.now, dry=self.dry))
                    if fb:
                        self._rows[z] = fb
                        with contextlib.suppress(Exception):
                            from engine import lead_recovery_queue as lrq
                            lrq.notify_comps_available(z, now=self.now)
                        return fb
                except Exception:  # noqa: BLE001
                    pass
            return []
        except Exception as exc:                                # noqa: BLE001 - this ZIP's houses wait for the next run; a refusal, a 429
            kind = _exc_kind(exc)                               # or a failing streak stops every later request (_provider_failed)
            self.failed[kind] = self.failed.get(kind, 0) + 1
            _provider_failed(exc)
            if not self.dry:
                try:
                    from engine import listing_waterfall as lw
                    fb = _slimmed(lw.pull_fallback_sold_comps(z, now=self.now, dry=self.dry))
                    if fb:
                        self._rows[z] = fb
                        with contextlib.suppress(Exception):
                            from engine import lead_recovery_queue as lrq
                            lrq.notify_comps_available(z, now=self.now)
                        return fb
                except Exception:  # noqa: BLE001
                    pass
            return []
        else:
            _provider_answered()
        rows = _slimmed(raw)
        self._rows[z] = rows
        if rows and complete and not self.dry:
            with contextlib.suppress(sqlite3.Error, OSError):
                _store(SOLD_CACHE_KEY + z, rows, self.now)
        return rows

    def _neighbors(self, subject: dict[str, Any], zips: list[str]) -> list[str]:
        """The market's other ZIPs not on hand and not asked yet, where this run saw a listing within NEIGHBOR_MILES of the house, nearest first."""
        from core.geo import haversine_miles
        lat, lon = float(_num(subject.get("lat")) or 0), float(_num(subject.get("lon")) or 0)
        ranked: list[tuple[float, str]] = []
        for z in zips:
            pts = self._points.get(z) or []
            if z in self._rows or z in self._asked or not pts:
                continue
            near = min(haversine_miles(lat, lon, a, b) for a, b in pts)
            if near <= NEIGHBOR_MILES:
                ranked.append((near, z))
        return [z for _near, z in sorted(ranked)]

    def value(self, subject: dict[str, Any], market: Any, *, today: date) -> dict[str, Any]:
        """comps_arv for one house over its own ZIP's rows and the market's ZIPs on hand; neighbours pulled only when that leaves no value
        and the house's own ZIP was read (a failed or skipped own pull is no sign of a thin ZIP: no more requests for it)."""
        own = _zip5(subject.get("zip"))
        spec = self.markets.get(str(market or "")) or {}
        others = [z for z in dict.fromkeys(_zip5(x) for x in spec.get("zips") or []) if len(z) == 5 and z != own]
        pool = list(self.rows(own))
        for z in others:
            pool += self.rows(z, fetch=False)
        res = comps_arv(subject, pool, today=today)
        if res["arv"] is not None or _subject_problem(subject) or own not in self._rows:
            return res
        for z in self._neighbors(subject, others)[:NEIGHBOR_ZIPS_PER_HOUSE]:
            got = self.rows(z, neighbor=True)
            if not got:
                continue
            pool += got
            res = comps_arv(subject, pool, today=today)
            if res["arv"] is not None:
                res["notes"].append(f"a neighbouring ZIP of the market ({z}) was pulled: the house's own ZIP held too few comps")
                break
        return res


# =============================================================================================================================
# queue items
# =============================================================================================================================
def opener_boost(c: dict[str, Any]) -> int:
    """The sender ranks by `boost` first; this mirrors the sniper's scale: a price cut 40 (its DROP10), a stale listing 30 (its STALE),
    +5 at 90+ days, +10 for distress words in the listing, +5 for 2-4 units."""
    base = 40 if c.get("price_cut") else 30
    if int(_num(c.get("dom")) or 0) >= 90:
        base += 5
    if c.get("distress"):
        base += 10
    if int(_num(c.get("units")) or 1) >= 2:
        base += 5
    return base


_DENSITY: dict[str, int] | None = None          # verified cash buyers per ZIP: computed once per process (buyer_density)
_REPEAT_ROWS: list[dict[str, Any]] | None = None


def _repeat_buyer_rows(*, refresh: bool = False) -> list[dict[str, Any]]:
    """engine.buyer_sourcing.discover_repeat_buyers(dry=True): its cache and local files only (no request, no write); [] on any trouble."""
    global _REPEAT_ROWS
    if _REPEAT_ROWS is None or refresh:
        try:
            from engine import buyer_sourcing as bs
            rows = bs.discover_repeat_buyers(dry=True)
        except Exception:                                       # noqa: BLE001 - the buyers component just counts fewer buyers
            rows = []
        _REPEAT_ROWS = [r for r in rows or [] if isinstance(r, dict)] if isinstance(rows, list) else []
    return _REPEAT_ROWS


def buyer_density(*, refresh: bool = False) -> dict[str, int]:
    """{ZIP: verified cash buyers covering it}: engine.close_probability.buyer_density_by_zip over the buyer registry, the partner queue and
    the repeat company buyers engine.buyer_sourcing already holds (dry: cache only). Computed once per process and reused (`refresh`
    recomputes: the refill does, once per run); {} when it can't be computed. Counts only, never a name."""
    global _DENSITY
    if _DENSITY is not None and not refresh:
        return _DENSITY
    try:
        from engine import close_probability as cp
        dens = cp.buyer_density_by_zip(extra=_repeat_buyer_rows(refresh=refresh))
    except Exception:                                           # noqa: BLE001
        dens = {}
    _DENSITY = {str(k): int(v) for k, v in dens.items() if isinstance(v, int) and not isinstance(v, bool)} if isinstance(dens, dict) else {}
    return _DENSITY


def reset_buyer_density() -> None:
    """Forget the process's buyer density (tests; reset_run_state keeps it: it is meant to be computed once per process)."""
    global _DENSITY, _REPEAT_ROWS
    _DENSITY = None
    _REPEAT_ROWS = None


def _raw_policy() -> dict[str, Any]:
    """engine.quant_pricing.pilot_policy() as the file states it (the ranker reads its `ranker:` and markets' tiers), {} when unreadable."""
    try:
        from engine import quant_pricing as qp
        pol = qp.pilot_policy()
    except Exception:                                           # noqa: BLE001
        return {}
    return pol if isinstance(pol, dict) else {}


def close_score(c: dict[str, Any], *, density: dict[str, int] | None, now: datetime | None = None,
                policy: dict[str, Any] | None = None) -> dict[str, Any] | None:
    """engine.close_probability.score for an item or a candidate (one with no source is scored as a refill item), with the RAW pilot
    policy; None when the ranker can't load or fails (the caller keeps opener_boost)."""
    try:
        from engine import close_probability as cp
        probe = c if c.get("source") else {**c, "source": SOURCE}
        res = cp.score(probe, buyer_density=density, policy=_raw_policy() if policy is None else policy, now=_aware(now) if now else None)
    except Exception:                                           # noqa: BLE001 - a ranking problem never stops an item
        return None
    return res if isinstance(res, dict) and isinstance(res.get("score"), int) else None


def _market_tier(c: dict[str, Any]) -> int | None:
    """The tier of the market a candidate is in (engine.quant_pricing.pilot_market_for, else this module's own market table)."""
    try:
        from engine import quant_pricing as qp
        tier = qp.pilot_market_for(zip_code=c.get("zip"), city=c.get("city"), state=c.get("state"), market=c.get("market")).get("tier")
        if isinstance(tier, int) and not isinstance(tier, bool):
            return tier
    except Exception:                                           # noqa: BLE001
        pass
    m = policy()["markets"].get(_market_key(c.get("market")))
    return int(m["tier"]) if isinstance(m, dict) and isinstance(m.get("tier"), int) else None


# What engine.close_probability.facts reads that a candidate carries and an item would otherwise drop (the listing's evidence and the
# underwriting already ride along): days on market, the cut, the original price, units, living area, the listing's type and distress words.
RANK_INPUTS = ("dom", "price_cut", "original_list_price", "units", "sqft", "property_type", "distress")


def _timezone_for(state: str, city: str) -> str:
    na = _na()
    if state in na.CENTRAL or (state == "IN" and city.strip().lower() in na.IN_CENTRAL_CITIES):
        return "America/Chicago"
    return "America/New_York"


def build_deal_item(c: dict[str, Any], *, source: str, id_prefix: str, now: datetime, public_data: dict[str, Any] | None = None,
                    underwriting: dict[str, Any] | None = None, buyer_density: dict[str, int] | None = None) -> dict[str, Any]:
    """A Track-2 queue item in the sender's schema: a never-reused id "<prefix>-<YYYYMMDD>-<ST>-<ZIP>-<slug>", lower-case `to`, a
    non-empty street that is also the subject, the Touch-1 body, state / city / zip / county_fips, a numeric ask, and the gate's
    evidence (audit.office / broker / raw) ONLY from the listing record itself; no brokerage or REO verdict is ever written here,
    the sender computes those. `email_verdict` is the verifier's verdict as given (so "SAFE_TO_EMAIL" only when the address was
    verified so, and any other verdict makes the sender hold the item). `public_data` and `underwriting` ride along as keys the
    sender never reads; so do a found address's provenance (email_source, email_evidence_url, email_found_at) and the ranker's inputs
    (RANK_INPUTS, market_key, market_tier).

    The sender writes to the highest `boost` first: boost = close_score = engine.close_probability.score(item)["score"] (0-100, with
    its reason lines in close_reasons), over `buyer_density` ({ZIP: verified cash buyers}; None = this process's buyer_density(), computed
    once). When the ranker can't load or fails, boost is opener_boost (the sniper-scaled 30-60) and no close_score is written."""
    na, hc = _na(), _hc()
    state = str(c.get("state") or "").strip().upper()
    zip5 = re.sub(r"\D", "", str(c.get("zip") or ""))[:5]
    raw_street = str(c.get("street") or "").strip()
    street = hc.street(raw_street) or raw_street
    if not street or not re.search(r"[A-Za-z]", street):
        raise ValueError("a deal item needs a street")
    city = str(c.get("city") or "").strip()
    when = _aware(now).astimezone(ET)
    slug = re.sub(r"[^a-z0-9]+", "-", street.lower()).strip("-")[:28]
    item: dict[str, Any] = {
        "id": f"{id_prefix}-{when:%Y%m%d}-{state}-{zip5}-{slug}", "tier": "F", "state": state, "city": city, "zip": zip5,
        "street": street, "address": f"{street}, {city}, {state} {zip5}".strip(),
        "to": str(c.get("agent_email") or c.get("to") or "").strip().lower(), "agent_name": str(c.get("agent_name") or "").strip(),
        "subject": street, "body": touch1_listing_body({**c, "street": street, "state": state, "city": city, "zip": zip5}),
        "status": "queued", "kind": "cold_opener", "source": source, "market": str(c.get("market_label") or c.get("market") or city),
        "timezone": _timezone_for(state, city), "boost": opener_boost(c), "added": na.utc_iso(_aware(now)),
        "freshness_checked": na.utc_iso(_aware(now)), "freshness_hold": False,
    }
    if c.get("county_fips"):
        item["county_fips"] = str(c["county_fips"])
    if c.get("county"):
        item["county"] = str(c["county"])
    ask = _num(c.get("ask"))
    if ask:
        item["ask"] = int(ask) if float(ask).is_integer() else ask
    if c.get("email_verdict"):                                  # the verifier's own verdict, never one made up here: SAFE_TO_EMAIL only when
        item["email_verdict"] = str(c["email_verdict"])         # it verified so, and any other verdict makes the sender hold the item
    if c.get("agent_phone"):
        item["phone"] = str(c["agent_phone"])
    if c.get("property_class"):
        item["property_class"] = str(c["property_class"])
    audit: dict[str, Any] = {}
    office = c.get("office")
    if isinstance(office, dict) and (office.get("name") or office.get("email")):
        audit["office"] = {"name": str(office.get("name") or ""), "email": str(office.get("email") or "").lower()}
    broker = c.get("broker")
    if isinstance(broker, dict) and broker.get("name"):
        audit["broker"] = {"name": str(broker["name"])}
    raw = c.get("raw")
    if isinstance(raw, dict) and any(raw.get(k) for k in ("details", "tags", "flags")) or (isinstance(raw, dict) and (raw.get("description") or {}).get("text")):
        audit["raw"] = {"details": raw.get("details") or [], "tags": raw.get("tags") or [], "flags": raw.get("flags") or {},
                        "description": {"text": (raw.get("description") or {}).get("text")}}
    if audit:
        item["audit"] = audit
    for k in ("listing_id", "url", "dom", "price_cut", "description"):
        if c.get(k):
            item[k] = c[k]
    if underwriting:
        item["underwriting"] = underwriting
        bm = _num(underwriting.get("buyer_max"))
        if bm and bm > 0:
            item["cash_buyer_max"] = bm
        arv, rehab = _num(underwriting.get("arv")), _num(underwriting.get("rehab"))
        if arv and rehab is not None:
            item["check70"] = round(0.70 * arv - rehab, 2)
    if public_data:
        item["public_data"] = public_data
    for k in ("email_source", "email_evidence_url", "email_found_at"):          # where a found address came from (never a key or a message)
        if c.get(k):
            item[k] = str(c[k])
    _rank_inputs(item, c)
    scored = close_score(item, density=buyer_density if buyer_density is not None else buyer_density_cached(), now=now)
    if scored is not None:
        item.update(boost=int(scored["boost"]), close_score=int(scored["score"]), close_reasons=list(scored.get("reasons") or []))
    return na.finish_item(item)


def buyer_density_cached() -> dict[str, int]:
    """This process's buyer density (computed on first use, then reused): build_deal_item's default."""
    return buyer_density(refresh=False)


def _rank_inputs(item: dict[str, Any], c: dict[str, Any]) -> None:
    """Copy onto the item what engine.close_probability.facts reads and the item would otherwise lose (RANK_INPUTS), plus the market key
    and tier. Numbers stay numbers; the distress words stay a short list of strings."""
    dom = _num(c.get("dom", c.get("days_on_market")))
    if dom is not None and dom >= 0:
        item["dom"] = int(dom)
    if isinstance(c.get("price_cut"), bool):
        item["price_cut"] = c["price_cut"]
    orig = _num(c.get("original_list_price"))
    if orig and orig > 0:
        item["original_list_price"] = int(orig) if float(orig).is_integer() else orig
    units = _num(c.get("units"))
    if units and units >= 1 and float(units).is_integer():
        item["units"] = int(units)
    sqft = _num(c.get("sqft"))
    if sqft and sqft > 0:
        item["sqft"] = int(sqft) if float(sqft).is_integer() else sqft
    if c.get("property_type"):
        item["property_type"] = str(c["property_type"])
    words = c.get("distress")
    if isinstance(words, (list, tuple)):
        kept = [" ".join(str(w).split())[:60] for w in words if str(w or "").strip()][:12]
        if kept:
            item["distress"] = kept
    key = _market_key(c.get("market"))
    if key:
        item["market_key"] = key
    tier = _market_tier(c)
    if tier is not None:
        item["market_tier"] = tier


def build_partner_item(b: dict[str, Any], *, source: str, now: datetime) -> dict[str, Any]:
    """A Track-1 partner item: id "P-<slug of the e-mail>", the buy-box subject and body, kind cash_buyer, track partner, a NUMERIC
    priority (the sender's float() would drop the whole partner track on a string)."""
    na = _na()
    to = str(b.get("to") or b.get("email") or "").strip().lower()
    if "@" not in to:
        raise ValueError("a partner item needs an e-mail address")
    state = str(b.get("state") or "").strip().upper()
    market = str(b.get("market") or "").strip()
    priority = _num(b.get("priority"))
    item: dict[str, Any] = {
        "id": f"P-{na._slug(to)}", "to": to, "subject": f"Your buy box in {market}?" if market else "Your buy box?",
        "body": buy_box_teaser(b) if state in TEASER_STATES else touch1_partner_body(b), "state": state, "market": market, "company": str(b.get("company") or "").strip(),
        "contact_name": str(b.get("contact_name") or "").strip(), "kind": "cash_buyer", "track": "partner",
        "priority": int(priority) if priority is not None and float(priority).is_integer() else (priority if priority is not None else 100),
        "status": "queued", "source": source, "added": _aware(now).astimezone(ET).strftime("%Y-%m-%d"),
    }
    if b.get("email_verdict"):
        item["email_verdict"] = str(b["email_verdict"])
    for k in ("phone", "timezone", "property_class"):
        if b.get(k):
            item[k] = str(b[k])
    return item


# =============================================================================================================================
# the sender's own per-item gate, shaped like its loader
# =============================================================================================================================
def _hold_lists() -> dict[str, list[str]]:
    na = _na()
    q = na.read_json(na.QUEUE_PATH, {}) or {}
    q = q if isinstance(q, dict) else {}
    p = na.partner_file()
    return {"deal_hold": list(q.get("hold") or []), "deal_skip": list(q.get("skip") or []),
            "partner_hold": list(p.get("hold") or []), "partner_skip": list(p.get("skip") or [])}


def _is_partner(track: str) -> bool:
    return str(track or "").strip().lower() in ("partner", "partners")


def _shape(item: dict[str, Any], partner: bool, lists: dict[str, list[str]]) -> tuple[dict[str, Any], bool]:
    """(the item as the loader would hand it to refusal(), whether the loader's skip list drops it)."""
    na = _na()
    if partner:
        it = dict(item)
        to = str(it.get("to") or "").strip().lower()
        it["to"] = to
        it["id"] = str(it.get("id") or f"P-{na._slug(to)}")
        it["track"] = "partner"
        it["street"] = str(it.get("name") or it.get("company") or to)
        it.setdefault("agent_name", it.get("contact_name"))
        it["street_key"] = f"partner-{na._slug(it['id'])}"
        it["state"] = str(it.get("state") or "").upper()
        it["clears_70_rule"], it["fee_at_ask"] = False, None
        it["held"] = na._matches(it, lists["partner_hold"] + lists["deal_hold"])
        return it, na._matches(it, lists["partner_skip"])
    it = na.finish_item(dict(item))
    it["to"] = str(it.get("to") or "").strip().lower()
    it["held"] = na._matches(it, lists["deal_hold"])
    return it, na._matches(it, lists["deal_skip"])


def _sent_cache_path() -> Path:
    return state_dir() / "sent_index_cache.json"


def _save_sent_cache(by_acct: dict[str, Any]) -> None:
    payload: dict[str, Any] = {}
    for acct_id, ix in by_acct.items():
        payload[acct_id] = {
            "to": sorted(ix.to),
            "subjects": list(ix.subjects),
            "latest": ix.latest.isoformat() if ix.latest else None,
            "ids": sorted(ix.ids),
            "count_24h_external": int(ix.count_24h_external),
            "subject_mids": [list(pair) for pair in (ix.subject_mids or [])],
        }
    with contextlib.suppress(OSError, TypeError, ValueError):
        _write_private_json(_sent_cache_path(), payload)


def _cached_sent_index(na: Any, acct_id: str, st: dict[str, Any]) -> Any | None:
    raw = _read_private_json(_sent_cache_path(), {})
    entry = raw.get(acct_id) if isinstance(raw, dict) else None
    if not isinstance(entry, dict):
        return None
    ix = na.SentIndex()
    ix.to = {str(a).lower() for a in (entry.get("to") or []) if a}
    ix.subjects = [str(s) for s in (entry.get("subjects") or [])]
    ix.ids = {str(m) for m in (entry.get("ids") or []) if m}
    ix.count_24h_external = int(entry.get("count_24h_external") or 0)
    ix.subject_mids = [(str(p[0]), str(p[1])) for p in (entry.get("subject_mids") or []) if isinstance(p, (list, tuple)) and len(p) >= 2]
    if entry.get("latest"):
        ix.latest = na.parse_iso(entry["latest"])
    # Merge any newer sends from national_send_state.json for this mailbox
    for r in st.get("sends") or []:
        if na.rec_account(r) == acct_id and str(r.get("status") or "") != "sending":
            if r.get("to"):
                ix.to.add(str(r["to"]).lower())
            if r.get("subject"):
                ix.subjects.append(na.normalize_street(str(r["subject"])))
            if r.get("message_id"):
                ix.ids.add(str(r["message_id"]))
    return ix


def _context(live: bool) -> Any:
    """The sender's Context: offline (no Gmail, no DNS), or with every mailbox's Sent index and live DNS.
    Retries transient IMAP timeouts per mailbox and falls back to cached Sent history for an individual
    transient mailbox failure instead of aborting the entire 10-market refill. Raises SentUnreadable only
    when no mailbox Sent index could be read or recovered."""
    na = _na()
    st = na.load_state()
    if not live:
        return na.Context.build(st, na.SentIndex(), check_dns=False)
    accounts = list(na.load_accounts())
    live_indexes: dict[str, Any] = {}
    fallback_indexes: list[Any] = []
    for a in accounts:
        last_exc: Exception | None = None
        for attempt in range(3):
            try:
                live_indexes[a.id] = na.sent_index_for(a, na.now_et())
                last_exc = None
                break
            except Exception as exc:                                # noqa: BLE001
                last_exc = exc
                if attempt < 2 and type(exc).__name__ in ("TimeoutError", "OSError", "ConnectionError", "IMAP4Error", "abort"):
                    time.sleep(0.5 * (attempt + 1))
                    continue
                break
        if last_exc is not None:
            cached = _cached_sent_index(na, a.id, st)
            if cached is not None:
                fallback_indexes.append(cached)
    if not live_indexes and not fallback_indexes:
        raise SentUnreadable("all_mailboxes_unreadable")
    if live_indexes:
        _save_sent_cache(live_indexes)
    merged = na.merge_sent([*live_indexes.values(), *fallback_indexes])
    return na.Context.build(st, merged, check_dns=True)


def _check(items: list[dict[str, Any]], partner: bool, ctx: Any, when: datetime, lists: dict[str, list[str]]) -> list[tuple[dict[str, Any], tuple[str, str] | None]]:
    na = _na()
    out: list[tuple[dict[str, Any], tuple[str, str] | None]] = []
    for raw in items:
        it, skipped = _shape(raw, partner, lists)
        out.append((it, ("permanent", "on the queue's skip list (the loader drops it)") if skipped else na.refusal(it, ctx, when)))
    return out


def check_items(items: list[dict[str, Any]], *, track: str, live: bool = False) -> list[tuple[dict[str, Any], tuple[str, str] | None]]:
    """[(item shaped like the sender's loader, refusal)] for each item: na.refusal(item, ctx, na.now_et()), with an offline context
    (live False) or every mailbox's Gmail Sent and live DNS (live True; Sent unreadable raises SentUnreadable). None = it passes
    every per-item rule; ("hold", reason) = later; ("permanent", reason) = never."""
    na = _na()
    return _check(list(items), _is_partner(track), _context(live), na.now_et(), _hold_lists())


def eligible_refusal(why: tuple[str, str] | None) -> bool:
    """Eligible = no refusal, or a hold whose only reason is the time of day or a DNS retry."""
    return why is None or (why[0] == "hold" and bool(_SOFT_HOLD.search(str(why[1]))))


def gated_refusal(item: dict[str, Any], ctx: Any, now: datetime) -> tuple[str, str] | None:
    """na.refusal(), plus the pre-send gate when refusal() stopped at the time-of-day hold. refusal() returns that hold BEFORE its gate
    (role inbox, MX, current brokerage, REO) runs, so before the morning window opens (the refill hook runs evenings, nights and Sundays)
    the hold alone says nothing about the gate. Here the gate runs the way refusal() runs it (the same call, its own 30-second time box):
    a failing gate's refusal wins; a passing gate leaves the time-of-day hold, which is eligible ("later today"). The research-pack
    importer (scripts/import_research_pack.gate_after_time_hold) does the same."""
    na = _na()
    why = na.refusal(item, ctx, now)
    if why is None or why[0] != "hold" or not _TIME_HOLD.search(str(why[1])):
        return why
    from engine import presend_gate as pg
    gate = (pg.partner_gate(item, live=ctx.check_dns) if item.get("track") == "partner"
            else pg.deal_gate(item, live=ctx.check_dns, require_verified=na.GATE_REQUIRE_VERIFIED))
    return why if gate.ok else (("hold" if gate.hold else "permanent"), gate.text())


# A permanent refusal about the ADDRESS (every listing of that agent would meet it) rather than about one listing (its state, its copy,
# its REO or brokerage evidence): na.refusal()'s own wording, cold_guard.risky_address's and the pre-send gate's kinds.
_ADDRESS_REFUSAL = re.compile(r"do-not-contact|already bounced|already written to|retired brokerage domain|relay / strict-filter|"
                              r"role or machine address|\[(?:role_inbox|dead_mx|stale_brokerage)\]")
# A stale-brokerage verdict whose live site check never READ the agent's site (engine.presend_gate.verify_site's wording for a fetch
# error or an empty page): a network blip or a slow site, not a verdict about the address. Retried on the next run, never quarantined.
_SITE_UNREAD = re.compile(r"\[stale_brokerage\].*\bsite (?:unreadable|empty / unreadable)\b")


# The pre-send gate's "no evidence on record" refusals (engine.presend_gate.deal_gate with require_verified): a listing whose record could
# not be read this run (listing_lookup "error") is held back for the next run on these, never quarantined.
_MISSING_EVIDENCE = re.compile(r"\[unverified_(?:brokerage|reo)\]")


def site_unverified(reason: str) -> bool:
    """Is this refusal a stale-brokerage verdict reached only because the agent's own site could not be read?"""
    return bool(_SITE_UNREAD.search(str(reason or "")))


def refusal_scope(reason: str) -> str:
    """"address" when a permanent refusal concerns the recipient (the refill then skips that address for good), else "listing". A
    brokerage check whose site could not be read is "listing" at most (site_unverified: the refill retries it instead)."""
    if site_unverified(reason):
        return "listing"
    return "address" if _ADDRESS_REFUSAL.search(str(reason or "")) else "listing"


# =============================================================================================================================
# writing the queues and this module's own lists
# =============================================================================================================================
_REQUIRED_DEAL = ("id", "to", "street", "subject", "body", "state")


def _company_key(name: Any) -> str:
    return re.sub(r"[^a-z0-9]+", "", str(name or "").lower())


def append_items(items: list[dict[str, Any]], *, queue: str, hold: bool = False) -> dict[str, Any]:
    """Append to the live queue under the sender's own queue lock, re-reading the file inside it and writing it atomically.
    Deals (the sniper's stage_into_queue pattern): never twice by id, recipient or normalized street, never a bare list, every other
    top-level key kept. Partners (queue_ops.op_append semantics): object form (a bare list becomes one), never twice by id, recipient or
    company. A file of any other shape (or whose "items" is not a list) raises QueueShapeError and nothing is written.
    `hold` adds the new ids to that file's hold list. -> {"added", "skipped_dupes", "added_ids", "skipped_ids"}."""
    na = _na()
    partner = _is_partner(queue)
    if not partner and str(queue).strip().lower() not in ("deal", "deals"):
        raise ValueError("queue must be 'deals' or 'partners'")
    need = ("id", "to") if partner else _REQUIRED_DEAL
    bad = [i for i in items if not isinstance(i, dict) or any(not str(i.get(k) or "").strip() for k in need)]
    if bad:
        raise ValueError(f"{len(bad)} item(s) lack one of: {', '.join(need)}")
    if any(str(i["id"]).upper().startswith("T2-") for i in items):
        raise ValueError("T2- ids are the sender's own Touch-2 records")
    added: list[dict[str, Any]] = []
    skipped: list[str] = []
    with na.file_lock("queue"):
        if partner:
            path = na.PARTNER_QUEUE_PATH
            raw_doc = na.read_json(path, {})                    # the file as it is: partner_file() would turn a damaged "items" into []
            raw_doc = {} if raw_doc is None else raw_doc
            if isinstance(raw_doc, list):
                doc = {"items": raw_doc, "skip": [], "hold": []}    # the bare-list form the sender also reads (na.partner_file)
            elif isinstance(raw_doc, dict):
                if raw_doc.get("items") is not None and not isinstance(raw_doc.get("items"), list):
                    raise QueueShapeError("the partner queue's items are not a list: nothing written")
                doc = {**raw_doc, "items": raw_doc.get("items") or []}
            else:
                raise QueueShapeError("the partner queue file is neither a list nor an object: nothing written")
        else:
            path = na.QUEUE_PATH
            doc = na.read_json(path, {})
            doc = {} if doc is None else doc
            if not isinstance(doc, dict):
                raise QueueShapeError("the deal queue file is not an object: nothing written")
        current = doc.get("items") or []
        if not isinstance(current, list):
            raise QueueShapeError("the queue's items are not a list: nothing written")
        have_ids = {str(i.get("id")) for i in current if isinstance(i, dict)}
        have_to = {str(i.get("to") or "").strip().lower() for i in current if isinstance(i, dict)} - {""}
        have_st = set() if partner else {na.normalize_street(i.get("street")) for i in current if isinstance(i, dict)} - {""}
        have_co = {_company_key(i.get("company")) for i in current if isinstance(i, dict)} - {""} if partner else set()
        for raw in items:
            it = dict(raw)
            it["to"] = str(it["to"]).strip().lower()
            ident = str(it["id"])
            st_key = "" if partner else na.normalize_street(it.get("street"))
            co = _company_key(it.get("company")) if partner else ""
            if ident in have_ids or it["to"] in have_to or (st_key and st_key in have_st) or (co and co in have_co):
                skipped.append(ident)
                continue
            if not partner:
                it = na.finish_item(it)
                it.pop("held", None)
            added.append(it)
            have_ids.add(ident)
            have_to.add(it["to"])
            if st_key:
                have_st.add(st_key)
            if co:
                have_co.add(co)
        if added:
            doc["items"] = list(current) + added
            if hold:
                doc["hold"] = list(dict.fromkeys(list(doc.get("hold") or []) + [str(i["id"]) for i in added]))
            na.atomic_write_json(path, doc)
    return {"added": len(added), "skipped_dupes": len(skipped), "added_ids": [str(i["id"]) for i in added], "skipped_ids": skipped}


def _stop_lists() -> tuple[set[str], set[str]]:
    """(e-mail / @domain stop entries, stopped phones as ten digits) from the sender's state and the hand-kept stop list."""
    na = _na()
    st = na.load_state()
    emails = {str(e).strip().lower() for e in st.get("do_not_contact") or []} | na.load_dnc()
    phones = {p for p in (na.gv.norm_phone(x) for x in (st.get("do_not_contact_phones") or [])) if p}
    return emails, phones


SMS_QUEUE_FLOOR = 500
SMS_QUEUE_TARGET = 1200
SMS_BARRED_STATES = frozenset("AR CT DE IA IL KY MO NE NJ OK OR PA SC VA WA".split())


SMS_MARKET_STATES = {
    "detroit": "MI", "indianapolis": "IN", "indy": "IN", "fort wayne": "IN",
    "columbus": "OH", "cincinnati": "OH", "cleveland": "OH", "memphis": "TN",
    "birmingham": "AL", "houston": "TX", "san antonio": "TX",
}


def sms_state(row):
    stated = str(row.get("state") or "").strip().upper()
    if not stated:
        match = re.search(r",\s*([A-Z]{2})(?:\s+\d{5})?\s*$", str(row.get("market") or ""))
        stated = match[1] if match else SMS_MARKET_STATES.get(str(row.get("market") or "").casefold().strip(), "")
    if stated not in SMS_BARRED_STATES and (_sms_zone(stated)):
        return stated
    return ""


def _sms_zone(state):
    from engine.outreach_policy import zone_for
    return zone_for({"state": state})


TOLL_FREE_NPAS = frozenset({"800", "833", "844", "855", "866", "877", "888"})


def sms_toll_free(phone):
    digits = re.sub(r"\D", "", str(phone or ""))
    return len(digits) in (10, 11) and digits[-10:-7] in TOLL_FREE_NPAS


def refill_sms_pool(now, *, force=False, listings=(), buyers=None):
    """Materialize a phone/deal queue from the listing desk and the verified registry."""
    from engine import anthropic_dispo_brain, deal_ledger, outreach_policy, sms_copy, sms_transport

    na = _na()
    book = sms_transport.ledger()
    contacts = book.program_contacts()
    dnc_emails, dnc_phones = _stop_lists()
    raw_queue = na.read_json(na.QUEUE_PATH, {}) or {}
    deals = deal_ledger.doc()["deals"]
    legacy = sms_queue_rows(kind="listing", pending_only=False)
    candidates = []
    for row in (*legacy, *(raw_queue.get("items") or ()), *deals.values(), *listings):
        if row.get("pool") or row.get("hand_send") or row.get("status") in {"stopped", "upgraded", "quarantined", "hold"}:
            continue
        if row.get("stage") in {"DEAD", "ASSIGNED_CLOSED", "UNDER_CONTRACT"} or row.get("freshness_hold"):
            continue
        state = sms_state(row)
        phone = deal_ledger.digits(row.get("agent_phone") or row.get("phone"))
        street = sms_copy.street(row.get("street"))
        if not (phone and street and state and row.get("agent_name") and outreach_policy.seller_allowed(state, now)) or sms_toll_free(phone):
            continue
        raw = (row.get("audit") or {}).get("raw") or {}
        detail = raw.get("description") or {}
        description = row.get("description") or (detail.get("text") if isinstance(detail, dict) else "")
        candidate = {**row, "kind": "listing", "state": state, "phone": phone, "street": street,
                     "description": description, "deal_id": deal_ledger.identifier(street, state),
                     "email": row.get("agent_email") or row.get("email") or row.get("to")}
        candidate["sms_only"] = bool(row.get("sms_only") or row.get("kind") == "listing" or not candidate["email"])
        candidates.append(candidate)
    for row in anthropic_dispo_brain.registry() if buyers is None else buyers:
        state = sms_state(row)
        phone = deal_ledger.digits(row.get("phone"))
        if state and phone and not sms_toll_free(phone) and sms_copy.buyer_market(row):
            kind = "partner" if re.search(r"partner|\bjv\b", str(row.get("role") or ""), re.I) else "buyer"
            candidates.append({**row, "kind": kind, "state": state, "phone": phone,
                               "deal_id": str(row.get("deal_id") or "registry")})
    candidates = sorted(candidates, key=lambda r: (
        r["phone"] not in contacts, not r.get("sms_only"),
        not bool(sms_copy.listing_hooks(r)), -(_num(r.get("close_score") or r.get("boost")) or 0),
    ))
    counts = {"added": 0, "pending": 0, "eligible": 0, "floor": SMS_QUEUE_FLOOR, "target": SMS_QUEUE_TARGET}
    with _state_lock():
        doc = _read_private_json(sms_queue_path(), {"rows": []}, set_aside=True)
        rows = doc.setdefault("rows", [])
        pool = [r for r in rows if r.get("pool")]
        existing = {(r["phone10"], r["deal_id"]) for r in pool}
        existing |= {(r.get("phone10"), r.get("deal_id")) for r in rows if r.get("hand_send")}   # v5.6: held back by the DNC scrub
        suppressed = book.suppressed_phones()
        pending = [r for r in pool if not r.get("status") and not sms_toll_free(r["phone"]) and not _sms_row_stopped(r, dnc_emails, dnc_phones)
                   and r["phone"] not in suppressed and deals.get(r["deal_id"], {}).get("stage")
                   not in sms_transport.INACTIVE_STAGES]
        counts["pending"] = len(pending)
        counts["eligible"] = sum(r["phone"] in contacts for r in pending)
        if not force and min(counts["pending"], counts["eligible"]) >= SMS_QUEUE_FLOOR:
            return counts
        staged = []
        for candidate in candidates:
            phone = candidate["phone"]
            authorized = phone in contacts
            key = (phone[-10:], candidate["deal_id"])
            if (key in existing or phone in suppressed or _sms_row_stopped(candidate, dnc_emails, dnc_phones)
                    or counts["pending"] >= SMS_QUEUE_TARGET and (not authorized or counts["eligible"] >= SMS_QUEUE_TARGET)):
                continue
            # Save only the fields used to dispatch and match this lead, avoiding copies of vendor payloads.
            fields = ("phone", "kind", "deal_id", "street", "city", "state", "zip", "market", "email", "agent_name",
                      "first_name", "name", "company", "description", "price_cut", "price_drop", "dom", "ask",
                      "box", "allowed_zips", "zips", "listing_id", "url", "sms_only", "timezone", "beds",
                      "sqft", "rehab", "underwriting", "facts", "assignment_target")
            row = {k: candidate[k] for k in fields if candidate.get(k) is not None}
            row.update(phone10=key[0], pool=True, added=now.isoformat(), id=sms_transport.pool_id(phone, key[1]))
            if not sms_copy.compose(row, limit=130):
                continue
            if counts["pending"] >= SMS_QUEUE_TARGET:
                evict = next((r for r in reversed(pending) if r["phone"] not in contacts), None)
                if evict is None:
                    continue
                pending.remove(evict)
                rows.remove(evict)
                counts["pending"] -= 1
            staged.append(row)
            pending.append(row)
            existing.add(key)
            counts["added"] += 1
            counts["pending"] += 1
            counts["eligible"] += int(authorized)
        if staged:
            rows.extend(staged)
            _write_private_json(sms_queue_path(), doc)
    return counts


def discover_sms_listings(now):
    """Check one priority market per orchestrator round using the shared listing cache and rate limits."""
    markets = ("detroit", "indianapolis", "fort_wayne", "columbus", "cincinnati",
               "cleveland", "memphis", "birmingham", "houston", "san_antonio")
    index = int(now.timestamp() // 600) % len(markets)
    market = markets[index]
    rows = pull_listings(market, limit=80, deadline=time.monotonic() + 40, use_cache=True, store=True)
    return market, [row for row in rows if row.get("agent_phone")]


def sms_queue_add(rows: list[dict[str, Any]]) -> dict[str, int]:
    """Add rows to state/sms_copy_paste_queue.json {"rows": [...]} for the operator to text by hand: never twice for one phone and
    street, never a phone on the stop list (do_not_contact_phones) and never a row whose e-mail is on it. Atomic, mode 600.
    Nobody gets both a text and an e-mail: a phone a found address moved to e-mail (found_address_phones: the deal queue's upgraded items,
    the importer's waterfall included) gets no new text ("skipped_emailed", a key present only when it is not 0)."""
    na = _na()
    emails, phones = _stop_lists()
    emailed = found_address_phones()
    counts = {"added": 0, "skipped_stop": 0, "skipped_dupes": 0, "skipped_invalid": 0}
    with _state_lock():
        doc = _read_private_json(sms_queue_path(), {"rows": []}, set_aside=True)
        existing = doc.setdefault("rows", [])
        keys = {(str(r.get("phone10") or ""), na.normalize_street(r.get("street")))
                for r in existing if isinstance(r, dict) and not r.get("pool")}
        changed = False
        for raw in rows:
            if not isinstance(raw, dict):
                counts["skipped_invalid"] += 1
                continue
            p10 = na.gv.norm_phone(raw.get("phone"))
            if not p10 or sms_toll_free(p10):
                counts["skipped_invalid"] += 1
                continue
            email = str(raw.get("email") or "").strip().lower()
            if p10 in phones or (email and na.dnc_hit(email, emails)):
                counts["skipped_stop"] += 1
                continue
            if p10 in emailed:
                counts["skipped_emailed"] = counts.get("skipped_emailed", 0) + 1
                continue
            key = (p10, na.normalize_street(raw.get("street")))
            if key in keys:
                counts["skipped_dupes"] += 1
                continue
            keys.add(key)
            existing.append({**raw, "phone10": p10, "added": raw.get("added") or na.utc_iso()})
            counts["added"] += 1
            changed = True
        if changed:
            _write_private_json(sms_queue_path(), doc)
    return counts


def quarantine_add(rows: list[dict[str, Any]]) -> dict[str, int]:
    """Add rows to state/quarantine.json {"rows": [...]} with their reasons (an invalid address, a permanent refusal): checked once,
    never again by the refill. One row per recipient and street. Atomic, mode 600."""
    na = _na()
    counts = {"added": 0, "skipped_dupes": 0}
    with _state_lock():
        doc = _read_private_json(quarantine_path(), {"rows": []}, set_aside=True)
        existing = doc.setdefault("rows", [])
        keys = {(str(r.get("to") or "").lower(), na.normalize_street(r.get("street"))) for r in existing if isinstance(r, dict)}
        changed = False
        for raw in rows:
            if not isinstance(raw, dict):
                continue
            key = (str(raw.get("to") or "").strip().lower(), na.normalize_street(raw.get("street")))
            if key in keys or key == ("", ""):
                counts["skipped_dupes"] += 1
                continue
            keys.add(key)
            existing.append({**raw, "to": key[0], "reason": str(raw.get("reason") or "unspecified")[:200], "at": raw.get("at") or na.utc_iso()})
            counts["added"] += 1
            changed = True
        if changed:
            _write_private_json(quarantine_path(), doc)
    return counts


# =============================================================================================================================
# pacing
# =============================================================================================================================
def _week(st: dict[str, Any], account_id: str, now: datetime) -> tuple[int, int, float]:
    """(own sends in 7 days, hard bounces in 7 days, rate) the way the sender counts them (own_sends / hard_bounces_in)."""
    na = _na()
    sends = len(na.own_sends(st, now, WEEK_HOURS, account_id))
    hard = int(na.hard_bounces_in(st, now, WEEK_HOURS, account_id))
    rate = hard / sends if sends else (1.0 if hard else 0.0)
    return sends, hard, rate


def recovery_cap(day: int, then: int, ramp_to: int) -> int:
    """A recovered mailbox's daily cap on its `day`-th day under the bounce line: `then` for RECOVERY_STEP_DAYS days, the midpoint for as
    many more, then `ramp_to` (12, 15, then 18 with the sprint's numbers)."""
    if day <= RECOVERY_STEP_DAYS:
        return int(then)
    if day <= 2 * RECOVERY_STEP_DAYS:
        return (int(then) + int(ramp_to)) // 2
    return int(ramp_to)


def warmup_cap(day: int, steps: list[int] | tuple[int, ...], days: int) -> int:
    """A new mailbox's daily cap on its `day`-th day of sending: the steps spread evenly over `days` (step k runs through day
    ceil((k + 1) x days / number of steps)) and the last step holds after that. 3, 5, 10, 15, 20, 30 over 14 days: days 1-3, 4-5, 6-7,
    8-10, 11-12, then 30 from day 13."""
    caps = [int(s) for s in steps] or list(WARMUP_STEPS)
    for k, cap in enumerate(caps[:-1]):
        if day <= math.ceil((k + 1) * max(1, int(days)) / len(caps)):
            return cap
    return caps[-1]


def pacing_plan() -> dict[str, Any]:
    """The active policy's pacing plan (normalize_policy / _pacing_plan shape); FALLBACK_PACING when the policy carries none."""
    plan = policy().get("pacing")
    return plan if isinstance(plan, dict) and plan else copy.deepcopy(FALLBACK_PACING)


def desired_policy(account_id: str, *, rate: float, life_day: int, clean_day: int | None,
                   plan: dict[str, Any] | None = None) -> dict[str, Any]:
    """The sprint's wish for one mailbox, from the policy's pacing plan (`plan`, else the active one). A reserved mailbox (the primary: live
    negotiations, closings, requested follow-ups) takes no automated cold mail; a steady one its daily number (pool1 / pool4: 18); a
    recovering one (pool2 / pool3) is reply-only while its 7-day hard-bounce rate is at or above its line (2%), then ramps 12, 15, 18 from
    its first day under the line (`clean_day`); pool5 and up warm up over their first days of sending (`life_day`: 3, 5, 10, 15, 20, 30
    over 14 days). -> {"mode": "reserved" | "cold" | "reply_only", "daily": the cap (None = no sprint rule), "basis": why}."""
    plan = plan if isinstance(plan, dict) and plan else pacing_plan()
    aid = str(account_id or "").strip().lower()
    if aid in (plan.get("reserved") or []):
        return {"mode": "reserved", "daily": 0, "basis": "kept for live negotiations, closings and requested follow-ups"}
    steady = plan.get("steady") or {}
    if aid in steady:
        return {"mode": "cold", "daily": int(steady[aid]), "basis": f"steady {int(steady[aid])} a day"}
    rec = (plan.get("recovery") or {}).get(aid)
    if rec:
        line = float(rec["rate"])
        if rate >= line:
            return {"mode": "reply_only", "daily": 0, "basis": f"7-day hard-bounce rate {rate:.1%} is at or above {line:.1%}"}
        day = clean_day or 1
        return {"mode": "cold", "daily": recovery_cap(day, int(rec["then"]), int(rec["ramp_to"])),
                "basis": f"day {day} under {line:.1%}: {int(rec['then'])} a day, ramping to {int(rec['ramp_to'])}"}
    m = re.fullmatch(r"pool(\d+)", aid)
    if m and int(m.group(1)) >= 5:
        steps, days = list(plan.get("warmup") or WARMUP_STEPS), int(plan.get("warmup_days") or WARMUP_DAYS)
        return {"mode": "cold", "daily": warmup_cap(life_day, steps, days),
                "basis": f"warm-up day {life_day} of {days}: {', '.join(str(s) for s in steps)}"}
    return {"mode": "cold", "daily": None, "basis": "no sprint rule: the sender's own cap"}


def _clean_day(account_id: str, now: datetime, clean_since: dict[str, Any] | None = None) -> int | None:
    """The mailbox's day under its bounce line (1 on the first day apply_pacing saw it there), or None when it is not under it."""
    since = (clean_since if clean_since is not None else (_run_state().get("clean_since") or {})).get(account_id)
    try:
        d = date.fromisoformat(str(since)[:10])
    except ValueError:
        return None
    return max(1, (_aware(now).astimezone(ET).date() - d).days + 1)


def pacing_status(now: datetime) -> list[dict[str, Any]]:
    """One row per mailbox (primary, pool1..pool4, any pool5+): the mailbox's local part only, the sender's own cap (na.account_cap),
    its 7-day sends / hard bounces / rate (counted by the sender's own own_sends / hard_bounces_in), any hold, brake pause or primary
    reserve, the sprint's desired cap and whether the sender enforces it, with a note when it cannot (an 18-a-day cap and the pool5+
    ramp need a change in na.account_cap, which belongs to the sender's owner). Read-only."""
    na = _na()
    now = _aware(now)
    plan = pacing_plan()
    st = na.load_state()
    holds = na.held_mailboxes()
    reserved = na.primary_reserved(now)
    clean_since = _run_state().get("clean_since") or {}
    rows: list[dict[str, Any]] = []
    for a in na.load_accounts():
        sends, hard, rate = _week(st, a.id, now)
        cap = int(na.account_cap(a, st, now))
        want = desired_policy(a.id, rate=rate, life_day=int(na.account_day(st, a, now)),
                              clean_day=_clean_day(a.id, now, clean_since if isinstance(clean_since, dict) else {}), plan=plan)
        try:
            brake = na._pause_get(st, a.id)
        except Exception:                                       # noqa: BLE001 - a state without that mailbox's record: no brake
            brake = None
        paused = brake.get("why") if isinstance(brake, dict) else None
        held = holds.get(a.id)
        stopped = bool(held or paused)
        if want["mode"] == "reserved":
            enforced = stopped or cap == 0
            note = "" if enforced else (
                f"the sender still allows {cap} automated cold e-mail(s) a day: apply_pacing reserves the primary in primary_reserve.json "
                "(a longer reserve already set is left as it is)" if a.primary else
                f"the sender allows {cap} a day: a reserved pool mailbox needs an operator hold (--hold-mailbox)")
        elif want["mode"] == "reply_only":
            enforced = stopped
            note = "" if enforced else "apply_pacing adds the reply-only mailbox hold"
        elif want["daily"] is None:
            enforced, note = True, ""
        else:
            enforced = stopped or cap <= want["daily"]
            note = ("held or paused: no cold mail from it now" if stopped else "" if cap <= want["daily"] else
                    f"the sender allows {cap} a day; {want['daily']} needs a change in na.account_cap (the sender's owner)")
        rows.append({"account": a.id, "mailbox": a.label, "mode": want["mode"], "desired_cap": want["daily"], "sender_cap": cap,
                     "enforced": enforced, "sends_7d": sends, "hard_bounces_7d": hard, "hard_bounce_rate_7d": round(rate, 4),
                     "held": held, "paused": paused, "reserved": reserved if a.primary else None, "basis": want["basis"], "note": note})
    return rows


def _auto_hold_reason(rate: float, hard: int, sends: int, line: float) -> str:
    """Starts with "auto-pacing reply-only:" (how apply_pacing knows its own hold) and says "hard bounce" early: the reply engine still
    answers known threads under a hold whose reason says so (the sender shows the first 140 characters of "held by the operator: ...")."""
    return (f"{AUTO_HOLD_PREFIX} reply-only: 7-day hard bounce rate {rate:.1%} ({hard}/{sends}) is at or above {line:.1%}; "
            "cold mail waits, replies in known threads still go")


def apply_pacing(now: datetime, *, dry: bool = False) -> dict[str, Any]:
    """Put the pacing plan where the sender reads it, changing nothing else:
    (a) every recovering mailbox (pool2 / pool3): a mailbox hold "auto-pacing reply-only: ... hard bounce ..." while its 7-day hard-bounce
        rate is at or above its line (2%; the reply engine still answers known threads under a hold whose reason says "hard bounce").
        Only holds whose reason starts with "auto-pacing" are ever changed or lifted: when the rate falls under the line, or when the
        plan no longer makes that mailbox reply-only. An operator's hold is never touched or overwritten. mailbox_holds.json is
        re-read inside a lock and written atomically by the sender's own writer;
    (b) the primary, when the plan reserves it: primary_reserve.json {"slots": the sender's DAILY_CAP, "until": now + 7 days (ET),
        "set": UTC}, the shape the sender's --reserve-primary writes, refreshed once fewer than 6 days are left and never shortening or
        lowering a reserve that already runs longer.
    Never --resume, never a cap change. `dry` takes no lock and writes nothing. -> what changed (or would change)."""
    na = _na()
    now = _aware(now)
    plan = pacing_plan()
    recovery = plan.get("recovery") or {}
    st = na.load_state()
    accounts = [a.id for a in na.load_accounts()]
    out: dict[str, Any] = {"dry": dry, "holds_added": [], "holds_updated": [], "holds_removed": [], "reserve": None, "reserve_kept": None}
    rates = {aid: _week(st, aid, now) for aid in accounts if aid in recovery}
    with (contextlib.nullcontext() if dry else na.file_lock("mailbox_holds")):
        holds = na.held_mailboxes()                              # re-read inside the lock, immediately before the write
        new = dict(holds)
        for aid in accounts:
            cur = holds.get(aid)
            ours = cur is not None and str(cur).startswith(AUTO_HOLD_PREFIX)
            if aid not in rates:
                if ours:                                         # our own hold on a mailbox the plan no longer makes reply-only
                    new.pop(aid, None)
                    out["holds_removed"].append(aid)
                continue
            sends, hard, rate = rates[aid]
            line = float(recovery[aid]["rate"])
            if rate >= line:
                reason = _auto_hold_reason(rate, hard, sends, line)
                if cur is None:
                    new[aid] = reason
                    out["holds_added"].append(aid)
                elif ours and cur != reason:
                    new[aid] = reason
                    out["holds_updated"].append(aid)
            elif ours:
                new.pop(aid, None)
                out["holds_removed"].append(aid)
        if new != holds and not dry:
            na.atomic_write_json(na.MAILBOX_HOLDS_PATH, new)
    if rates and not dry:
        def clean(doc: dict[str, Any]) -> None:
            cs = doc.setdefault("clean_since", {})
            for aid, (_s, _h, rate) in rates.items():
                if rate >= float(recovery[aid]["rate"]):
                    cs.pop(aid, None)
                else:
                    cs.setdefault(aid, now.astimezone(ET).date().isoformat())
        with contextlib.suppress(OSError, TimeoutError):
            _update_run_state(clean)
    if "primary" not in (plan.get("reserved") or []):
        out["reserve_kept"] = "the policy does not reserve the primary"
        return out
    with (contextlib.nullcontext() if dry else na.file_lock("primary_reserve")):
        cur = na.read_json(na.PRIMARY_RESERVE_PATH, {}) or {}
        cur = cur if isinstance(cur, dict) else {}
        until_new = now.astimezone(ET) + timedelta(days=RESERVE_DAYS)
        try:
            cur_until = na.parse_when(cur["until"]) if cur.get("until") else None
            cur_slots = int(cur.get("slots") or 0)
        except (KeyError, ValueError, TypeError):
            cur_until, cur_slots = None, 0
        active = bool(cur_until and cur_slots > 0 and cur_until.astimezone(timezone.utc) > now.astimezone(timezone.utc))
        if active and cur_until >= until_new:
            out["reserve_kept"] = "a longer reserve is already set"
        elif active and cur_slots >= na.DAILY_CAP and cur_until - now >= timedelta(days=RESERVE_REFRESH_DAYS):
            out["reserve_kept"] = "fresh"
        else:
            doc = {"slots": max(int(na.DAILY_CAP), cur_slots if active else 0), "until": until_new.isoformat(), "set": na.utc_iso(now)}
            out["reserve"] = doc
            if not dry:
                na.atomic_write_json(na.PRIMARY_RESERVE_PATH, doc)
    return out


# =============================================================================================================================
# refill
# =============================================================================================================================
def _enrich(record: dict[str, Any], budget_seconds: float) -> dict[str, Any] | None:
    """engine.public_data_enricher.enrich -> its public_data dict (None on any failure: the refill goes on without it)."""
    from engine import public_data_enricher as pde
    res = pde.enrich(record, budget_seconds=budget_seconds)
    if not isinstance(res, dict):
        return None
    return res["public_data"] if isinstance(res.get("public_data"), dict) else res


def _pilot_block(**kw: Any) -> str | None:
    from engine import offer_math as om
    fn = getattr(om, "pilot_block_reason", None)
    return fn(**kw) if callable(fn) else None


def _dual_exit(**kw: Any) -> dict[str, Any]:
    from engine import offer_math as om
    return om.dec2026_dual_exit(**kw)


def _underwriter_ready() -> bool:
    """Is offer_math.dec2026_dual_exit installed? Without it nothing can be called viable, so no listing is pulled at all."""
    try:
        from engine import offer_math as om
        return callable(getattr(om, "dec2026_dual_exit", None))
    except Exception:                                           # noqa: BLE001
        return False


def _usable_address(email: str) -> str:
    """The address, or "" when the sender would never cold-mail it (a role inbox, a relay, a retired or strict-filter domain)."""
    from engine import cold_guard
    e = str(email or "").strip().lower()
    return "" if not e or "@" not in e or cold_guard.risky_address(e) else e


def _office_domain(c: dict[str, Any]) -> str:
    dom = _clean_domain((c.get("office") or {}).get("email"))
    return "" if dom in _FREE_DOMAINS else dom


def _thin(raw: Any) -> bool:
    return not (isinstance(raw, dict) and (raw.get("details") or (raw.get("description") or {}).get("text")))


def _seen_sets(ctx: Any) -> dict[str, set[Any]]:
    """Everything a new candidate is deduped against: the queues, every send on record (state + the operator's log + Gmail Sent when
    live), bounces, the stop list, and this module's own quarantine and SMS queue."""
    na = _na()
    q = na.read_json(na.QUEUE_PATH, {}) or {}
    deal_items = [i for i in ((q.get("items") if isinstance(q, dict) else None) or []) if isinstance(i, dict)]
    partner_items = [i for i in na.partner_file().get("items") or [] if isinstance(i, dict)]
    emails = {str(i.get("to") or "").strip().lower() for i in deal_items + partner_items} | set(ctx.emails)
    streets = {na.normalize_street(i.get("street")) for i in deal_items}
    for rec in na.all_sends(ctx.st):
        streets.add(na.normalize_street(rec.get("street")))
        streets.add(na.normalize_street(na.street_of_subject(rec.get("subject"))))
    for subj in getattr(ctx.sent, "subjects", []) or []:
        streets.add(na.normalize_street(na.street_of_subject(subj)))
    # "mailed": the addresses being cold e-mailed (queued, or written to on record), before this module's quarantine joins "emails"
    mailed = set(emails)
    quar = _read_private_json(quarantine_path(), {"rows": []}).get("rows") or []
    sms = _read_private_json(sms_queue_path(), {"rows": []}).get("rows") or []
    for r in quar + sms:
        if isinstance(r, dict):
            streets.add(na.normalize_street(r.get("street")))
            if r.get("to") and r.get("scope") != "listing":      # an invalid / stopped address is skipped for every listing
                emails.add(str(r["to"]).strip().lower())
    _emails_stop, phones_stop = _stop_lists()
    # "emailed_phones": the phones of agents moved from texts to e-mail by a found address (the refill adds this run's), so no hand-sent
    # text is queued to an agent who is being e-mailed.
    return {"emails": emails - {""}, "streets": streets - {""}, "bounced": set(ctx.bounced), "dnc": set(ctx.dnc), "phones_stop": phones_stop,
            "mailed": mailed - {""}, "emailed_phones": found_address_phones(deal_items)}


def found_address_phones(deal_items: list[Any] | None = None) -> set[str]:
    """The phones (ten digits) of agents a found address moved from texts to e-mail: deal-queue items carrying email_source (the refill's and
    the importer's waterfall upgrades) and a phone. `deal_items` None = the sender's deal queue as it is on disk (read-only)."""
    na = _na()
    if deal_items is None:
        q = na.read_json(na.QUEUE_PATH, {}) or {}
        deal_items = q if isinstance(q, list) else ((q.get("items") if isinstance(q, dict) else None) or [])
    return {p for p in (na.gv.norm_phone(i.get("phone")) for i in deal_items if isinstance(i, dict) and i.get("email_source") and i.get("phone"))
            if p}


def _contact_ok(email: str, seen: dict[str, set[Any]]) -> str | None:
    na = _na()
    if email in seen["emails"]:
        return "duplicates"
    if email in seen["bounced"] or na.dnc_hit(email, seen["dnc"]):
        return "stopped"
    return None


# The listing's own verdicts (None = no usable address on the listing) after which the refill looks for another address of the same agent.
# (An own address the verifier could not answer for, UNVERIFIED_FAIL_CLOSED, never gets that far: the refill holds the listing back, since
# no address a lookup finds could be verified either. See refill.)
LOOKUP_VERDICTS = (None, CATCH_ALL, FAIL_CLOSED, INVALID)
DEFAULT_CONTACT_LOOKUPS = 15           # agent-contact lookups per refill when the policy names none (queue.contact_lookups_per_refill)
GEMINI_CONTACT_LOOKUPS_V78 = True      # v7.8: ensure Paid Tier 1 Gemini contact enrichment runs at least 15 lookups per tick
GEMINI_CONTACT_LOOKUPS_PER_TICK = 15
CONTACT_LOOKUP_MIN_SECONDS = 120.0     # a lookup is started only while the refill's deadline leaves this long (contact_enrichment's own
                                       # wall-clock budget per lookup is CALL_SECONDS, 120 s)
LOOKUP_MEMO_KEY = "lookup:v1:"         # + street key | ZIP | agent: the ledger's record that this listing's agent was looked up, and when
LOOKUP_RETRY_DAYS = 14                 # a listing looked up is not looked up again for 14 days (the importer's ENRICH_RETRY_DAYS) ...
LOOKUP_RETRY_DAYS_UNANSWERED = 1       # ... or for a day when the lookup could not fully ask (see lookup_retry_days)
# contact_enrichment's reason codes for a step it could NOT take: a budget or the refill's daily pace refused the call, the provider had no
# credit / key or stopped us, its request failed, the lookup ran out of time, or the lookup itself errored. (A page the site refused,
# robots.txt, a page that errored, the per-lookup page / verification limits: those are answers, the same on a repeat.)
_LOOKUP_UNANSWERED = re.compile(r"^(?:error:.+|out_of_time|jina_token_cap|"
                                r"(?:hunter|serper|tavily|jina|firecrawl)_(?:cap|no_credits|stopped|no_key|error))$")


def _lookup_memo_key(c: dict[str, Any]) -> str:
    """The ledger key of this listing's lookup: the street key, the ZIP and the agent's name (a new agent on a relisted house is a new try)."""
    return LOOKUP_MEMO_KEY + "|".join((_na().normalize_street(c.get("street")), _zip5(c.get("zip")), _letters(c.get("agent_name"))))


def lookup_memo(c: dict[str, Any], now: datetime) -> dict[str, Any] | None:
    """This listing's last contact lookup while it stands (its "retry_days", at most LOOKUP_RETRY_DAYS): {"outcome": "found" | "none",
    "retry_days", and for "found" the SAFE address with its source, evidence URL and found_at}; None = no lookup on record (or a damaged
    one, or one too old). Read-only: a dry run reads it and writes nothing."""
    key = _lookup_memo_key(c)
    memo = _cached(key, now, max_age_days=LOOKUP_RETRY_DAYS)
    if not isinstance(memo, dict):
        return None
    days = _num(memo.get("retry_days"))
    days = LOOKUP_RETRY_DAYS if days is None else max(0.0, min(float(days), float(LOOKUP_RETRY_DAYS)))
    return memo if _cached(key, now, max_age_days=days) is not None else None


def lookup_retry_days(res: dict[str, Any], *, verifier_failed: bool = False) -> int:
    """How long a lookup that found no usable address stands: LOOKUP_RETRY_DAYS when it could ask everything it meant to (a repeat would
    pay again for the same answer), LOOKUP_RETRY_DAYS_UNANSWERED when a step could not be taken (_LOOKUP_UNANSWERED: a cap, the daily pace,
    no credit or key, a provider error, out of time, an error) or the e-mail verifier could not answer a candidate: tried again tomorrow,
    when the budget, the provider or the verifier may be back."""
    reasons = [str(r) for r in res.get("reasons") or []]
    if verifier_failed or any(_LOOKUP_UNANSWERED.match(r) for r in reasons):
        return LOOKUP_RETRY_DAYS_UNANSWERED
    return LOOKUP_RETRY_DAYS


def _lookup_gemini_enabled() -> bool:
    try:
        from engine import contact_enrichment as ce
        return bool(getattr(ce, "GEMINI_SEARCH_FALLBACK", False))
    except Exception:                                           # noqa: BLE001
        return False


def _remember_lookup(c: dict[str, Any], res: dict[str, Any], now: datetime, *, verifier_failed: bool) -> None:
    """Record this lookup in the ledger (state/, mode 600, like the provider answers cached there): a SAFE address it found, with where it
    was found, stands LOOKUP_RETRY_DAYS (a later run uses it again, verified again, instead of paying for the same lookup); "none" stands
    lookup_retry_days. Never raises (an unwritable ledger only means the next run may look again)."""
    found = _usable_address(str(res.get("email") or ""))
    reasons = [str(r) for r in (res.get("reasons") or ())]
    gem_done = any(r.startswith("gemini_grounded") for r in reasons) or "gemini_paid" in (res.get("spent") or {})
    if found and res.get("verdict") == SAFE:
        memo: dict[str, Any] = {"outcome": "found", "retry_days": LOOKUP_RETRY_DAYS, "email": found,
                                "source": str(res.get("source") or ""), "evidence_url": str(res.get("evidence_url") or ""),
                                "found_at": _aware(now).astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                                **({"gemini_grounded": True} if gem_done else {})}
    else:
        memo = {"outcome": "none", "retry_days": lookup_retry_days(res, verifier_failed=verifier_failed),
                **({"gemini_grounded": True} if gem_done else {})}
    with contextlib.suppress(sqlite3.Error, OSError):
        _store(_lookup_memo_key(c), memo, now)


def _memo_answer(memo: dict[str, Any]) -> dict[str, Any] | None:
    """A "found" memo as a lookup answer (find_agent_contact's keys), its address verified again (the verifier's own 30-day cache answers
    for free); None when the memo holds no usable address."""
    email = _usable_address(str(memo.get("email") or "")) if memo.get("outcome") == "found" else ""
    if not email:
        return None
    return {"email": email, "verdict": verify_email(email), "source": str(memo.get("source") or "") or None,
            "evidence_url": str(memo.get("evidence_url") or "") or None, "found_at": str(memo.get("found_at") or ""), "spent": {},
            "checked": 1, "reasons": ["memo"]}


def contact_lookup_cap() -> int:
    """queue.contact_lookups_per_refill (engine.quant_pricing.pilot_knob: the file's value, else DEFAULT_CONTACT_LOOKUPS)."""
    try:
        from engine import quant_pricing as qp
        n = qp.pilot_knob("queue.contact_lookups_per_refill")
    except Exception:                                           # noqa: BLE001 - an older pricing module or a broken file: the shipped number
        n = DEFAULT_CONTACT_LOOKUPS
    v = _num(n)
    cap = max(0, int(v)) if v is not None else DEFAULT_CONTACT_LOOKUPS
    if GEMINI_CONTACT_LOOKUPS_V78 and _lookup_gemini_enabled():
        cap = max(cap, GEMINI_CONTACT_LOOKUPS_PER_TICK)
    return cap


def _personal_name(name: Any) -> bool:
    """A full personal name (a first and a last name) that is no team, office or company name: the only name a lookup is made for
    ("Quinn Sample, REALTOR" and "Quinn Sample - Example Realty" read as the person; "The Sample Team" never)."""
    person = re.split(r"\s+[-|/–—]\s+|,", str(name or ""))[0]
    if not person.strip() or _TEAM_NAME.search(person):
        return False
    first, last = _name_parts(person)
    return bool(first and last)


def lookup_exclusions(own: str, verdict: str | None, seen: dict[str, set[Any]]) -> list[str]:
    """What a contact lookup may never return, nor spend a verifier credit on: the listing's own catch-all DOMAIN (catch-all is the
    domain's property; on free webmail only the address itself), its own invalid or unverifiable address, and every bounced and stopped
    address we know (a "@domain" stop entry as the bare domain)."""
    out: list[str] = []
    own = str(own or "").strip().lower()
    if "@" in own:
        dom = _clean_domain(own)
        if verdict == CATCH_ALL and dom and dom not in _FREE_DOMAINS:
            out.append(dom)
        elif verdict in (CATCH_ALL, INVALID, FAIL_CLOSED):
            out.append(own)
    for entry in sorted(set(seen.get("bounced") or ()) | set(seen.get("dnc") or ())):
        e = str(entry or "").strip().lower()
        if e.startswith("@") and len(e) > 1:
            out.append(e[1:])
        elif "@" in e:
            out.append(e)
    return list(dict.fromkeys(x for x in out if x))


# v7.0c (2026-12-11: Hunter / Serper / Tavily used up and most listings carry no office e-mail, so the free roster step had no site to read):
# the office's domain is learned from any listing of the same brokerage that carried an office or agent address on a custom domain, and the
# listing's own agent-address domain is read too. When this run's paid lookups are spent, up to FREE_LOOKUPS_PER_REFILL more lookups run
# the free roster step only. Off: FREE_CONTACT_FALLBACK = False.
FREE_CONTACT_FALLBACK = True
FREE_LOOKUPS_PER_REFILL = 30
OFFICE_DOMAIN_DAYS = 90


def _office_key(name: Any) -> str:
    words = re.findall(r"[a-z0-9]+", str(name or "").lower())
    return " ".join(w for w in words if w not in {"llc", "inc", "the", "co", "corp", "ltd"})[:80]


def learn_office_domain(c: dict[str, Any], now: datetime) -> None:
    """Remember the brokerage name -> its own e-mail domain (the office address, else the agent's listing address) when it is a custom
    domain. Only a domain, never an address."""
    office = c.get("office") if isinstance(c.get("office"), dict) else {}
    key = _office_key(office.get("name"))
    if not key:
        return
    for email in (office.get("email"), c.get("agent_email")):
        dom = _clean_domain(email)
        if dom and dom not in _FREE_DOMAINS and "@" in str(email or ""):
            try:
                if _cached("officedom:" + key, now, max_age_days=OFFICE_DOMAIN_DAYS) != dom:
                    _store("officedom:" + key, dom, now)
            except Exception:                                   # noqa: BLE001 - a cache miss is no reason to stop
                pass
            return


def roster_domains_for(c: dict[str, Any], now: datetime) -> list[str]:
    """Office sites the free roster step may read for this listing beyond its office address: the agent's own listing-address domain and
    the domain learned for its brokerage name."""
    out: list[str] = []
    own = _clean_domain(c.get("agent_email"))
    if own and own not in _FREE_DOMAINS and "@" in str(c.get("agent_email") or ""):
        out.append(own)
    office = c.get("office") if isinstance(c.get("office"), dict) else {}
    key = _office_key(office.get("name"))
    if key:
        try:
            got = _cached("officedom:" + key, now, max_age_days=OFFICE_DOMAIN_DAYS)
        except Exception:                                       # noqa: BLE001
            got = None
        if isinstance(got, str) and got and got not in out:
            out.append(got)
    return out


def find_agent_contact(c: dict[str, Any], *, exclude: list[str], now: datetime, free_only: bool = False) -> dict[str, Any]:
    """engine.contact_enrichment.find_agent_email for this listing's agent (an e-mail only: a phone found on a page is not used here), or
    the direct Hunter -> Serper path when that module can't load. Always the same keys: email, verdict, source, evidence_url, spent,
    checked, reasons. Never raises (an error is a reason code)."""
    office = c.get("office") if isinstance(c.get("office"), dict) else {}
    name = str(c.get("agent_name") or "")
    empty: dict[str, Any] = {"email": None, "verdict": None, "source": None, "evidence_url": None, "spent": {}, "checked": 0, "reasons": []}
    ce = _ce()
    try:
        if ce is None:
            got = _discover_email_direct(name, brokerage=office.get("name") or None, domain=_office_domain(c) or None)
            return {**empty, **{k: got.get(k) for k in ("email", "verdict", "source", "checked")}, "reasons": ["direct_path"]}
        res = ce.find_agent_email(name, brokerage=office.get("name") or None, office_domain=_office_domain(c) or None,
                                  city=str(c.get("city") or "") or None, state=str(c.get("state") or "") or None,
                                  phone=str(c.get("agent_phone") or "") or None, now=now, exclude=list(exclude), want_phone=False,
                                  **({"roster_domains": roster_domains_for(c, now), "free_only": bool(free_only)}
                                     if FREE_CONTACT_FALLBACK else {}))
    except Exception as exc:                                    # noqa: BLE001 - a lookup never stops the refill
        return {**empty, "reasons": [f"error:{type(exc).__name__}"]}
    return {**empty, **res} if isinstance(res, dict) else empty


def _sms_row(c: dict[str, Any], reason: str, email: str | None) -> dict[str, Any] | None:
    """A hand-sent text for this listing, only when the sender's own state gate would clear it as a listing inquiry."""
    sg = _sg()
    try:
        text = sms_listing_text(c)
    except Exception:                                           # noqa: BLE001 - no signer / no helper: no text
        return None
    if sg.blocked_reason(c.get("state"), sg.LISTING_INQUIRY, text, _rules(), zip=str(c.get("zip") or ""), city=str(c.get("city") or "")):
        return None
    return {"kind": "listing", "phone": c.get("agent_phone"), "email": email or "", "street": c.get("street"), "city": c.get("city"),
            "state": c.get("state"), "zip": c.get("zip"), "agent_name": c.get("agent_name"), "market": c.get("market_label") or c.get("market"),
            "listing_id": c.get("listing_id"), "url": c.get("url"), "text": text, "reason": reason, "source": SOURCE,
            **{k: c.get(k) for k in ("description", "dom", "price_cut", "ask", "beds", "sqft")}}


def _has_stale_or_cut_signal(c: dict[str, Any]) -> bool:
    """True when a non-luxury listing shows price-cut or stale (90+ DOM) motivation worth negotiating."""
    ask = _num(c.get("ask")) or 0.0
    if ask > 250_000:
        return False
    dom = _num(c.get("dom")) or 0.0
    return bool(c.get("price_cut") or dom >= 90)


BATCH_UW_COMPS_FALLBACK = True


def _batch_uw_fallback(c: dict[str, Any], pdata: dict[str, Any] | None) -> tuple[str, dict[str, Any] | None]:
    """v7.7: When SoldComps returns needs_comps, check permanent Batch Job A underwriting in lead_sourcing_cache."""
    if not BATCH_UW_COMPS_FALLBACK:
        return "needs_comps", None
    st = _na().normalize_street(c.get("street"))
    zp = _zip5(c.get("zip"))
    if not st:
        return "needs_comps", None
    hit = _cached(f"batch_uw:v1:{st}|{zp}")
    if not isinstance(hit, dict):
        return "needs_comps", None
    if str(hit.get("classification") or "").lower() in ("turnkey", "retail"):
        return "not_viable", {"viable": False, "reason": "retail_batch_a", "arv": _num(hit.get("arv")),
                              "arv_source": "anthropic_batch_job_a", "avm_as_is": _num(c.get("estimated_value")),
                              "notes": [str(hit.get("summary") or "classified turnkey/retail by Batch Job A")]}
    arv = _num(hit.get("arv"))
    ask = _num(c.get("ask"))
    if not arv or arv <= 0 or not ask or ask <= 0:
        return "needs_comps", None
    rehab_val = _num(hit.get("rehab_estimate")) or float(estimate_rehab(c.get("sqft"), c.get("description"), units=1)["rehab"])
    fmr = (pdata or {}).get("fmr") or {}
    parcel = (pdata or {}).get("parcel") or {}
    velocity = (pdata or {}).get("velocity") or {}
    try:
        uw = _dual_exit(arv=float(arv), rehab=float(rehab_val), ask=float(ask), state=c["state"], county=c.get("county") or None,
                        units=1, beds=int(_num(c.get("beds") or parcel.get("beds")) or 0) or None,
                        fmr_rents=fmr.get("rents") if isinstance(fmr.get("rents"), dict) else None,
                        annual_taxes=_num(parcel.get("annual_taxes")), flood=(pdata or {}).get("flood") or None,
                        velocity_haircut_pct=float(_num(velocity.get("haircut_pct")) or 0.0))
    except Exception:  # noqa: BLE001
        return "needs_comps", None
    if not isinstance(uw, dict):
        return "needs_comps", None
    uw = {**uw, "arv": float(arv), "arv_source": "anthropic_batch_job_a", "rehab": float(rehab_val),
          "rehab_tier": hit.get("rehab_tier"), "notes": [str(hit.get("summary") or "Batch Job A underwriting")]}
    ok_flag, uw = _outreach_viable(c, uw, pdata, float(rehab_val))
    return ("ok" if ok_flag else "not_viable"), uw


def _underwrite(c: dict[str, Any], pdata: dict[str, Any] | None, *, sold: SoldComps | None = None,
                today: date | None = None) -> tuple[str, dict[str, Any] | None]:
    """("ok", underwriting) | ("needs_comps", None) | ("not_viable", underwriting) | ("error", None).
    A listing that reads as a finished house (subject_reads_retail) is ("not_viable", {"reason": "retail", ...}): a renovated house is no
    wholesale deal, and nothing is pulled for it. A 2-4 unit house is "needs_comps" (no automatic price: most such listings state no
    living area, and 2-4 unit comps ran about 27.5% high in Detroit; the operator prices those), whether its unit count, its own words
    (_MULTI_TEXT: Realtor.com types many doubles and 2 flats "single_family") or the county's record (_parcel_multi: a two / three family
    class) says so. Otherwise the ARV is the after-repair value from sold comps (SoldComps.value -> comps_arv) for the house's living area
    (the listing's, else the county parcel's) at its map point (the listing's, else the enrichment's Census point); no comps value, or one
    the comps put at ARV_ASK_CAP x the ask or more ("ask_multiple": the comps and the market's own price for the house disagree, the
    disagreement scripts/mi_auto_underwrite.py's ARV_OVER_ASK never verifies), is "needs_comps". The listing's own estimate and the
    county's market value are AS-IS figures and are never the ARV: the estimate rides along as `avm_as_is`, for the operator only. The
    underwriting adds arv_source (RENOVATED_METHOD | SOLD_METHOD), arv_comps_count, arv_radius_mi, arv_caps, arv_notes and the 3 nearest
    comps used (arv_nearest_comps: NEAREST_COMP_KEYS) to offer_math.dec2026_dual_exit's result, whose viable flag decides "ok" /
    "not_viable"."""
    avm = _num(c.get("estimated_value"))
    if subject_reads_retail(c.get("description")) and not _has_stale_or_cut_signal(c):
        return "not_viable", {"viable": False, "reason": "retail", "arv": None, "arv_source": None, "avm_as_is": avm,
                              "notes": ["the listing reads as a finished house (renovated / move-in-ready wording, no distress word): a "
                                        "retail sale, not a wholesale deal"]}
    units = int(_num(c.get("units")) or 1)
    parcel = (pdata or {}).get("parcel") or {}
    if units >= 2 or _MULTI_TEXT.search(str(c.get("description") or "")) or _parcel_multi(parcel):
        return "needs_comps", None
    geo = (pdata or {}).get("geo") if isinstance((pdata or {}).get("geo"), dict) else {}
    sqft = c.get("sqft") or parcel.get("sqft")
    lat, lon = c.get("lat"), c.get("lon")
    if _num(lat) is None or _num(lon) is None:
        lat, lon = geo.get("lat"), geo.get("lon")
    subject = {"sqft": sqft, "units": units, "lat": lat, "lon": lon, "ask": c.get("ask"), "street": c.get("street"), "zip": c.get("zip"),
               "state": c.get("state"), "year_built": c.get("year_built") or parcel.get("year_built"), "property_id": c.get("property_id")}
    if sold is None or _subject_problem(subject):
        return _batch_uw_fallback(c, pdata)
    comps = sold.value(subject, c.get("market"), today=today or datetime.now(ET).date())
    if comps["arv"] is None or "ask_multiple" in comps["caps"]:
        return _batch_uw_fallback(c, pdata)
    arv = float(comps["arv"])
    try:
        rehab = estimate_rehab(sqft, c.get("description"), units=units)
    except Exception:                                           # noqa: BLE001 - the rehab helper missing: no number, no item
        return "error", None
    fmr = (pdata or {}).get("fmr") or {}
    velocity = (pdata or {}).get("velocity") or {}
    try:
        uw = _dual_exit(arv=arv, rehab=float(rehab["rehab"]), ask=float(c["ask"]), state=c["state"], county=c.get("county") or None,
                        units=units, beds=int(_num(c.get("beds") or parcel.get("beds")) or 0) or None,
                        fmr_rents=fmr.get("rents") if isinstance(fmr.get("rents"), dict) else None,
                        annual_taxes=_num(parcel.get("annual_taxes")), flood=(pdata or {}).get("flood") or None,
                        velocity_haircut_pct=float(_num(velocity.get("haircut_pct")) or 0.0))
    except Exception:                                           # noqa: BLE001 - an unsupported state or a missing underwriter: skipped
        return "error", None
    if not isinstance(uw, dict):
        return "error", None
    used = list(comps["comps_used"])
    uw = {**uw, "arv": arv, "arv_source": comps["method"], "arv_comps_count": len(used), "arv_radius_mi": comps["radius"],
          "arv_caps": list(comps["caps"]), "arv_notes": list(comps["notes"])[:6],
          "arv_nearest_comps": [{k: comp[k] for k in NEAREST_COMP_KEYS} for comp in used[:3]], "avm_as_is": avm,
          "rehab": rehab["rehab"], "rehab_scope": rehab["scope"], "rehab_basis": rehab["basis"], "sqft_assumed": rehab["sqft_assumed"]}
    is_viable, uw = _outreach_viable(c, uw, pdata, float(rehab["rehab"]))
    return ("ok" if is_viable else "not_viable"), uw


def _outreach_viable(c: dict[str, Any], uw: dict[str, Any], pdata: dict[str, Any] | None, rehab_cost: float) -> tuple[bool, dict[str, Any]]:
    """Fee-first underwriting: pass strict dual-exit, Rental/BRRRR, 55% flip spread, OR any non-capped legal-state deal to push sellers and pitch buyers."""
    if uw.get("viable"):
        out = dict(uw)
        bmax = float(out.get("buyer_max") or 0)
        t_c = float(out.get("target_contract") or out.get("max_contract") or 0)
        if bmax > 0 and t_c > 0 and "wholesale_spread" not in out:
            out["wholesale_spread"] = int(max(0, round(bmax - t_c)))
        out.setdefault("fee_target_range", [5000, 15000])
        return True, out
    arv = _num(uw.get("arv"))
    ask = _num(c.get("ask"))
    if arv is None or ask is None or ask <= 0 or arv <= 0:
        return False, uw
    min_spread = float(FALLBACK_MIN_SPREAD)
    out = dict(uw)
    # Path 1: Rental / Section 8 / BRRRR exit using HUD FMR when available
    fmr = (pdata or {}).get("fmr") if isinstance((pdata or {}).get("fmr"), dict) else {}
    rents = fmr.get("rents") if isinstance(fmr.get("rents"), dict) else {}
    uw_rental_ceil = _num(uw.get("rental_buyer_max") or uw.get("rental_max"))
    if rents or uw_rental_ceil:
        parcel = (pdata or {}).get("parcel") if isinstance((pdata or {}).get("parcel"), dict) else {}
        beds_n = int(_num(c.get("beds") or parcel.get("beds")) or 3)
        beds_key = str(min(max(beds_n, 0), 4))
        mo_rent = _num(rents.get(beds_key) if rents.get(beds_key) is not None else rents.get("3")) if rents else _num(uw.get("monthly_rent") or c.get("hud_fmr"))
        raw_brrrr = 0.0
        if mo_rent is not None and mo_rent >= 800.0:
            rent_rehab = min(float(rehab_cost), max(8000.0, 0.45 * float(rehab_cost)))
            raw_brrrr = min(0.75 * float(arv), float(mo_rent) * 90.0) - rent_rehab
        brrrr_bmax = max(int(uw_rental_ceil or 0), int(raw_brrrr // 1000) * 1000 if raw_brrrr > 0 else 0)
        bp_val = _num(c.get("buyer_price") or uw.get("buyer_price"))
        floor_val = _num((c.get("facts") or {}).get("price_floor"))
        rental_covers_bp = bool(bp_val and brrrr_bmax >= bp_val and (not floor_val or floor_val <= brrrr_bmax))
        if brrrr_bmax >= 20_000 and (rental_covers_bp or (brrrr_bmax - min_spread) >= float(ask) * 0.55) and (not floor_val or floor_val <= brrrr_bmax):
            max_c = int(brrrr_bmax - min_spread)
            out["dec2026_viable"] = False
            out["viable"] = True
            out["outreach_exit"] = "rental_brrrr"
            out["brrrr_buyer_max"] = brrrr_bmax
            out["wholesale_spread"] = int(min_spread)
            out["fee_target_range"] = [5000, 15000]
            if brrrr_bmax > float(out.get("buyer_max") or 0):
                out["buyer_max"] = brrrr_bmax
                out["max_contract"] = max_c
                out["reach"] = round(max_c / float(ask), 4)
                out["exit"] = "rental"
            return True, out
    # Path 2: Flipper exit with $5K+ wholesale spread and realistic seller-negotiation reach (>= 0.55 of ask)
    flip_bmax = _num(out.get("flip_buyer_max") if out.get("flip_buyer_max") is not None else out.get("buyer_max"))
    if flip_bmax is not None and float(arv) >= float(ask) * 1.15 and float(flip_bmax) >= 20_000 and (float(flip_bmax) - min_spread) >= float(ask) * 0.55:
        out["dec2026_viable"] = False
        out["viable"] = True
        out["outreach_exit"] = "flip_spread"
        out["wholesale_spread"] = int(min_spread)
        out["fee_target_range"] = [5000, 15000]
        return True, out
    # Preserve local_market pocket cap rejections where comps specifically show inflated faraway resales vs low local sales
    if "local_market" in (out.get("arv_caps") or []):
        return False, uw
    # Path 3: Fee-first relentless policy — never waste legal-state deals due solely to tight 70%-ARV flipper math; push for offer & pitch buyers
    if float(ask) <= 250_000 or _has_stale_or_cut_signal(c) or bool(c.get("distress")):
        est_bmax = max(int(flip_bmax or 0), int(float(arv) * 0.72 - float(rehab_cost) * 0.60), int(float(ask) * 0.55))
        if float(arv) >= float(ask) * 0.65:
            out["dec2026_viable"] = False
            out["viable"] = True
            out["outreach_exit"] = "fee_first_negotiate"
            out["wholesale_spread"] = int(min_spread)
            out["fee_target_range"] = [5000, 15000]
            out["flex_buyer_max"] = max(15_000, est_bmax)
            return True, out
    return False, uw


_PROBE_STREET = "123 Example St"                               # a made-up street: the copy check needs one, never a real house


def _probe_body(m: dict[str, Any]) -> tuple[str, str, str]:
    zip5, city = (list(m.get("zips") or []) or [""])[0], str(m.get("label") or "")
    return touch1_listing_body({"agent_name": "Test Agent", "street": _PROBE_STREET, "city": city, "state": m["state"], "zip": zip5}), zip5, city


def _copy_preflight(markets: list[dict[str, Any]]) -> str | None:
    """None when the Touch-1 opener, built for each market's state, passes the sender's copy rules and the linter; else a short code.
    A failure here is our copy's (a sign-off without the postal line or the opt-out), not the listing's: the refill stops before
    sourcing instead of quarantining every candidate it finds."""
    na, hc = _na(), _hc()
    try:
        if not _tail_complete(sign_off_tail()):
            return "copy_check_failed:sign_off"
        for m in markets:
            body = _probe_body(m)[0]
            if na.copy_problems(na.clean_footer(body)) or hc.lint(body):
                return "copy_check_failed:copy"
    except Exception as exc:                                    # noqa: BLE001 - no copy can be checked: nothing is sourced
        return f"copy_check_failed:{type(exc).__name__}"
    return None


def excluded_area(c: dict[str, Any]) -> str | None:
    """Why a candidate's place is left out of the pilot, as a short code, else None. "policy": engine.quant_pricing.pilot_market_for
    puts it on a market's exclude_zips or exclude_cities (the Ohio point-of-sale-inspection suburbs; a postal city such as Garfield
    Heights inside a ZIP the suburb shares with Cleveland). "oh_pos_suburb": the sniper's own list says so
    (scripts/bom_price_drop_sniper.oh_pos_suburb_problem, the operator's list the policy copies), checked too so the suburbs stay out
    even while the policy is off. Pure reads, no lookup and no spend: the refill asks this before anything else. An Ohio house that
    neither check can read is left out (fail closed)."""
    try:
        from engine import quant_pricing as qp
        where = qp.pilot_market_for(zip_code=c.get("zip"), city=c.get("city"), state=c.get("state"), market=c.get("market"))
        if isinstance(where, dict) and where.get("excluded"):
            return "policy"
    except Exception:                                           # noqa: BLE001 - the sniper's list below still answers
        pass
    try:
        return "oh_pos_suburb" if _sniper().oh_pos_suburb_problem({"state": c.get("state"), "city": c.get("city"), "zip": c.get("zip")}) else None
    except Exception:                                           # noqa: BLE001 - cannot tell: an Ohio house stays out
        return "check_failed" if str(c.get("state") or "").strip().upper() == "OH" else None


def _market_gated(m: dict[str, Any]) -> bool:
    """Does the sender's state gate refuse this market's openers today (a blocked or uncleared state, a principal-deal counter at its
    limit, an unreadable rule file)? Such a market is skipped for the run: its listings are never pulled, let alone quarantined."""
    try:
        body, zip5, city = _probe_body(m)
        return bool(_na().state_block({"state": m["state"], "zip": zip5, "city": city, "body": body}))
    except Exception:                                           # noqa: BLE001 - cannot tell: skip the market (fail closed)
        return True


RENTCAST_THIN = 10                     # a market whose Realtor.com pull gave fewer candidates than this is topped up from RentCast


def rank_candidates(cands: list[dict[str, Any]], *, density: dict[str, int] | None, now: datetime | None = None) -> list[dict[str, Any]]:
    """The pulled candidates, likeliest close first: engine.close_probability.score on each candidate read as a refill item (the run's
    buyer density, the raw policy), ties in the old order (_rank_key: a cut, then the longest on the market). A candidate the ranker
    can't score sorts as 0 inside that order; a broken ranker leaves the old order."""
    if not cands:
        return []
    pol = _raw_policy()
    scores: list[int] = []
    for c in cands:
        res = close_score({**c, "source": SOURCE}, density=density, now=now, policy=pol)    # read as the refill item it would become
        scores.append(int(res["score"]) if res else 0)
    from engine.bandit_optimizer import cohort
    distress_order={"back_on_market":0,"price_drop":1,"distressed":2,"estate_absentee":2,"other":3}
    order = sorted(range(len(cands)), key=lambda i:(distress_order[cohort(cands[i])],-scores[i],_rank_key(cands[i])))
    return [cands[i] for i in order]


def rentcast_topup(market: dict[str, Any], *, now: datetime, dry: bool, reason: str) -> list[dict[str, Any]]:
    """engine.rentcast_supply.pull_market for one market: candidates in _candidate's shape, at most one pull a market a day under the
    rentcast_listings_month budget (that module's own rules, claimed before the call; a dry run spends nothing). [] when the module isn't
    installed, has no such function, or fails: RentCast is a top-up, never a dependency."""
    try:
        from engine import rentcast_supply as rs
        fn = rs.pull_market
    except (ImportError, AttributeError):
        return []
    try:
        rows = fn(market, now=now, dry=dry, reason=reason)
    except Exception:                                           # noqa: BLE001 - its contract is never to raise; if it does: no top-up
        return []
    zips, state = set(market.get("zips") or []), str(market.get("state") or "").upper()
    return [r for r in rows if isinstance(r, dict) and r.get("street") and str(r.get("state") or "").upper() == state   # the market's own
            and _zip5(r.get("zip")) in zips] if isinstance(rows, list) else []                                          # state and ZIPs only


def refill_quotas(room: int, market_keys: list[str], *, spillover: bool = False) -> dict[str, int]:
    """How many new items each market may take in one pass of a refill: engine.quant_pricing.pilot_refill_quota (first pass: the tier 1
    markets share queue.tier1_share of the room, the tier 2 markets the rest, a spillover market 0; spillover=True: the room the first
    pass left, split among the spillover markets), else (it raises, returns nothing, or no policy is active and it splits evenly anyway)
    the even split ceil(room / n) the refill always used. A key it leaves out, or a value that is not a whole number, gets the even
    share. The refill passes only the markets of the pass at hand (refill never hands a spillover market to the first pass, so even the
    even split can't give one first-pass room); a market whose quota is 0 is not pulled in that pass. The refill still stops at the
    room, and leftover room goes to candidates already pulled."""
    keys = list(dict.fromkeys(str(k) for k in market_keys if k))
    even = max(1, math.ceil(max(0, int(room)) / max(1, len(keys))))
    got: Any = None
    try:
        from engine import quant_pricing as qp
        got = qp.pilot_refill_quota(int(room), keys, spillover=True) if spillover else qp.pilot_refill_quota(int(room), keys)
    except Exception:                                           # noqa: BLE001 - a broken policy reader (or one without spillover): even
        got = None
    if not isinstance(got, dict) or not got:
        return {k: even for k in keys}
    out: dict[str, int] = {}
    for k in keys:
        v = got.get(k)
        out[k] = int(v) if isinstance(v, int) and not isinstance(v, bool) and v >= 0 else even
    return out


def eligible_depth(ctx: Any, now: datetime, target: int) -> int:
    """Queued deals the sender could still write (no refusal, or only the time of day / a DNS retry: gated_refusal + eligible_refusal), not
    past the sender's attempt limit, counted up to `target` (past it nothing is sourced anyway)."""
    from engine.contact_enrichment import cached_verdict
    na = _na()
    attempts = (ctx.st.get("attempts") or {})
    eligible = 0
    for it in na.load_queue():
        if eligible >= target:
            break
        if (attempts.get(it.get("id") or it.get("street_key")) or 0) >= na.MAX_ATTEMPTS:
            continue
        if eligible_refusal(gated_refusal(it, ctx, now)):
            # A legacy unstamped row is supply only when the fresh verifier cache confirms it.
            if (cached_verdict(it.get("to") or "") or it.get("email_verdict")) == SAFE:
                eligible += 1
    return eligible


def partner_queue_depth(ctx: Any, now: datetime, target: int = 120) -> int:
    """Live Track-1 partner queue items that could still be sent right now (capped at `target`)."""
    na = _na()
    if ctx is None or not hasattr(ctx, "st"):
        ctx = na.Context.build(na.load_state(), na.SentIndex(), check_dns=False)
    eligible = 0
    for it in na.load_partner_queue():
        if eligible >= target:
            break
        if eligible_refusal(gated_refusal(it, ctx, now)):
            eligible += 1
    return eligible


def _split_buyer_row(b: dict[str, Any]) -> tuple[str, str, str, str]:
    """Return (contact_name, company, city_market, state_code) from a verified_buyers.json row."""
    raw_name = re.sub(r"\([^)]*\)", "", str(b.get("name") or "")).strip()
    raw_co = str(b.get("company") or "").strip()
    person, company = "", raw_co
    if "—" in raw_name or " - " in raw_name:
        sep = "—" if "—" in raw_name else " - "
        left, right = [p.strip() for p in raw_name.split(sep, 1)]
        if _personal_name(left):
            person, company = left, company or right
        else:
            company = company or left
            person = right if _personal_name(right) else ""
    elif raw_name:
        if _personal_name(raw_name) and not re.search(r"(?i)\b(?:llc|inc|corp|ltd|group|holdings|capital|properties|homes|realty|buyers?|partners?|investments?|solutions?)\b", raw_name):
            person = raw_name
        else:
            company = company or raw_name
    mkt_raw = str(b.get("market") or "").strip()
    st = str(b.get("state") or "").strip().upper()
    city = mkt_raw
    if "," in mkt_raw:
        c_part, _, s_part = mkt_raw.rpartition(",")
        city = c_part.strip()
        if not st and len(s_part.strip()) >= 2:
            st = s_part.strip()[:2].upper()
    return person, company, city, st


def refill_partners(
    now: datetime,
    *,
    target: int = 120,
    min_floor: int = 40,
    dry: bool = False,
    ctx: Any = None,
    max_verify: int = 25,
) -> dict[str, int]:
    """Top up partner_outreach_queue.json up to `target` from verified_buyers.json (never falling below `min_floor` when buyers exist)."""
    na = _na()
    now = _aware(now)
    if ctx is None:
        ctx = _context(live=not dry)
    if not hasattr(ctx, "st") or not hasattr(ctx, "emails"):
        return {"eligible_before": 0, "eligible_after": 0, "checked": 0, "verified": 0, "appended": 0, "skipped_dupes": 0, "blocked_state": 0}
    before = partner_queue_depth(ctx, now, target)
    out: dict[str, int] = {
        "eligible_before": before, "eligible_after": before, "checked": 0,
        "verified": 0, "appended": 0, "skipped_dupes": 0, "blocked_state": 0,
    }
    need = max(0, int(target) - before)
    if need <= 0:
        return out
    vb_path = state_dir() / "verified_buyers.json"
    if not vb_path.exists():
        vb_path = ROOT / "state" / "verified_buyers.json"
    raw_vb = na.read_json(vb_path, {}) or {}
    buyers = raw_vb.get("buyers") if isinstance(raw_vb, dict) else raw_vb
    if not isinstance(buyers, list) or not buyers:
        return out
    try:
        from engine import listing_waterfall as lw
        barred = set(lw.BARRED_STATES)
    except Exception:  # noqa: BLE001
        barred = set()
    rules = na.state_rules()
    seen = _seen_sets(ctx)
    existing_to = {str(i.get("to") or "").strip().lower() for i in (na.partner_file().get("items") or []) if isinstance(i, dict)}
    lists = _hold_lists()
    built: list[dict[str, Any]] = []
    verifies_left = int(max_verify)
    for b in buyers:
        if len(built) >= need * 2:
            break
        if not isinstance(b, dict):
            continue
        if b.get("do_not_contact") or b.get("signed_assignable_only"):
            continue
        em = _usable_address(str(b.get("email") or "").strip().lower())
        if not em or em in existing_to:
            out["skipped_dupes"] += 1 if em else 0
            continue
        if _contact_ok(em, seen):
            out["skipped_dupes"] += 1
            continue
        out["checked"] += 1
        person, company, city, state = _split_buyer_row(b)
        if not re.fullmatch(r"[A-Z]{2}", state) or state in barred or state in na.NEVER_NJ or state in rules.blocked:
            out["blocked_state"] += 1
            continue
        verdict = str(b.get("email_verdict") or "").strip()
        if verdict != SAFE:
            if verdict in ("", "None", FAIL_CLOSED) and verifies_left > 0 and not dry:
                verifies_left -= 1
                verdict = verify_email(em)
                if verdict == SAFE:
                    out["verified"] += 1
            if verdict != SAFE:
                continue
        row_in = {
            "contact_name": person,
            "company": company or ("" if person else "Active Investor"),
            "market": city or "your market",
            "state": state,
            "to": em,
            "email": em,
            "email_verdict": SAFE,
            "priority": _num(b.get("priority")) or 100,
        }
        if b.get("phone"):
            row_in["phone"] = str(b["phone"])
        try:
            item = build_partner_item(row_in, source="verified_buyers_refill", now=now)
        except Exception:  # noqa: BLE001
            continue
        shaped, skipped = _shape(item, True, lists)
        if skipped:
            continue
        why_ref = gated_refusal(shaped, ctx, now)
        if not eligible_refusal(why_ref):
            continue
        existing_to.add(em)
        seen["emails"].add(em)
        built.append(item)
        if len(built) >= need:
            break
    if built and not dry:
        res = append_items(built, queue="partners", hold=False)
        out["appended"] = int(res.get("added") or 0)
        out["eligible_after"] = partner_queue_depth(ctx, now, target)
    elif built and dry:
        out["appended"] = len(built)
        out["eligible_after"] = min(target, before + len(built))
    return out


# -- how big a refill is, and how deep the queue is kept (2026-12-04: the daily cold capacity grows past 300 a day) ---------------------
def is_overnight(now: datetime) -> bool:
    """8 PM-8 AM Eastern (OVERNIGHT_HOURS, the orchestrator's NIGHT shift): the hours a refill may add more and pull deeper."""
    t = _aware(now).astimezone(ET)
    hm = (t.hour, t.minute)
    return hm >= OVERNIGHT_HOURS[0] or hm < OVERNIGHT_HOURS[1]


def refill_limits(now: datetime) -> dict[str, Any]:
    """A refill's size by the clock: {"overnight", "max_new", "pull_multiple", "sold_pulls", "provider_calls", "budget_seconds"}.
    By day: the policy's queue.max_new_per_refill, each market's listing pull as it is, SOLD_PULLS_PER_RUN sold pulls,
    PROVIDER_CALLS_PER_RUN listing-provider calls and REFILL_BUDGET_SECONDS. Overnight (is_overnight): queue.overnight_max_new_per_refill
    (never under the day's number, never above MAX_NEW_CAP), each market's listing pull limit x queue.overnight_pull_multiple,
    SOLD_PULLS_PER_RUN x SOLD_PULLS_OVERNIGHT_MULTIPLE, PROVIDER_CALLS_PER_RUN_OVERNIGHT and REFILL_BUDGET_SECONDS_OVERNIGHT.
    refill() applies all but the budget itself, keyed on its own `now`, so the orchestrator's night refills get them too; the budget is
    what the hooks pass (a caller that names its own budget, as the orchestrator does, keeps it). The module's numbers are read at call
    time, so a test may change them."""
    q = policy()["queue"]
    day_new = max(0, min(int(q.get("max_new", FALLBACK_QUEUE["max_new"])), MAX_NEW_CAP))
    if not is_overnight(now):
        return {"overnight": False, "max_new": day_new, "pull_multiple": 1.0, "sold_pulls": int(SOLD_PULLS_PER_RUN),
                "provider_calls": int(PROVIDER_CALLS_PER_RUN), "budget_seconds": int(REFILL_BUDGET_SECONDS)}
    night_new = int(q.get("overnight_max_new_per_refill", QUEUE_KNOBS["overnight_max_new_per_refill"][0]))
    return {"overnight": True, "max_new": max(day_new, min(night_new, MAX_NEW_CAP)),
            "pull_multiple": float(q.get("overnight_pull_multiple", QUEUE_KNOBS["overnight_pull_multiple"][0])),
            "sold_pulls": int(SOLD_PULLS_PER_RUN) * SOLD_PULLS_OVERNIGHT_MULTIPLE,
            "provider_calls": int(PROVIDER_CALLS_PER_RUN_OVERNIGHT), "budget_seconds": int(REFILL_BUDGET_SECONDS_OVERNIGHT)}


def refill_budget_seconds(now: datetime) -> int:
    """The time a hook gives its refill: 60 minutes overnight, 40 by day (refill_limits)."""
    return int(refill_limits(now)["budget_seconds"])


def pull_limit(quota: int, multiple: float = 1.0) -> int:
    """How many candidates a market's listing pull looks for, given its quota in this pass: 4 x the quota and at least 20 (enough to
    rank and to leave some for the leftover backfill), times the overnight pull multiple."""
    return int(math.ceil(max(20, 4 * max(0, int(quota))) * max(1.0, float(multiple))))


def _orchestrator() -> Any:
    """scripts/capacity_orchestrator.py (the 24/7 capacity loop), loaded the way the sender is; raises when it can't be imported."""
    return _script("capacity_orchestrator")


def next_cold_opening(now: datetime) -> datetime:
    """The next cold-window opening AFTER `now`, i.e. the start of the next send day's cold mail: the sender's own next_window_start
    (moved to the following opening while today's window is open: today's capacity is already being spent); the next weekday 9:00 AM ET
    with a sender that has no such helper."""
    na = _na()
    n = _aware(now).astimezone(ET)
    fn = getattr(na, "next_window_start", None)
    if callable(fn):
        t = fn(n)
        return fn(t + timedelta(days=1)) if t <= n else t
    t = n.replace(hour=9, minute=0, second=0, microsecond=0)
    if t <= n:
        t += timedelta(days=1)
    while t.weekday() >= 5:
        t += timedelta(days=1)
    return t


def next_day_capacity(now: datetime) -> int:
    """The mailboxes' cold-send capacity at the next cold-window opening: national_autopilot.account_cap summed over every mailbox
    load_accounts() lists that is neither held (held_mailboxes) nor paused (pause_active) then. Read-only: the sender's state is loaded,
    never written. Partner and buyer notes share these per-mailbox caps with the deal openers; the whole cap is used anyway (the queue is
    sized for the most deal openers the mailboxes could send). Raises on any failure (refill_target turns that into its floor)."""
    na = _na()
    when = next_cold_opening(now)
    st = na.load_state()
    held = set(na.held_mailboxes() or {})
    total = 0
    for account in na.load_accounts():
        if account.id in held or na.pause_active(st, when, account.id):
            continue
        total += max(0, int(na.account_cap(account, st, when)))
    return total


def refill_target(now: datetime) -> dict[str, Any]:
    """How deep the queue is kept, -> {"target", "floor", "next_day_cap", "multiple", "source"}. Read-only: it never writes the sender's
    state or the orchestrator's status file. Whatever the source, queue.target_depth is the floor and queue.target_depth_max the ceiling
    (config/pilot_policy.yaml: "never above target_depth_max"), so a max lowered to save verifier and contact credit binds every hook and
    watch refill.
      "orchestrator"  scripts/capacity_orchestrator.py imports: its own night_target(state, now) = max(NIGHT_FLOOR, NIGHT_MULTIPLE x the
                      next send day's mailbox ceiling) held to those two knobs, so with the shipped knobs (150 / 1000) the hooks and the
                      orchestrator keep the queue to one number. "floor" is the floor that holds (the orchestrator's NIGHT_FLOOR raised to
                      queue.target_depth, never above queue.target_depth_max); multiple and next_day_cap are the orchestrator's
                      NIGHT_MULTIPLE and its ceiling at its next_send_day.
      "capacity"      otherwise: min(queue.target_depth_max, max(queue.target_depth, ceil(queue.capacity_multiple x next_day_capacity))).
      "floor"         any failure on the way: queue.target_depth (next_day_cap None)."""
    now = _aware(now)                                           # a naive time is Eastern, here and in the orchestrator's math
    q = policy()["queue"]
    floor = max(0, int(q.get("target_depth", FALLBACK_QUEUE["target_depth"])))
    multiple = float(q.get("capacity_multiple", QUEUE_KNOBS["capacity_multiple"][0]))
    top = max(1, int(q.get("target_depth_max", QUEUE_KNOBS["target_depth_max"][0])))
    try:
        orch = _orchestrator()
        st = (getattr(orch, "na", None) or _na()).load_state()
        night = int(orch.night_target(st, now))
        return {"target": min(top, max(floor, night)), "floor": min(top, max(floor, int(orch.NIGHT_FLOOR))),
                "next_day_cap": int(orch.ceiling(st, orch.next_send_day(now))), "multiple": float(orch.NIGHT_MULTIPLE),
                "source": "orchestrator"}
    except Exception:                                           # noqa: BLE001 - not installed or broken: this module's own numbers
        pass
    try:
        cap = next_day_capacity(now)
        return {"target": min(top, max(floor, math.ceil(multiple * cap - 1e-9))), "floor": floor, "next_day_cap": cap,
                "multiple": multiple, "source": "capacity"}
    except Exception:                                           # noqa: BLE001 - the sender's state or caps can't be read: the floor
        return {"target": min(top, floor), "floor": floor, "next_day_cap": None, "multiple": multiple, "source": "floor"}


def _verified_comp_arv(uw: Any) -> bool:
    """Did the underwriting value the house from sold comps (comps_arv's renovated or percentile method), never an estimate?"""
    return isinstance(uw, dict) and uw.get("arv_source") in ARV_METHODS and _num(uw.get("arv")) is not None


def refill(now: datetime, *, target_depth: int = 40, max_new: int = 15, live: bool = False, dry: bool = False,
           budget_seconds: float | None = None, ctx: Any = None) -> dict[str, Any]:
    """Top the deal queue up to `target_depth` eligible items (counted up to that depth), at most `max_new` new ones per run (never
    above MAX_NEW_CAP). `live` reads every mailbox's Gmail Sent and checks DNS (Sent unreadable = nothing appended). Before any listing
    is pulled: the underwriter must be installed and our own Touch-1 copy must pass the sender's copy rules (else nothing is sourced,
    so no candidate is ever quarantined for our copy's fault); a market whose state the send gate refuses today is skipped.
    `dry` writes nothing of this module's own (queues, holds, the SMS / quarantine lists, the ZIP cursor, budget claims) and makes no
    paid search; the lookups it still makes (listings, enrichment, e-mail verification) fill their own caches as usual, and a refusal
    from the listing provider is still remembered for its pause (honoring a refusal is not optional).
    Each candidate's ARV is the after-repair value from sold comps (_underwrite through SoldComps: one sold pull per ZIP per run, cached
    SOLD_CACHE_DAYS, never cached by a dry run); a listing that reads as a finished house is counted "retail" before any lookup is spent
    on it, and a house with no comps value (or 2-4 units) is "needs_comps" and is tried again on a later run.
    Returns counts only (each candidate lands in one of them): {eligible_before, sourced, enriched, blocked, retail, not_viable,
    needs_comps, appended, sms_only, quarantined, eligible_after, budget, markets_gated, duplicates, stopped, no_contact, unverified,
    sms_refused, held_back, errors, arv_comps (houses priced from sold comps), sold_pulls (provider requests for sold comps this run),
    sold_neighbor_pulls (of those, a neighbouring ZIP's), sold_cache_hits (ZIPs served from the ledger's cache), sold_failed (pulls that
    returned nothing), sold_incomplete (pulls cut short), sold_skipped (pulls not made: the deadline, the caps, a provider stop, robots),
    sold_fail_kinds / sold_skip_kinds (exception names / skip reasons, only when there were any), provider (refused | robots |
    rate_limited | failing | paused, when the provider was stopped), excluded_area (an Ohio point-of-sale suburb, dropped before any
    lookup), contact_lookups / contact_found (agent-contact lookups started / SAFE addresses they found), contact_spent_<provider> (paid
    calls those lookups claimed), contact_paced_<provider> (calls the refill's daily share refused: refill_pacing), contact_lookup_reused
    (a SAFE address an earlier lookup found, used again: lookup_memo), contact_lookup_skipped_dry / _cap / _time / _verifier / _recent (a
    lookup not started: a dry run, the per-run cap, under 120 s left, the e-mail verifier failed earlier in this run, looked up inside its
    retry window), verifier_unavailable (the verifier could not answer for the listing's own address, or for the address its last lookup
    found: held for a later run, nothing written), sms_upgraded (an agent's pending texts marked upgraded when a found address moved them to
    e-mail), rentcast_candidates (RentCast top-up candidates added to a thin or paused market), overnight (0 | 1), max_new (the run's
    effective cap), provider_calls / provider_call_limit (listing-provider calls made / allowed this run), provider_ceiling_hit (1 when
    the ceiling stopped a call), markets_worked (markets given room this run), spillover_markets / spillover_appended (tier 3 markets
    worked / items they added), ...}.
    A broken sold pull never looks like a thin market.
    Markets (2026-12-04): the first pass works the tier 1-2 markets, tier 1 first, with refill_quotas (a market whose quota is 0 is not
    pulled, not one request spent on it), then the leftover backfill from the candidates already pulled; a tier 1-2 market the first pass
    gave no room (a very small room) is pulled next with the room left. Only then, with room and time left, the spillover (tier 3)
    markets are pulled with refill_quotas(left, spillover=True), under their own price band and days on the market (screen_numbers), with
    no RentCast top-up, and only a house valued from sold comps (_verified_comp_arv) is appended. Candidates inside a market likeliest
    close first (rank_candidates).
    Overnight (8 PM-8 AM ET, is_overnight; refill_limits): max_new is raised to queue.overnight_max_new_per_refill, each market's pull limit
    is x queue.overnight_pull_multiple and the sold pulls doubled. Every run holds a hard ceiling on listing-provider calls
    (provider_call_ceiling: PROVIDER_CALLS_PER_RUN, PROVIDER_CALLS_PER_RUN_OVERNIGHT) on top of the provider's own throttle; the first
    refusal or rate limit still stops it. `budget_seconds` is the caller's (the hooks pass refill_budget_seconds).
    An agent whose phone asked us to stop (do_not_contact_phones) is "stopped" before any lookup, e-mail or text; nobody is texted while
    the same agent is being e-mailed (a found address already queued or sent, or one this run appended: "duplicates").
    `ctx`: a sender Context already built for this run (the watch child reuses the one its depth count read Gmail Sent for)."""
    na = _na()
    now = _aware(now)
    started = time.monotonic()
    deadline = started + float(budget_seconds) if budget_seconds else None
    counts: dict[str, Any] = {"eligible_before": 0, "sourced": 0, "enriched": 0, "blocked": 0, "not_viable": 0, "needs_comps": 0,
                              "appended": 0, "sms_only": 0, "quarantined": 0, "eligible_after": 0, "budget": {},
                              "duplicates": 0, "stopped": 0, "no_contact": 0, "unverified": 0, "sms_refused": 0, "held_back": 0, "errors": 0,
                              "retail": 0, "arv_comps": 0, "sold_pulls": 0, "sold_neighbor_pulls": 0, "sold_cache_hits": 0, "sold_failed": 0,
                              "sold_incomplete": 0, "sold_skipped": 0, "excluded_area": 0, "contact_lookups": 0, "contact_found": 0,
                              "verifier_unavailable": 0, "dry": dry}
    limits = refill_limits(now)                                 # by day or overnight (8 PM-8 AM): the size of this run, keyed on its `now`
    overnight = bool(limits["overnight"])
    counts["overnight"] = int(overnight)
    if ctx is None:
        try:
            ctx = _context(live)
        except SentUnreadable:
            counts["error"] = "sent_unreadable"
            counts["budget"] = budget_status(now)
            return counts
    lists = _hold_lists()
    # Overnight the caller's max_new is raised to the overnight number (a caller's room still ends at its target_depth), never past the cap.
    target = max(0, int(target_depth))
    cap_new = max(0, min(max(int(max_new), int(limits["max_new"])) if overnight else int(max_new), MAX_NEW_CAP))
    counts["max_new"] = cap_new
    eligible = eligible_depth(ctx, now, target)
    counts["eligible_before"] = counts["eligible_after"] = eligible
    room = max(0, min(cap_new, target - eligible))
    if room <= 0:
        counts["budget"] = budget_status(now)
        return counts
    if not _underwriter_ready():
        counts["error"] = "underwriter_unavailable"              # nothing could be called viable: no listing is pulled for nothing
        counts["budget"] = budget_status(now)
        return counts
    pol = policy()
    why_copy = _copy_preflight(list(pol["markets"].values()))
    if why_copy:                                                # our own copy would fail the sender: never burn a candidate on it
        counts["error"] = why_copy
        counts["budget"] = budget_status(now)
        return counts
    seen = _seen_sets(ctx)
    markets = [m for m in pol["markets"].values() if not _market_gated(m)]
    counts["markets_gated"] = len(pol["markets"]) - len(markets)
    from engine import bandit_optimizer
    learned = bandit_optimizer.scores()
    if learned and markets:
        favored = bandit_optimizer.choose(markets,key=lambda m:str(m.get("city") or m.get("key") or "").lower(),seed=now.isoformat()[:13],values=learned)
        markets.sort(key=lambda m:m != favored)
    markets.sort(key=market_tier)                               # tier 1 first; a stable sort keeps the file's order within a tier
    first_pass = [m for m in markets if not spillover(m)]       # tiers 1-2
    spill_pass = [m for m in markets if spillover(m)]           # tier 3: only the room tiers 1-2 leave
    pulled: set[str] = set()                                    # markets asked this run: none is pulled twice
    new_count = 0
    sold = SoldComps(now, dry=dry, deadline=deadline, markets=pol["markets"], pull_cap=limits["sold_pulls"])
    today = now.astimezone(ET).date()
    lookup_cap = contact_lookup_cap()
    lookups = {"made": 0}
    flags = {"verifier_down": False}                            # the e-mail verifier could not answer this run: no more lookups
    density = buyer_density(refresh=True)                       # once per run: every item and the pre-scoring use the same table

    phase: dict[str, float | None] = {"until": None}           # v7.0c: the first pass's own end (SPILLOVER_RESERVE of the run is kept back)

    def out_of_time() -> bool:
        now_m = time.monotonic()
        return (deadline is not None and now_m > deadline) or (phase["until"] is not None and now_m > phase["until"])

    def process(c: dict[str, Any]) -> str:
        nonlocal new_count
        if FREE_CONTACT_FALLBACK and not dry:
            learn_office_domain(c, now)                         # v7.0c: every listing, duplicates too, teaches its brokerage's domain
        if excluded_area(c):                                    # an Ohio point-of-sale suburb: nothing looked up, spent or written
            return "excluded_area"
        try:
            from engine import listing_waterfall as lw
            if lw.is_barred_or_garbage(c, now):
                return "blocked"
        except Exception:  # noqa: BLE001
            pass
        st_key = na.normalize_street(c.get("street"))
        if not st_key or st_key in seen["streets"]:
            return "duplicates"
        if ctx.street_seen({"street": c.get("street"), "street_key": st_key, "state": c.get("state"), "zip": c.get("zip"),
                            "city": c.get("city"), "county_fips": c.get("county_fips")}):
            seen["streets"].add(st_key)                         # written about already (any mailbox's Sent, our records): before any lookup
            return "duplicates"
        to0 = _usable_address(str(c.get("agent_email") or ""))
        if to0:
            why = _contact_ok(to0, seen)
            if why:
                return why
        p10 = na.gv.norm_phone(c.get("agent_phone")) or ""
        if p10 and p10 in seen["phones_stop"]:
            return "stopped"                                    # the agent asked us to stop (a texted STOP): no lookup, no e-mail, no text
        if subject_reads_retail(c.get("description")) and not _has_stale_or_cut_signal(c):
            return "retail"                                     # a finished house is no wholesale deal: no enrichment, no comps, no lookup
        pdata: dict[str, Any] | None = None
        try:
            remaining = (deadline - time.monotonic()) if deadline is not None else ENRICH_SECONDS
            pdata = _enrich({"street": c["street"], "city": c["city"], "state": c["state"], "zip": c["zip"], "county_fips": c.get("county_fips") or None,
                             "beds": c.get("beds"), "units": c.get("units")}, max(5.0, min(ENRICH_SECONDS, remaining)))
        except Exception:                                       # noqa: BLE001 - enrichment is optional; the refill goes on without it
            pdata = None
        if pdata is not None:
            counts["enriched"] += 1
        parcel = (pdata or {}).get("parcel") or {}
        try:
            why = (pdata or {}).get("block_reason") or _pilot_block(owner_name=parcel.get("owner_entity"), owner_kind=parcel.get("owner_kind"),
                                                                    listing_text=c.get("description"), flags=(c.get("raw") or {}).get("flags"),
                                                                    parcel_id=parcel.get("parcel_id"))
        except Exception:                                       # noqa: BLE001 - a broken block check fails closed
            why = "block_check_failed"
        if why:
            return "blocked"
        verdict_uw, uw = _underwrite(c, pdata, sold=sold, today=today)
        if isinstance(uw, dict) and uw.get("arv_source") in ARV_METHODS:
            counts["arv_comps"] += 1
        if verdict_uw != "ok":
            return {"needs_comps": "needs_comps", "not_viable": "not_viable"}.get(verdict_uw, "errors")
        home = (pol["markets"].get(_market_key(c.get("market"))) if c.get("market") else None) or _market_of_zip(pol, c.get("zip"))
        if spillover(home) and not _verified_comp_arv(uw):
            return "needs_comps"                                # a spillover house only on a value from sold comps, never an estimate
        email, verdict = to0, None
        if email:
            verdict = verify_email(email)
            if verdict == FAIL_CLOSED:
                # The verifier could not answer at all (every provider out of credit, unfunded or unreachable): the listing's own address
                # may well be safe, and no address a lookup found could be verified either. Nothing is spent or written (no lookup, no text,
                # no quarantine): a later run verifies it again. Every later lookup of this run is skipped too.
                flags["verifier_down"] = True
                seen["streets"].add(st_key)
                return "verifier_unavailable"
        found_meta: dict[str, Any] = {}
        res: dict[str, Any] | None = None
        reused = False
        if verdict in LOOKUP_VERDICTS and p10 and p10 in seen["emailed_phones"]:
            seen["streets"].add(st_key)                         # this agent is being e-mailed already at an address a lookup found: another
            return "duplicates"                                 # cold e-mail would be a second one (no lookup bought, never a text on top)
        if verdict in LOOKUP_VERDICTS and _personal_name(c.get("agent_name")):
            # The catch-all lever: an address of the SAME agent off the brokerage's catch-all domain (webmail, their own site), found by
            # engine.contact_enrichment. Only a SAFE_TO_EMAIL answer is ever used; anything else routes exactly as before (the listing's
            # own address: texts when there is a phone, quarantine when it is invalid, else skipped). A listing looked up inside its retry
            # window is never looked up again (lookup_memo): a SAFE address that lookup found is used again (verified again, free from the
            # verifier's cache), and a lookup that found none routes the listing as before.
            memo = lookup_memo(c, now)
            reuse = _memo_answer(memo) if memo is not None else None
            if reuse is not None:
                counts["contact_lookup_reused"] = counts.get("contact_lookup_reused", 0) + 1
                if reuse["verdict"] == FAIL_CLOSED:
                    flags["verifier_down"] = True               # the address the last lookup found can't be checked now: kept for a later
                    seen["streets"].add(st_key)                 # run, never turned into a text on a non-answer
                    return "verifier_unavailable"
                res, reused = reuse, True
            elif dry:
                counts["contact_lookup_skipped_dry"] = counts.get("contact_lookup_skipped_dry", 0) + 1
            elif (FREE_CONTACT_FALLBACK and lookups["made"] >= lookup_cap and lookups.get("free", 0) < FREE_LOOKUPS_PER_REFILL
                  and not flags["verifier_down"] and not verifier_down()
                  and (_office_domain(c) or roster_domains_for(c, now) or _lookup_gemini_enabled())
                  and not (deadline is not None and deadline - time.monotonic() < CONTACT_LOOKUP_MIN_SECONDS)):
                # v7.0c / v7.7: once paid search cap is reached, allow free roster + Paid Tier 1 Gemini search grounding fallback.
                lookups["free"] = lookups.get("free", 0) + 1
                counts["contact_lookups_free"] = counts.get("contact_lookups_free", 0) + 1
                res = find_agent_contact(c, exclude=lookup_exclusions(to0, verdict, seen), now=now, free_only=(not _lookup_gemini_enabled()))
                for provider, n in sorted((res.get("spent") or {}).items()):
                    if re.fullmatch(r"[a-z0-9_]{1,30}", str(provider)) and isinstance(n, (int, float)) and not isinstance(n, bool) and n > 0:
                        counts[f"contact_spent_{provider}"] = counts.get(f"contact_spent_{provider}", 0) + int(n)
                if res.get("verdict") == SAFE:
                    _remember_lookup(c, res, now, verifier_failed=False)
                    counts["contact_found_free"] = counts.get("contact_found_free", 0) + 1
                else:
                    seen["streets"].add(st_key)
                    counts["contact_lookup_skipped_cap"] = counts.get("contact_lookup_skipped_cap", 0) + 1
                    return "held_back"
            elif lookups["made"] >= lookup_cap or (deadline is not None and deadline - time.monotonic() < CONTACT_LOOKUP_MIN_SECONDS):
                # Deferred, never texted: a street in the text queue is never looked up again (_seen_sets), so routing it now would cost the
                # agent their e-mail lookup for good. A later run (the hourly watch, the next off-hours refill) looks it up; the listing
                # becomes a text only once a real lookup found no SAFE address (lookup_memo), or when there is no person to look up.
                key = "contact_lookup_skipped_cap" if lookups["made"] >= lookup_cap else "contact_lookup_skipped_time"
                counts[key] = counts.get(key, 0) + 1
                seen["streets"].add(st_key)
                return "held_back"
            elif flags["verifier_down"] or verifier_down():     # nothing found now could be verified SAFE: no money spent, kept for later
                counts["contact_lookup_skipped_verifier"] = counts.get("contact_lookup_skipped_verifier", 0) + 1
                flags["verifier_down"] = True
                seen["streets"].add(st_key)
                return "verifier_unavailable"
            elif memo is not None and not (_lookup_gemini_enabled() and not memo.get("gemini_grounded")):
                counts["contact_lookup_skipped_recent"] = counts.get("contact_lookup_skipped_recent", 0) + 1
            else:
                lookups["made"] += 1
                counts["contact_lookups"] += 1
                fails_before = verifier_fail_count()
                with refill_pacing() as paced:                  # each search provider held to the refill's daily share
                    res = find_agent_contact(c, exclude=lookup_exclusions(to0, verdict, seen), now=now)
                verifier_failed = verifier_fail_count() > fails_before
                if verifier_failed:
                    flags["verifier_down"] = True               # a candidate could not be verified: the rest of this run looks up nothing
                _remember_lookup(c, res, now, verifier_failed=verifier_failed)
                for provider, n in sorted(paced.items()):
                    if re.fullmatch(r"[a-z0-9_]{1,30}", str(provider)) and n > 0:
                        counts[f"contact_paced_{provider}"] = counts.get(f"contact_paced_{provider}", 0) + int(n)
                for provider, n in sorted((res.get("spent") or {}).items()):
                    if re.fullmatch(r"[a-z0-9_]{1,30}", str(provider)) and isinstance(n, (int, float)) and not isinstance(n, bool) and n > 0:
                        counts[f"contact_spent_{provider}"] = counts.get(f"contact_spent_{provider}", 0) + int(n)
        ans: dict[str, Any] = res or {}
        found = _usable_address(str(ans.get("email") or ""))
        if found:
            why = _contact_ok(found, seen)
            if why == "stopped":
                return why                                      # another spelling of an address that asked us to stop: no e-mail, no text
            if found in seen["mailed"]:
                seen["streets"].add(st_key)                     # this agent is being e-mailed already (another listing, a send on record):
                return "duplicates"                             # never a second cold e-mail, never a text on top of the e-mail
            if why is None and ans.get("verdict") == SAFE:
                email, verdict = found, SAFE
                found_meta = {"email_source": str(ans.get("source") or ""), "email_evidence_url": str(ans.get("evidence_url") or ""),
                              "email_found_at": str(ans.get("found_at") or "") or now.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")}
                if not reused:
                    counts["contact_found"] += 1                # found by this run's lookup (a reused one is contact_lookup_reused)
        phone = c.get("agent_phone") or ""
        route = route_contact(email or None, verdict, phone or None)
        seen["streets"].add(st_key)
        if route == "sms" and p10 and p10 in seen["emailed_phones"]:
            return "duplicates"                                 # this run moved this agent to e-mail (a found address): no text on top
        if route == "skip":
            return "unverified" if email else "no_contact"
        if route == "quarantine":
            row = {"to": email, "street": c["street"], "city": c["city"], "state": c["state"], "zip": c["zip"], "reason": "invalid_email",
                   "scope": "address", "verdict": verdict, "source": SOURCE, "listing_id": c.get("listing_id")}
            if not dry:
                counts["quarantined"] += quarantine_add([row])["added"]
            else:
                counts["quarantined"] += 1
            seen["emails"].add(email)
            return "routed"
        if route == "sms":
            row = _sms_row(c, "catch_all" if verdict == CATCH_ALL else ("unverified" if email else "no_email"), email or None)
            if row is None:
                return "sms_refused"
            if not dry:
                counts["sms_only"] += sms_queue_add([row])["added"]
            else:
                counts["sms_only"] += 1
            return "routed"
        cand = {**c, "agent_email": email, "email_verdict": verdict, **found_meta}
        lookup_failed = False
        if _thin(cand.get("raw")):
            look = listing_lookup(c["street"], c["city"], c["state"], c["zip"])   # an error or no record: it goes on without the audit
            audit = look.get("audit") if isinstance(look, dict) and look.get("status") == "ok" else None
            lookup_failed = not isinstance(look, dict) or look.get("status") == "error"
            if isinstance(audit, dict):
                cand.update(office=audit["office"], broker=audit["broker"], raw=audit["raw"])
        try:
            item = build_deal_item(cand, source=SOURCE, id_prefix=ID_PREFIX, now=now, public_data=pdata, underwriting=uw, buyer_density=density)
        except Exception:                                       # noqa: BLE001 - copy or shape trouble: never queued
            return "errors"
        shaped, skipped = _shape(item, False, lists)
        why_ref = ("permanent", "on the queue's skip list") if skipped else gated_refusal(shaped, ctx, now)
        if not eligible_refusal(why_ref):
            if why_ref and why_ref[0] == "permanent" and site_unverified(str(why_ref[1])):
                seen["emails"].add(email)                       # not again THIS run (each try can wait out the site's time box) ...
                return "held_back"                              # ... but nothing is written: the next run asks the site again
            if why_ref and why_ref[0] == "permanent" and lookup_failed and _MISSING_EVIDENCE.search(str(why_ref[1])):
                seen["emails"].add(email)                       # the listing record could not be read (a paused or failing provider): the
                return "held_back"                              # gate's "no evidence" is ours, not the listing's; the next run asks again
            if why_ref and why_ref[0] == "permanent":
                row = {"to": email, "street": c["street"], "city": c["city"], "state": c["state"], "zip": c["zip"],
                       "reason": f"refusal: {str(why_ref[1])[:160]}", "scope": refusal_scope(str(why_ref[1])), "source": SOURCE,
                       "listing_id": c.get("listing_id")}
                if not dry:
                    counts["quarantined"] += quarantine_add([row])["added"]
                else:
                    counts["quarantined"] += 1
                seen["emails"].add(email)
                return "routed"
            return "held_back"
        seen["emails"].add(email)
        seen["mailed"].add(email)
        if found_meta and p10:
            seen["emailed_phones"].add(p10)                     # moved to e-mail by a found address: no later listing of this run texts them
        if dry:
            counts["appended"] += 1
            new_count += 1
            return "routed"
        added = append_items([item], queue="deals", hold=False)["added"]
        counts["appended"] += added
        new_count += added
        if not added:
            return "duplicates"
        if found_meta:
            # Nobody gets both a text and an e-mail: this agent's pending hand-sent texts (by phone, or by the listing's own catch-all
            # address) and the texts about this house at its place are marked upgraded.
            try:
                counts["sms_upgraded"] = counts.get("sms_upgraded", 0) + sms_queue_mark_upgraded(
                    phone=p10 or None, email=to0 or None, street=c.get("street"), zip_code=c.get("zip"), city=c.get("city"),
                    state=c.get("state"), reason="upgraded_to_email", now=now)
            except Exception:                                   # noqa: BLE001 - the e-mail is queued already; the text is left to the operator
                counts["sms_upgrade_errors"] = counts.get("sms_upgrade_errors", 0) + 1
        return "routed"

    zip_stats: dict[str, list[int]] = {}                       # v7.0d: per ZIP [candidates seen, duplicates] this run
    recovery_seen_this_run: set[str] = set()

    def take(c: dict[str, Any]) -> None:
        try:
            code = process(c)
        except Exception:                                       # noqa: BLE001 - one candidate failing (a lock timeout, a helper) never stops the run
            code = "errors"
        if code in counts and code not in ("appended", "sms_only", "quarantined"):
            counts[code] += 1
        if not dry and code in ("needs_comps", "no_contact", "unverified", "verifier_unavailable", "held_back", "errors", "blocked", "stopped", "not_viable", "retail"):
            with contextlib.suppress(Exception):
                from engine import lead_recovery_queue as lrq
                res_rq = lrq.enqueue(c, code, detail=f"refill:{code}", source=SOURCE, now=now)
                if res_rq.get("key"):
                    recovery_seen_this_run.add(res_rq["key"])
        z = _zip5(c.get("zip"))
        if z:
            st = zip_stats.setdefault(z, [0, 0])
            st[0] += 1
            st[1] += code == "duplicates"

    def work(ms: list[dict[str, Any]], quotas: dict[str, int], *, topup: bool, skip: frozenset[str] = frozenset()) -> None:
        """One pass over these markets: each takes up to its quota (a market with none is not pulled: no request is spent on it), then
        the leftover room goes to the candidates this pass pulled, market by market in the same order, best first. `skip` (v7.0d): ZIPs
        whose recent pulls were mostly duplicates; a market whose every ZIP is in it is passed over whole (no top-up is bought for it)."""
        pending: dict[str, list[dict[str, Any]]] = {}
        for m in ms:
            if new_count >= room or out_of_time():              # a paused Realtor.com no longer ends the loop: RentCast may still top up
                break
            quota = int(quotas.get(m["key"]) or 0)
            if quota <= 0 or m["key"] in pulled:
                continue
            pulled.add(m["key"])
            mzips = {str(z) for z in (m.get("zips") or [])}
            if skip and mzips and mzips <= skip:
                counts["dup_markets_skipped"] = counts.get("dup_markets_skipped", 0) + 1
                continue
            cands: list[dict[str, Any]] = []
            if not provider_blocked():
                try:
                    cands = pull_listings(m["key"], limit=pull_limit(quota, limits["pull_multiple"]), deadline=deadline,
                                          advance_cursor=not dry, use_cache=True, store=not dry, stats=counts, skip_zips=skip)
                except Exception:                               # noqa: BLE001 - one market failing never stops the others
                    counts["errors"] += 1
                    cands = []
            # RentCast tops up a thin or paused tier 1-2 market only (never a spillover market), and never a paid pull the run has no time to work
            if topup and not out_of_time() and (len(cands) < RENTCAST_THIN or provider_blocked() or provider_day_left() <= 0):
                extra = rentcast_topup(m, now=now, dry=dry, reason="paused" if provider_blocked() else "thin")
                have = {_addr_key(c.get("street"), c.get("zip")) for c in cands}
                for c in extra:
                    if screen_candidate(c, pol, now=now, market=m):     # the listing screen's exclusions hold for this supply too
                        counts["rentcast_screened_out"] = counts.get("rentcast_screened_out", 0) + 1
                        continue
                    c = {**c, "units": candidate_units(c)}      # a multi-family with no stated count is 2 units (never priced as a house)
                    k = _addr_key(c.get("street"), c.get("zip"))
                    if k and k not in have:
                        have.add(k)
                        cands.append(c)
                        counts["rentcast_candidates"] = counts.get("rentcast_candidates", 0) + 1
            # Multi-source fallback waterfall (Redfin Firecrawl/Apify + Tavily/Serper) when HomeHarvest+RentCast are thin/paused/capped
            if not out_of_time() and (len(cands) < RENTCAST_THIN or provider_blocked() or provider_day_left() <= 0):
                try:
                    from engine import listing_waterfall as lw
                    fb_cands = lw.pull_fallback_listings(m, pol, now=now, limit=max(10, quota * 2), dry=dry, stats=counts, include_rentcast=False)
                    have = {_addr_key(c.get("street"), c.get("zip")) for c in cands}
                    for c in fb_cands:
                        if screen_candidate(c, pol, now=now, market=m):
                            continue
                        c = {**c, "units": candidate_units(c)}
                        k = _addr_key(c.get("street"), c.get("zip"))
                        if k and k not in have:
                            have.add(k)
                            cands.append(c)
                            counts["waterfall_candidates"] = counts.get("waterfall_candidates", 0) + 1
                except Exception:  # noqa: BLE001
                    pass
            cands = rank_candidates(cands, density=density, now=now)   # the likeliest closes take the quota and the contact lookups first
            counts["sourced"] += len(cands)
            sold.note_points(cands)                             # where this run's listings sit: how a neighbouring ZIP is known to be near
            taken = 0
            rest: list[dict[str, Any]] = []
            for c in cands:
                if new_count >= room or out_of_time() or taken >= quota:
                    rest.append(c)
                    continue
                before = new_count
                take(c)
                taken += new_count - before
            pending[m["key"]] = rest
        for m in ms:                                            # leftover room: the other candidates this pass pulled, best first
            for c in pending.get(m["key"], []):
                if new_count >= room or out_of_time():
                    break
                take(c)

    with provider_call_ceiling(limits["provider_calls"]) as calls:
        # v7.0c (2026-12-11: 356 listings pulled, 329 duplicates, 0 added; the 17 spillover markets never got a turn): the tier 1-2 pass
        # may use only (1 - SPILLOVER_RESERVE) of this run's provider calls, of the rolling day's calls left and of the run's time, so the
        # spillover markets are always pulled with the rest even when tiers 1-2 are mostly listings we already have.
        # v7.0d: the tier 1-2 pass runs in the "core" lane, which leaves SPILLOVER_DAY_SHARE of the ROLLING day to the spillover lane
        # (spill_hold); every other live run pulls the spillover markets first; tier 1-2 ZIPs whose last pull was mostly duplicates are
        # passed over for DUP_SKIP_HOURS.
        reserve = spillover_reserve() if spill_pass else 0.0
        core_lane = "core" if spill_pass and spillover_day_share() > 0 else None
        skip = dup_skip_zips(now) if not dry else frozenset()
        seq = refill_turn_seq(dry) if (spill_pass and SPILLOVER_ALTERNATE) else 0
        spill_first = bool(spill_pass) and spill_first_turn(seq)
        if spill_first:
            counts["spillover_first"] = 1
        if skip:
            counts["dup_zips_active"] = len(skip)

        def spill_ok() -> bool:
            from engine import anthropic_client as ac
            has_fallback = (ac.gemini_paid_tier1() and ac.gemini_paid_room(now) > 0.15) or bool(_env_key("RENTCAST_API_KEY"))
            with provider_lane("spill"):
                return (new_count < room and not out_of_time() and (not provider_blocked() or has_fallback)
                        and provider_day_left() > 0 and provider_calls_left() > 0)

        def run_spill() -> None:
            if spill_ok():
                before_spill, before_pulled = new_count, len(pulled)
                ordered = rotate_spillover(spill_pass, now)
                quotas = refill_quotas(room - new_count, [m["key"] for m in ordered], spillover=True)
                if SPILLOVER_ROTATE:                            # v7.0c: every spillover market is asked (its leftovers backfill)
                    quotas = {m["key"]: max(1, int(quotas.get(m["key"]) or 0)) for m in ordered}
                with provider_lane("spill"):
                    work(ordered, quotas, topup=False)
                counts["spillover_markets"] = len(pulled) - before_pulled
                counts["spillover_appended"] = new_count - before_spill
            else:
                with provider_lane("spill"):
                    counts["spillover_skipped"] = ("room" if new_count >= room else "time" if out_of_time() else "provider_blocked"
                                                   if provider_blocked() else "day_budget" if provider_day_left() <= 0 else "run_calls")

        def run_core(share: float) -> None:
            full_limit, hit_before = calls["limit"], calls["hit"]
            with provider_lane(core_lane):
                if share > 0:
                    room_calls = provider_day_left()
                    if full_limit is not None:
                        room_calls = min(room_calls, max(0, int(full_limit) - int(calls["used"])))
                    calls["limit"] = int(calls["used"]) + int(room_calls * (1.0 - share))
                    if deadline is not None:
                        phase["until"] = time.monotonic() + max(0.0, deadline - time.monotonic()) * (1.0 - share)
                work(first_pass, refill_quotas(room - new_count, [m["key"] for m in first_pass]), topup=True, skip=skip)
                later = [m for m in first_pass if m["key"] not in pulled]   # tier 1-2 markets the first pass gave no room (a very small room)
                if later and new_count < room and not out_of_time():
                    work(later, refill_quotas(room - new_count, [m["key"] for m in later]), topup=True, skip=skip)
                if _DAY.get("hit") and core_lane:
                    counts["core_day_hold_hit"] = 1
            if share > 0:                                       # the kept-back share opens again
                if calls["hit"] and not hit_before:
                    counts["first_pass_call_share_hit"] = 1
                calls["limit"], calls["hit"], phase["until"] = full_limit, hit_before, None

        if spill_first:
            run_spill()
            run_core(0.0)                                       # the spillover markets went first: tiers 1-2 take what is left
        else:
            run_core(reserve)
            if spill_pass:
                run_spill()
        counts.update(provider_calls=int(calls["used"]), provider_call_limit=int(calls["limit"] or 0))
        if calls["hit"]:
            counts["provider_ceiling_hit"] = 1
    counts["markets_worked"] = len(pulled)
    if not dry and zip_stats:
        dres = dup_skip_update(zip_stats, now)
        if dres["flagged"]:
            counts["dup_zips_flagged"] = dres["flagged"]
    counts.update(sold_pulls=sold.pulls, sold_neighbor_pulls=sold.neighbor_pulls, sold_cache_hits=sold.cache_hits,
                  sold_failed=sum(sold.failed.values()), sold_incomplete=sold.incomplete, sold_skipped=sum(sold.skipped.values()))
    fail_kinds = sorted(set(sold.failed) | set(sold.incomplete_kinds))
    if fail_kinds:                                              # exception names only (_exc_kind): never a message, an address or a URL
        counts["sold_fail_kinds"] = ",".join(fail_kinds)
    if sold.skipped:
        counts["sold_skip_kinds"] = ",".join(sorted(sold.skipped))
    stop = provider_stop_code(provider_blocked())
    if stop:
        counts["provider"] = stop
    # v8.3.8: durably resume parked recovery-queue candidates whose ZIP comps arrived or retry window opened.
    # Exclude keys just enqueued during this same refill so nothing is enriched twice inside one pass.
    if not dry and not out_of_time() and new_count < room:
        try:
            from engine import lead_recovery_queue as lrq
            def _recover_one(entry: dict[str, Any]) -> dict[str, Any]:
                if entry.get("key") in recovery_seen_this_run:
                    return {"outcome": entry.get("reason") or "missing_comps", "detail": "deferred_same_pass"}
                if new_count >= room or out_of_time():
                    return {"outcome": entry.get("reason") or "provider_recovered", "detail": "deferred_room_or_time"}
                cand = dict(entry.get("candidate") or {})
                code = process(cand)
                if code == "routed":
                    return {"outcome": "eligible", "detail": "appended_or_routed"}
                if code in ("duplicates",):
                    return {"outcome": "permanent_duplicate", "detail": "already_in_queue_or_sent"}
                return {"outcome": code, "detail": f"recovery:{code}"}
            rec_rep = lrq.drain(now, processor=_recover_one, limit=min(25, max(1, room - new_count)), exclude_keys=recovery_seen_this_run)
            counts["recovery_drained"] = rec_rep["processed"]
            counts["recovery_eligible"] = rec_rep["eligible"]
            counts["recovery_permanent"] = rec_rep["permanent"]
        except Exception:                                       # noqa: BLE001 - recovery never breaks refill
            pass
    if not dry:
        with contextlib.suppress(Exception):
            from engine import lead_recovery_queue as lrq
            counts["recovery_queue"] = lrq.summary_counts(now)
    counts["eligible_after"] = eligible + counts["appended"]
    counts["seconds"] = round(time.monotonic() - started, 1)
    counts["budget"] = budget_status(now)
    return counts


# =============================================================================================================================
# the runner hook
# =============================================================================================================================
def _flat(counts: dict[str, Any], pacing: dict[str, Any] | None, *, prefix: str = "queue_refill") -> str:
    parts = [f"{k}={v}" for k, v in counts.items() if isinstance(v, (int, float, str)) and not isinstance(v, bool)]
    b = counts.get("budget") or {}
    for p in ("hunter", "serper"):
        if isinstance(b.get(p), dict):
            parts.append(f"{p}={b[p].get('used')}/{b[p].get('cap')}")
    if pacing:
        parts += [f"holds_added={len(pacing.get('holds_added') or [])}", f"holds_removed={len(pacing.get('holds_removed') or [])}",
                  f"reserve={'written' if pacing.get('reserve') else 'kept'}"]
    return f"{prefix} " + " ".join(parts)


@contextlib.contextmanager
def _nb_lock(name: str) -> Iterator[bool]:
    """state/<name>, an exclusive flock taken without waiting: True = this process holds it, False = another one does."""
    state_dir().mkdir(parents=True, exist_ok=True)
    fh = open(state_dir() / name, "a+")
    try:
        try:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            yield False
            return
        try:
            yield True
        finally:
            with contextlib.suppress(Exception):
                fcntl.flock(fh, fcntl.LOCK_UN)
    finally:
        fh.close()


@contextlib.contextmanager
def _refill_lock() -> Iterator[bool]:
    """state/.queue_refill.lock, non-blocking: True = this process runs the refill, False = another one (the off-hours hook, the
    business-hours watch or scripts/capacity_orchestrator.py's refill_once) holds it. Two refills never run at once."""
    with _nb_lock(".queue_refill.lock") as mine:
        yield mine


@contextlib.contextmanager
def _hook_lock() -> Iterator[bool]:
    """state/.queue_refill_hook.lock, non-blocking: one off-hours hook at a time (a second copy says so and returns). It is not the refill
    lock, so an orchestrator refill holding that one never stops the hook's other steps (directives, inbox, pacing, ranker, digest)."""
    with _nb_lock(".queue_refill_hook.lock") as mine:
        yield mine


def rerank(now: datetime) -> dict[str, Any]:
    """engine.close_probability.rerank_queue(now), live, over this process's repeat company buyers too (the density build_deal_item scored
    with) -> {"reranked": changed items} or {"rerank_error": <exception name>}. Safe beside a running refill: rerank_queue re-reads and
    writes the queue under the sender's own queue lock, the one append_items takes."""
    try:
        from engine import close_probability as cp
        res = cp.rerank_queue(now, extra_buyers=_repeat_buyer_rows())
        return {"reranked": int(_num((res or {}).get("changed")) or 0)}
    except Exception as exc:                                    # noqa: BLE001 - the ranking is an improvement, never a stop
        return {"rerank_error": type(exc).__name__}


# -- the capacity orchestrator and the cycle start (2026-12-04) ------------------------------------------------------------------------
def orchestrator_status_path() -> Path:
    """state/orchestrator_status.json, the file scripts/capacity_orchestrator.py writes on every tick (ORCHESTRATOR_STATUS_PATH for tests)."""
    return Path(os.environ.get("ORCHESTRATOR_STATUS_PATH") or ROOT / "state" / "orchestrator_status.json")


def _orchestrator_status() -> dict[str, Any] | None:
    """scripts/capacity_orchestrator.py's status file as a mapping; None when it is missing, unreadable or not a mapping (read-only)."""
    try:
        doc = json.loads(orchestrator_status_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return doc if isinstance(doc, dict) else None


def orchestrator_active(now: datetime) -> bool:
    """Is scripts/capacity_orchestrator.py running the refills (wholesale-orchestrator.timer, 10 minutes after each tick ends)? Its status
    file's updated_at (stamped when a tick STARTS) or finished_at (written when it ends: the next tick starts within 10 minutes) is under
    ORCHESTRATOR_FRESH_MINUTES old (a stamp up to 5 minutes ahead of `now` is the same tick), or a tick is still at work: its finished_at is
    older than its updated_at and that tick started under ORCHESTRATOR_TICK_MAX_MINUTES ago (a 35-minute night refill, a night buyer round
    or a blitz round outlasts the 30 minutes, and the hooks must not refill around it). Read-only; a missing, unreadable or stale file = no
    (the hooks then refill themselves, under the refill lock the orchestrator shares)."""
    doc = _orchestrator_status()
    at = _parse_utc(doc.get("updated_at")) if doc else None
    if doc is None or at is None:
        return False
    done = _parse_utc(doc.get("finished_at"))
    n = _aware(now).astimezone(timezone.utc)
    if any(t is not None and timedelta(minutes=-5) <= n - t < timedelta(minutes=ORCHESTRATOR_FRESH_MINUTES) for t in (at, done)):
        return True
    return done is not None and done < at and timedelta(0) <= n - at < timedelta(minutes=ORCHESTRATOR_TICK_MAX_MINUTES)


def orchestrator_wait_until(now: datetime) -> datetime | None:
    """The end of scripts/capacity_orchestrator.py's own refill cooldown, its status file's refill_wait_until (PROVIDER_COOLDOWN, 6 hours,
    after a refill the listing provider refused, rate-limited or failed; SUPPLY_COOLDOWN, 90 minutes, after a refill that added under 3),
    when it is still ahead of `now` (and not more than ORCHESTRATOR_WAIT_MAX_HOURS ahead: no cooldown of its own is that long); else None.
    The hooks wait it out too, even while the orchestrator itself is not running: the same Realtor.com and the same thin ZIPs. Read-only."""
    doc = _orchestrator_status()
    until = _parse_utc(doc.get("refill_wait_until")) if doc else None
    if until is None:
        return None
    n = _aware(now).astimezone(timezone.utc)
    return until if n < until <= n + timedelta(hours=ORCHESTRATOR_WAIT_MAX_HOURS) else None


def _orchestrator_deferral(now: datetime) -> str | None:
    """Why a hook or the watch child leaves the refill to scripts/capacity_orchestrator.py now: "orchestrator" (it is running) or
    "orchestrator_cooldown" (its refill cooldown is still on), else None."""
    if orchestrator_active(now):
        return "orchestrator"
    return "orchestrator_cooldown" if orchestrator_wait_until(now) is not None else None


_COUNT_KEY = re.compile(r"[a-z][a-z0-9_]{0,39}")
_CODE_VALUE = re.compile(r"[A-Za-z][A-Za-z0-9_:-]{0,47}")       # a reason code: a letter first; no space, "@" or "." (no address, no domain)
_CODE_NAME = re.compile(r"[A-Za-z][A-Za-z0-9_]{0,47}")          # the code after the colon of a counted key (research_inbox's "error:OSError")
_COUNT_MAX = 10 ** 9                                            # a count never comes near this; a 10-digit number would be a phone


def _count_value(v: Any) -> int | float | None:
    """A plain count (an int, or a finite float) under _COUNT_MAX, else None; a bool is not a count here."""
    if isinstance(v, bool) or not isinstance(v, (int, float)) or (isinstance(v, float) and not math.isfinite(v)):
        return None
    return v if abs(v) < _COUNT_MAX else None


def _prefixed(prefix: str, res: Any, *, limit: int = 24) -> dict[str, Any]:
    """Another module's counts for the one line, as <prefix>_<key>, at most `limit` of them and error keys first (the limit never drops
    one): numbers (a bool as 0 / 1, never one of 10 digits) and short reason codes only. Two shapes another module counts its failures
    in are read too: an error key "<name>:<Code>" holding a count (research_inbox's "error:RuntimeError": 1) as <prefix>_<name>=<Code>, and
    a mapping of counts under an error key (priority_directives' "errors": {code: n}) as their total. Any other "<name>:<value>" key,
    nested value, list or free text is left out, so no contact, address or message can ride along."""
    out: dict[str, Any] = {}
    if not isinstance(res, dict):
        return out
    for k, v in sorted(res.items(), key=lambda kv: "error" not in str(kv[0]).lower()):    # stable: else the module's own order
        if len(out) >= limit:
            break
        name, colon, code = str(k).strip().partition(":")
        key = name.lower()
        dest = f"{prefix}_{key}"
        if not _COUNT_KEY.fullmatch(key) or dest in out:
            continue
        n = _count_value(v)
        if colon:                                               # only an error's code (an exception name), never another key's value
            if "error" in key and n is not None and n > 0 and _CODE_NAME.fullmatch(code):
                out[dest] = code
        elif isinstance(v, bool):
            out[dest] = int(v)
        elif n is not None:
            out[dest] = n if isinstance(n, int) else round(n, 2)
        elif isinstance(v, str) and _CODE_VALUE.fullmatch(v):
            out[dest] = v
        elif isinstance(v, dict) and v and "error" in key:
            parts = [_count_value(x) for x in v.values()]
            if all(isinstance(x, int) and x >= 0 for x in parts):
                out[dest] = sum(parts)                          # the total only: the codes stay in that module's own report
    return out


def cycle_start(now: datetime) -> dict[str, Any]:
    """The first two steps of every refill cycle (the off-hours hook and the business-hours watch child), before any seller sourcing:
    engine.priority_directives.run_cycle (a P1 buyer blitz goes first; it paces itself), then engine.research_inbox.process_inbox (the
    research packs dropped in its inbox). Each is imported only here; an ImportError or any exception is a short code (blitz_error /
    inbox_error = the exception's name) and never stops the refill. -> their counts as blitz_<key> / inbox_<key> (_prefixed)."""
    now = _aware(now)
    out: dict[str, Any] = {}
    try:
        from engine import priority_directives as pd
        out.update(_prefixed("blitz", pd.run_cycle(now, budget_seconds=DIRECTIVES_BUDGET_SECONDS)))
    except (Exception, SystemExit) as exc:                      # noqa: BLE001 - a broken or missing step never stops the refill
        out["blitz_error"] = type(exc).__name__
    try:
        from engine import research_inbox as ri
        out.update(_prefixed("inbox", ri.process_inbox(now, budget_seconds=INBOX_BUDGET_SECONDS)))
    except (Exception, SystemExit) as exc:                      # noqa: BLE001
        out["inbox_error"] = type(exc).__name__
    return out


def _sizing_counts(target: dict[str, Any], limits: dict[str, Any]) -> dict[str, Any]:
    """The one line's sizing: target=, target_source=, next_day_cap= ("-" when it could not be read) and overnight=0|1."""
    cap = target.get("next_day_cap")
    return {"target": int(target["target"]), "target_source": str(target.get("source") or ""),
            "next_day_cap": int(cap) if isinstance(cap, int) and not isinstance(cap, bool) else "-", "overnight": int(bool(limits["overnight"]))}


def _hook_refill(now: datetime) -> dict[str, Any]:
    """The off-hours hook's refill step: deferred while scripts/capacity_orchestrator.py is running (it refills by capacity itself) or its
    refill cooldown is on (refill_deferred=orchestrator_cooldown: after a refusal, a 429 or a failing provider, or a thin refill), else a
    live refill to refill_target inside refill_budget_seconds under the refill lock (another refill holding it = skipped). -> counts."""
    try:
        target, limits = refill_target(now), refill_limits(now)
        out = _sizing_counts(target, limits)
    except Exception as exc:                                    # noqa: BLE001 - the exception's name only, never its message
        return {"error": type(exc).__name__}
    deferred = _orchestrator_deferral(now)
    if deferred:
        return {**out, "refill_deferred": deferred}
    with _refill_lock() as mine:
        if not mine:
            return {**out, "refill_skipped": "another_run_holds_the_lock"}
        try:
            res = refill(now, target_depth=out["target"], max_new=limits["max_new"], live=True, budget_seconds=limits["budget_seconds"])
        except Exception as exc:                                # noqa: BLE001 - the exception's name only, never its message
            res = {"error": type(exc).__name__}
    return {**out, **res}


# =============================================================================================================================
# the SMS copy-paste queue (texts the operator sends by hand; nothing here sends a text)
# =============================================================================================================================
SMS_DIGEST_DAYS = 14                   # a text is offered in the digest for 14 days after it was queued ...
SMS_DIGEST_SHOWN = 3                   # ... and in at most 3 digests
SMS_DIGEST_ROWS = 25                   # texts per digest, oldest first
SMS_DIGEST_GAP_HOURS = 20              # once a day: the next digest at least 20 hours after the last one (run state "sms_digest_at")
_ENTITY_WORDS = re.compile(r"(?i)\b(?:llc|l\.l\.c|inc|incorporated|corp|corporation|co|company|lp|llp|ltd|group|holdings?)\b\.?")


def _row_kind(r: dict[str, Any]) -> str:
    """"listing" or "buyer" (a row from before "kind" was written: a listing when it names a street)."""
    kind = str(r.get("kind") or "").strip().lower()
    return kind or ("listing" if str(r.get("street") or "").strip() else "buyer")


def _sms_pending(r: dict[str, Any]) -> bool:
    """Still to be texted: not marked upgraded (the contact has a verified e-mail) and not marked stopped (the phone or the address went
    on the stop list after the row was queued)."""
    return not r.get("pool") and str(r.get("status") or "").strip().lower() not in ("upgraded", "stopped")


def _sms_row_stopped(r: dict[str, Any], emails: set[str], phones: set[str]) -> bool:
    """Is this row's phone (ten digits) on the stopped phones, or its e-mail (or the e-mail's @domain) on the stop list? A STOP that came
    in after the row was queued is read here; sms_queue_add only saw the list as it was when the row was added."""
    na = _na()
    p10 = str(r.get("phone10") or "") or na.gv.norm_phone(r.get("phone")) or ""
    email = str(r.get("email") or "").strip().lower()
    return bool(p10 and p10 in phones) or bool("@" in email and na.dnc_hit(email, emails))


def _mark_sms_stopped(emails: set[str], phones: set[str], now: datetime) -> int:
    """Mark every pending row whose phone or e-mail is on the stop list as status "stopped" (stopped_at), under the module's state lock.
    Rows are never deleted: sms_queue_add still dedupes on them, so a stopped text never comes back. -> the number marked now."""
    stamp = _aware(now).astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    marked = 0
    with _state_lock():
        doc = _read_private_json(sms_queue_path(), {"rows": []}, set_aside=True)
        for r in doc.get("rows") or []:
            if isinstance(r, dict) and _sms_pending(r) and _sms_row_stopped(r, emails, phones):
                r.update(status="stopped", stopped_at=stamp)
                marked += 1
        if marked:
            _write_private_json(sms_queue_path(), doc)
    return marked


def _name_key(text: Any) -> str:
    """A name or company without case, punctuation or the entity suffix ("Test Holdings, LLC" -> "testholdings")."""
    return re.sub(r"[^a-z0-9]+", "", _ENTITY_WORDS.sub(" ", str(text or "").lower()))


def sms_queue_hand_send(entries: Iterable[tuple[str, str]], now: datetime) -> int:
    """v5.6 item 24: pool rows the National DNC scrub held back leave the automated pool. ("id", "unscrubbed") becomes a hand-send row (the
    [SMS-QUEUE] digest offers it, marked "not scrubbed against the National DNC registry"); ("id", "registered") is stopped. Returns rows moved."""
    wanted = dict(entries)
    if not wanted:
        return 0
    moved = 0
    with _state_lock():
        doc = _read_private_json(sms_queue_path(), {"rows": []})
        for row in doc.get("rows") or []:
            verdict = wanted.get(str(row.get("id") or ""))
            if not verdict or not row.get("pool"):
                continue
            row["pool"] = False
            row["hand_send"] = f"national_dnc_{verdict}"
            row["hand_send_at"] = row["added"] = now.isoformat()      # listed in the next digests (they show rows added in 14 days)
            if verdict == "registered":
                row["status"] = "stopped"
            elif not str(row.get("text") or "").strip():
                from engine import sms_copy
                row["text"] = sms_copy.compose(row, limit=130) or ""
            moved += 1
        if moved:
            _write_private_json(sms_queue_path(), doc)
    return moved


def rescrub_hand_send(now: datetime | None = None, *, area_codes: Iterable[str] | None = None) -> dict[str, int]:
    """Re-scrub `hand_send='national_dnc_unscrubbed'` listing rows against `national_dnc.sqlite` (v7.6).

    - 'registered' rows move to `hand_send='national_dnc_registered'` and `status='stopped'`.
    - 'unscrubbed' rows (outside loaded/fresh area codes) remain `hand_send='national_dnc_unscrubbed'`.
    - 'clear' rows return to `pool=True` unless stopped, on the DNC stop list, landline/VoIP, inactive deal, or blocked state.
    """
    from engine import deal_ledger, national_dnc, outreach_policy
    when = now or datetime.now(ET)
    wanted_areas: set[str] | None = None
    if area_codes is not None:
        wanted_areas = {re.sub(r"\D", "", str(c))[:3] for c in area_codes if len(re.sub(r"\D", "", str(c))) >= 3}
    counts = {"checked": 0, "released": 0, "registered": 0, "still_unscrubbed": 0, "kept_held": 0, "skipped_area": 0}
    try:
        lists = _hold_lists()
        stopped_phones = set(lists.get("phones_stop") or ())
    except Exception:  # noqa: BLE001 - empty hold set still checks DNC and ledger
        stopped_phones = set()
    try:
        deals = deal_ledger.doc().get("deals") or {}
    except Exception:  # noqa: BLE001
        deals = {}
    with _state_lock():
        path = sms_queue_path()
        doc = _read_private_json(path, {"rows": []})
        changed = False
        for row in doc.get("rows") or []:
            if not isinstance(row, dict) or str(row.get("hand_send") or "") != "national_dnc_unscrubbed":
                continue
            if str(row.get("kind") or "listing") != "listing":
                continue
            phone10 = national_dnc.digits10(row.get("phone10") or row.get("phone") or "")
            if len(phone10) != 10:
                counts["kept_held"] += 1
                continue
            if wanted_areas is not None and phone10[:3] not in wanted_areas:
                counts["skipped_area"] += 1
                continue
            counts["checked"] += 1
            verdict = national_dnc.status(phone10, when)
            if verdict == "unscrubbed":
                counts["still_unscrubbed"] += 1
                continue
            if verdict == "registered":
                row["pool"] = False
                row["hand_send"] = "national_dnc_registered"
                row["hand_send_at"] = when.isoformat()
                row["status"] = "stopped"
                counts["registered"] += 1
                changed = True
                continue
            deal = deals.get(str(row.get("deal_id") or "")) or {}
            deal_stage = str(deal.get("stage") or "").upper()
            state = str(row.get("state") or deal.get("state") or "").upper()
            phone_type = str(row.get("phone_type") or "").strip().lower()
            blocked = (
                str(row.get("status") or "") in {"stopped", "upgraded", "quarantined", "hold", "sent"}
                or phone10 in stopped_phones
                or deal_stage in {"DEAD", "ASSIGNED_CLOSED"}
                or phone_type in {"landline", "voip"}
                or (bool(state) and not outreach_policy.seller_allowed(state, when))
            )
            if blocked:
                counts["kept_held"] += 1
                continue
            row["pool"] = True
            row.pop("hand_send", None)
            row.pop("hand_send_at", None)
            row["phone10"] = phone10
            row["dnc_clear_at"] = when.isoformat()
            counts["released"] += 1
            changed = True
        if changed:
            _write_private_json(path, doc)
    return counts


def sms_queue_rows(*, kind: str | None = None, pending_only: bool = True) -> list[dict[str, Any]]:
    """Copies of the rows in state/sms_copy_paste_queue.json (read only): one `kind` ("listing" / "buyer") or all, and only the pending
    ones (not marked upgraded: sms_queue_mark_upgraded, nor stopped: sms_digest) unless pending_only=False. A row whose phone or e-mail went
    on the stop list after it was queued stays pending until the next digest marks it: a caller that offers texts to send re-reads the
    stop list first, as sms_digest does (_stop_lists, _sms_row_stopped)."""
    doc = _read_private_json(sms_queue_path(), {"rows": []})
    want = str(kind).strip().lower() if kind is not None else None
    out: list[dict[str, Any]] = []
    for r in doc.get("rows") or []:
        if not isinstance(r, dict) or (want is not None and _row_kind(r) != want) or (pending_only and not _sms_pending(r)):
            continue
        out.append(copy.deepcopy(r))
    return out


def _place(zip_code: Any, city: Any, state: Any) -> tuple[str, str, str]:
    """(ZIP5, city, state) of an address, each "" when not stated."""
    return _zip5(zip_code), " ".join(str(city or "").lower().split()), str(state or "").strip().upper()


def same_place(a: tuple[str, str, str], b: tuple[str, str, str]) -> bool:
    """May two (ZIP, city, state) places be the same? The ZIPs decide when both are stated; else states both state must agree, and cities
    both state must agree. Nothing comparable = can't tell = True."""
    (za, ca, sa), (zb, cb, sb) = a, b
    if za and zb:
        return za == zb
    if sa and sb and sa != sb:
        return False
    return not (ca and cb and ca != cb)


def sms_queue_mark_upgraded(*, phone: Any = None, email: Any = None, street: Any = None, name: Any = None, reason: str = "upgraded_to_email",
                            now: datetime | None = None, dry: bool = False, zip_code: Any = None, city: Any = None, state: Any = None) -> int:
    """Mark EVERY pending row whose phone (ten digits), e-mail, normalized street or (buyer rows only) normalized name / company matches ANY
    of the keys given as upgraded (status "upgraded", upgraded_at, upgrade_reason): the contact now has a verified e-mail, so the hand-sent
    text is no longer needed. At least one usable key is required (else 0). Rows are never deleted: sms_queue_add still dedupes on them,
    so an upgraded text never comes back. Under the module's state lock; dry counts without writing. -> the number of rows marked now.

    A street names a house only together with its place: with `zip_code` / `city` / `state` given, a row matches by street only at the
    same place (same_place: "1234 Sample St" in Columbus is never the Cleveland one). With no place given and a phone, e-mail or name as
    well, the street reaches only the rows at the place of that contact's own rows on the same street (the same house); a street given
    alone matches it wherever it is, as before."""
    na = _na()
    p10 = na.gv.norm_phone(phone) if phone else ""
    em = str(email or "").strip().lower()
    em = em if "@" in em else ""
    st_key = na.normalize_street(street) if street else ""
    nm = _name_key(name) if name else ""
    nm = nm if len(nm) >= 3 else ""
    if not (p10 or em or st_key or nm):
        return 0
    stamp = _aware(now).astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    loc = _place(zip_code, city, state)
    others = bool(p10 or em or nm)

    def key_hit(r: dict[str, Any]) -> bool:
        if p10 and (str(r.get("phone10") or "") or na.gv.norm_phone(r.get("phone")) or "") == p10:
            return True
        if em and str(r.get("email") or "").strip().lower() == em:
            return True
        return bool(nm) and _row_kind(r) == "buyer" and nm in {_name_key(r.get(k)) for k in ("name", "company", "contact_name")}

    def on_street(r: dict[str, Any]) -> bool:
        return bool(st_key) and na.normalize_street(r.get("street")) == st_key

    def row_place(r: dict[str, Any]) -> tuple[str, str, str]:
        return _place(r.get("zip"), r.get("city"), r.get("state"))

    def hitter(rows: list[Any]) -> Callable[[dict[str, Any]], bool]:
        anchors = [row_place(r) for r in rows if isinstance(r, dict) and on_street(r) and key_hit(r)] if (others and not any(loc)) else []

        def hit(r: dict[str, Any]) -> bool:
            if key_hit(r):
                return True
            if not on_street(r):
                return False
            if any(loc):
                return same_place(loc, row_place(r))
            if others:
                return any(same_place(a, row_place(r)) for a in anchors)
            return True
        return hit

    if dry:
        rows = sms_queue_rows(pending_only=False)
        hit = hitter(rows)
        return sum(1 for r in rows if _sms_pending(r) and hit(r))
    marked = 0
    with _state_lock():
        doc = _read_private_json(sms_queue_path(), {"rows": []}, set_aside=True)
        hit = hitter(doc.get("rows") or [])
        for r in doc.get("rows") or []:
            if isinstance(r, dict) and _sms_pending(r) and hit(r):
                r.update(status="upgraded", upgraded_at=stamp, upgrade_reason=re.sub(r"[^a-z0-9_:-]+", "_", str(reason or "").lower())[:60]
                         or "upgraded_to_email")
                marked += 1
        if marked:
            _write_private_json(sms_queue_path(), doc)
    return marked


def _digest_key(r: dict[str, Any]) -> tuple[str, str, str]:
    na = _na()
    return (str(r.get("phone10") or na.gv.norm_phone(r.get("phone")) or ""), na.normalize_street(r.get("street")), _name_key(r.get("name")))


def _digest_line(n: int, r: dict[str, Any]) -> str:
    """"3. Quinn | (513) 555-0101 | 123 Example St, Cincinnati | <the text>": one line per text (the text's own line breaks folded)."""
    first = greeting_name(r.get("agent_name") or r.get("contact_name") or r.get("name"))
    place = ", ".join(x for x in (str(r.get("street") or "").strip(), str(r.get("city") or r.get("market") or "").strip()) if x) or "-"
    text = " ".join(str(r.get("text") or "").split())
    # v5.6: kept off the automated pool because no fresh National DNC data covers it; the note sits outside the text the operator copies
    flag = "[NOT DNC-SCRUBBED: check the National DNC registry first] " if str(r.get("hand_send") or "") == "national_dnc_unscrubbed" else ""
    return f"{n}. {flag}{first if first != 'there' else '-'} | {str(r.get('phone') or '').strip() or '-'} | {place} | {text}"


def sms_digest(now: datetime, *, dry: bool = False) -> dict[str, Any]:
    """The "[SMS-QUEUE]" e-mail to the operator's OWN inbox (national_autopilot.mail_self: internal, never counted against any cap): the
    pending texts queued in the last SMS_DIGEST_DAYS days that were shown in fewer than SMS_DIGEST_SHOWN digests, at most SMS_DIGEST_ROWS,
    oldest first, one line each (first name, phone, place, the text). Each row's "digests" is counted up under the state lock after the
    mail went. Nothing is ever texted from here. dry: counts only (no mail, no write). -> counts only (never a phone, name or street).
    The stop list (the sender's do_not_contact / do_not_contact_phones and the hand-kept DNC file) is read again first: a row whose phone
    or e-mail went on it after the row was queued is never listed again and is marked "stopped" (sms_digest_stopped, only when there are
    any). A stop list that can't be read lists nothing ("stop_list_unreadable"): no text is ever offered without that check."""
    now = _aware(now)
    try:
        emails, phones = _stop_lists()
    except Exception:                                           # noqa: BLE001 - fail closed: never tell the operator to text unchecked
        return {"sms_digest_rows": 0, "sms_digest_waiting": 0, "sms_digest": "stop_list_unreadable"}
    cutoff = now.astimezone(timezone.utc) - timedelta(days=SMS_DIGEST_DAYS)
    due: list[tuple[datetime, dict[str, Any]]] = []
    stopped = 0
    for r in sms_queue_rows(pending_only=True):
        if _sms_row_stopped(r, emails, phones):
            stopped += 1                                        # asked us to stop since it was queued: never offered again
            continue
        added = _parse_utc(r.get("added"))
        if added is None or added < cutoff or int(_num(r.get("digests")) or 0) >= SMS_DIGEST_SHOWN or not str(r.get("text") or "").strip():
            continue
        due.append((added, r))
    due.sort(key=lambda t: t[0])
    picked = [r for _added, r in due[:SMS_DIGEST_ROWS]]
    counts: dict[str, Any] = {"sms_digest_rows": len(picked), "sms_digest_waiting": len(due)}
    if stopped:
        counts["sms_digest_stopped"] = stopped
        if not dry:
            _mark_sms_stopped(emails, phones, now)              # before any mail: the mark holds even when the mail fails
    if not picked:
        counts["sms_digest"] = "nothing_due"
        return counts
    if dry:
        counts["sms_digest"] = "dry"
        return counts
    local = now.astimezone(ET)
    lines = [f"Texts to send by hand, {local:%a %b} {local.day} (oldest first). Send each one yourself from your own phone; nothing is ever",
             "texted automatically. A text is listed in at most 3 digests and for 14 days after it was queued.", ""]
    lines += [_digest_line(i, r) for i, r in enumerate(picked, 1)]
    _na().mail_self(f"[SMS-QUEUE] {len(picked)} texts to send by hand", "\n".join(lines))
    keys = {_digest_key(r) for r in picked}
    stamp = now.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    with _state_lock():
        doc = _read_private_json(sms_queue_path(), {"rows": []}, set_aside=True)
        for r in doc.get("rows") or []:
            if isinstance(r, dict) and _sms_pending(r) and _digest_key(r) in keys:
                r["digests"] = int(_num(r.get("digests")) or 0) + 1
                r["last_digest_at"] = stamp
        _write_private_json(sms_queue_path(), doc)
    counts["sms_digest"] = "mailed"
    return counts


def _daily_sms_digest(now: datetime) -> dict[str, Any]:
    """sms_digest at most once a day (run state "sms_digest_at": at least SMS_DIGEST_GAP_HOURS since the last mailed one)."""
    last = _parse_utc(_run_state().get("sms_digest_at"))
    if last is not None and _aware(now).astimezone(timezone.utc) - last < timedelta(hours=SMS_DIGEST_GAP_HOURS):
        return {}
    try:
        res = sms_digest(now)
    except Exception as exc:                                    # noqa: BLE001 - a mail failure is tried again on the next run
        return {"sms_digest_error": type(exc).__name__}
    if res.get("sms_digest") == "mailed":
        stamp = _aware(now).astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        with contextlib.suppress(OSError, TimeoutError):
            _update_run_state(lambda doc: doc.update(sms_digest_at=stamp))
    return {k: v for k, v in res.items() if k in ("sms_digest", "sms_digest_rows", "sms_digest_stopped")}


# =============================================================================================================================
# the weekly buyer enrichment (scripts/enrich_buyers.py), only after the operator's own first --apply run
# =============================================================================================================================
BUYER_ENRICH_DAYS = 7
BUYER_ENRICH_LIMIT = 6


def _enrich_ledger(eb: Any) -> dict[str, Any]:
    try:
        doc = json.loads(Path(eb.ledger_path()).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return doc if isinstance(doc, dict) else {}


def weekly_buyer_enrichment(now: datetime) -> dict[str, Any]:
    """scripts/enrich_buyers.run_enrichment(registry, discover, partners, apply, limit 6, source "hook") at most once every 7 days (run
    state "buyer_enrich_at"), and ONLY once the operator ran it by hand with --apply (its ledger's "manual_apply_at"): the paid lookups and
    the partner appends start as the operator's own decision. -> counts only (buyers_filled, buyers_discovered, partners_appended) or
    enrich_buyers_error=<exception name>; {} when not due."""
    last = _parse_utc(_run_state().get("buyer_enrich_at"))
    if last is not None and _aware(now).astimezone(timezone.utc) - last < timedelta(days=BUYER_ENRICH_DAYS):
        return {}
    try:
        eb = _script("enrich_buyers")
        if not _enrich_ledger(eb).get("manual_apply_at"):
            return {"buyer_enrich": "waiting_for_manual_apply"}
        stamp = _aware(now).astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        with contextlib.suppress(OSError, TimeoutError):        # claimed before the run: a crash never repeats it within the week
            _update_run_state(lambda doc: doc.update(buyer_enrich_at=stamp))
        kw: dict[str, Any] = {"registry": True, "discover": True, "partners": True, "apply": True, "limit": BUYER_ENRICH_LIMIT}
        try:
            opts = eb.Options(**kw, source="hook")
        except TypeError:                                       # an Options without "source"
            opts = eb.Options(**kw)
        res = eb.run_enrichment(opts)
    except Exception as exc:                                    # noqa: BLE001 - the exception's name only
        return {"enrich_buyers_error": type(exc).__name__}
    res = res if isinstance(res, dict) else {}
    reg, disc, part = (res.get(k) if isinstance(res.get(k), dict) else {} for k in ("registry", "discover", "partners"))
    return {"buyers_filled": int(_num(reg.get("filled_email")) or 0) + int(_num(reg.get("filled_phone")) or 0),
            "buyers_discovered": int(_num(disc.get("new_rows")) or 0), "partners_appended": int(_num(part.get("appended")) or 0)}


# =============================================================================================================================
# the runner hooks
# =============================================================================================================================
def run_queue_refill_hook(now: datetime) -> None:
    """RUNNER_HOOKS["queue_refill"] (the sender starts it off-hours every 240 minutes, in its own process, with no timeout): its own
    non-blocking hook lock (state/.queue_refill_hook.lock: a second copy just says so and returns), then the cycle start (cycle_start:
    engine.priority_directives.run_cycle, then engine.research_inbox.process_inbox), the pacing plan, the refill (_hook_refill: deferred
    while scripts/capacity_orchestrator.py is running, refill_deferred=orchestrator; else a live refill to refill_target inside
    refill_budget_seconds under the refill lock the watch child and the orchestrator share), the ranker over the unsent queue, the daily
    "[SMS-QUEUE]" digest and (weekly, after the operator's first manual --apply) the buyer enrichment, then ONE line of counts (target=,
    next_day_cap=, overnight=, blitz_*, inbox_* among them). Never a contact, an address or a message in the output."""
    from core.config import load_dotenv
    load_dotenv()
    with _hook_lock() as mine:
        if not mine:
            print("queue_refill skipped=another_run_holds_the_lock", flush=True)
            return
        counts: dict[str, Any] = cycle_start(now)
        pacing: dict[str, Any] | None = None
        pacing_error = ""
        try:
            pacing = apply_pacing(now)
        except Exception as exc:                                # noqa: BLE001 - pacing trouble never stops the refill
            pacing_error = type(exc).__name__
        counts = {**counts, **_hook_refill(now)}
        if pacing_error:
            counts = {**counts, "pacing_error": pacing_error}
        counts = {**counts, **rerank(now)}
        for extra in (_daily_sms_digest, weekly_buyer_enrichment):
            try:
                counts = {**counts, **extra(now)}
            except Exception as exc:                            # noqa: BLE001 - one extra failing never hides the refill's line
                counts = {**counts, f"{extra.__name__.strip('_')}_error": type(exc).__name__}
        print(_flat(counts, pacing), flush=True)


WATCH_EVERY_MINUTES = 60               # the business-hours depth watch starts a child at most once an hour


def _hooks_log() -> Path:
    """The sender's logs/hooks.log (national_autopilot.LOGS_DIR: NATIONAL_AUTOPILOT_LOGS, else <repo>/logs), without importing the sender:
    the brain_30m hook must return at once."""
    mod = sys.modules.get("national_autopilot")
    logs = getattr(mod, "LOGS_DIR", None)
    if not isinstance(logs, Path):
        logs = Path(os.environ.get("NATIONAL_AUTOPILOT_LOGS") or ROOT / "logs")
    return logs / "hooks.log"


def _claim_watch(now: datetime) -> bool:
    """Take this hour's watch slot (run state "queue_watch_at") under a SHORT lock wait: a busy lock or a slot taken under an hour ago = no."""
    stamp = _aware(now).astimezone(timezone.utc)
    try:
        with _state_lock(timeout=1.5):
            doc = _read_private_json(run_state_path(), {}, set_aside=True)
            last = _parse_utc(doc.get("queue_watch_at"))
            if last is not None and stamp - last < timedelta(minutes=WATCH_EVERY_MINUTES):
                return False
            doc["queue_watch_at"] = stamp.strftime("%Y-%m-%dT%H:%M:%SZ")
            _write_private_json(run_state_path(), doc)
    except (OSError, TimeoutError):
        return False
    return True


def run_queue_watch_hook(now: datetime) -> None:
    """RUNNER_HOOKS["brain_30m"]: the sender runs every module's brain_30m hook in ONE process every 30 minutes in business hours, so this
    returns within about 2 seconds. At most once an hour it starts a DETACHED child (`python -m engine.free_lead_sourcing --queue-watch`,
    its own session, output appended to the sender's logs/hooks.log) that runs the cycle start and tops the queue up while the eligible
    depth is under refill_target (queue_watch); otherwise it just returns. Prints at most one short line (counts and codes only)."""
    try:
        last = _parse_utc(_run_state().get("queue_watch_at"))
        if last is not None and _aware(now).astimezone(timezone.utc) - last < timedelta(minutes=WATCH_EVERY_MINUTES):
            return
        if not _claim_watch(now):
            return
        log_path = _hooks_log()
        log_path.parent.mkdir(parents=True, exist_ok=True)
        with open(log_path, "a") as out:
            subprocess.Popen([sys.executable, "-m", "engine.free_lead_sourcing", "--queue-watch"], cwd=str(ROOT), stdin=subprocess.DEVNULL,
                             stdout=out, stderr=out, start_new_session=True)
        print("queue_watch started=1", flush=True)
    except Exception as exc:                                    # noqa: BLE001 - the watch never disturbs the other brain_30m hooks
        print(f"queue_watch error={type(exc).__name__}", flush=True)


def queue_watch(now: datetime, *, budget_seconds: float | None = None) -> dict[str, Any]:
    """The watch child's work (`--queue-watch`): first the cycle start (cycle_start: the directives cycle, then the research inbox), then,
    unless scripts/capacity_orchestrator.py is running the refills or its refill cooldown is on (refill_deferred=orchestrator /
    orchestrator_cooldown, the ranker still runs), the refill lock (non-blocking: an off-hours refill, the orchestrator or another watch
    holding it = skipped), the eligible depth counted the way refill counts it (every mailbox's Gmail Sent, live DNS) up to refill_target,
    a live refill only while that depth is under the target (the run's own refill_limits and budget, `budget_seconds` when given), then
    the ranker. -> counts only."""
    counts: dict[str, Any] = cycle_start(now)
    target_info, limits = refill_target(now), refill_limits(now)
    counts.update(_sizing_counts(target_info, limits))
    deferred = _orchestrator_deferral(now)
    if deferred:
        counts["refill_deferred"] = deferred
        counts.update(rerank(now))
        return counts
    with _refill_lock() as mine:
        if not mine:
            return {**counts, "skipped": "another_run_holds_the_lock"}
        target = int(target_info["target"])
        try:
            ctx = _context(True)
        except SentUnreadable:
            return {**counts, "error": "sent_unreadable"}
        eligible = eligible_depth(ctx, now, target)
        counts["eligible"] = eligible
        if eligible >= target:
            counts["refill"] = "skipped_deep_enough"
        else:
            counts.update(refill(now, target_depth=target, max_new=limits["max_new"], live=True,
                                 budget_seconds=limits["budget_seconds"] if budget_seconds is None else budget_seconds, ctx=ctx))
        counts.update(rerank(now))
        return counts


def _read_distress_csv_rows(path: Path) -> list[dict[str, str]]:
    import csv
    try:
        with path.open(newline="", encoding="utf-8-sig") as fh:
            return [dict(r) for r in csv.DictReader(fh)]
    except OSError:
        return []


def _latest_target_csv(folder: Path, prefix: str = "targets_") -> Path | None:
    if not folder.is_dir():
        return None
    files = sorted(folder.glob(f"{prefix}*.csv"))
    return files[-1] if files else None


OFFMARKET_V8217 = os.environ.get("OFFMARKET_V8217", "on").strip().lower() not in ("0", "off", "false", "no")
OFFMARKET_CSV_MAX_DAYS = 14          # v8.2.17: a target file this young is read as is; the engines are re-run off-hours, never inside the feeder


def _ensure_distress_csv(market: str, folder: Path, now: datetime, *, run_engines: bool) -> tuple[Path | None, str]:
    existing = _latest_target_csv(folder)
    if existing is not None:
        age_s = now.timestamp() - existing.stat().st_mtime
        if age_s <= 24 * 3600 or not run_engines:
            return existing, ""
        if OFFMARKET_V8217 and age_s <= OFFMARKET_CSV_MAX_DAYS * 86400:
            return existing, ""             # v8.2.17: re-running an engine here used the whole 90 s deadline, so no row was ever read
    if not run_engines:
        return existing, ""
    if OFFMARKET_V8217 and market == "cleveland":
        bulk = ROOT / "data" / "cleveland" / "bulk"
        if not (bulk.is_dir() and any(bulk.glob("*.csv"))):
            return existing, "cleveland:no_bulk_strict"   # v8.2.17: never --lenient-robots (a robots 403 is a refusal)
    try:
        import importlib
        scripts_dir = str(ROOT / "scripts")
        if scripts_dir not in sys.path:
            sys.path.insert(0, scripts_dir)
        if market == "detroit":
            mod = importlib.import_module("detroit_blight_demo_engine")
            mod.main(["--run", "--top", "35"])
        elif market == "indy":
            mod = importlib.import_module("indy_distress_engine")
            mod.main(["--run", "--top", "25"])
        elif market == "cleveland":
            mod = importlib.import_module("cleveland_distress_engine")
            bulk = ROOT / "data" / "cleveland" / "bulk"
            has_bulk = bulk.is_dir() and any(bulk.glob("*.csv"))
            mod.main(["--run", "--top", "25", *(("--source", "bulk") if has_bulk
                                                 else (("--source", "arcgis") if OFFMARKET_V8217 else ("--source", "arcgis", "--lenient-robots")))])
    except SystemExit:
        pass
    except Exception as exc:  # noqa: BLE001
        return existing or _latest_target_csv(folder), f"{market}:{type(exc).__name__}"
    return _latest_target_csv(folder), ""


def ingest_open_data_distress_supply(
    now: datetime,
    *,
    max_new: int = 30,
    deadline: float | None = None,
    run_engines: bool = True,
    csv_overrides: dict[str, Path] | None = None,
) -> dict[str, Any]:
    """Automatic $0-API Midwest off-market supply feeder from Detroit/Cleveland/Indy public distress engines when MLS supply < 2.0d."""
    out: dict[str, Any] = {"ingested": 0, "sms_queued": 0, "detroit": 0, "cleveland": 0, "indy": 0, "errors": [], "skipped": 0}
    try:
        ctx = _context(True)
    except Exception as exc:  # noqa: BLE001
        out["errors"].append(f"ctx:{type(exc).__name__}")
        return out
    na = _na()
    seen = _seen_sets(ctx)
    lists = _hold_lists()
    density = buyer_density(refresh=False)
    specs = (
        ("detroit", "MI", "Detroit", "26163", ROOT / "data" / "detroit"),
        ("cleveland", "OH", "Cleveland", "39035", ROOT / "data" / "cleveland"),
        ("indy", "IN", "Indianapolis", "18097", ROOT / "data" / "indy"),
    )
    lookups = 0
    for mkey, st_code, city, fips, folder in specs:
        if out["ingested"] >= max_new or (deadline is not None and time.monotonic() >= deadline):
            break
        csv_path = (csv_overrides or {}).get(mkey)
        if csv_path is None:
            csv_path, err = _ensure_distress_csv(mkey, folder, now, run_engines=run_engines)
            if err:
                out["errors"].append(err)
        if csv_path is None or not Path(csv_path).exists():
            continue
        for row in _read_distress_csv_rows(Path(csv_path)):
            if out["ingested"] >= max_new or (deadline is not None and time.monotonic() >= deadline):
                break
            track = str(row.get("track") or "").upper()
            owner_kind = str(row.get("owner_kind") or "").upper()
            if track == "LOT_VALUE_ONLY" or (mkey == "detroit" and owner_kind != "LLC") or owner_kind in ("GOV", "LENDER", "INDIVIDUAL", "UNKNOWN"):
                out["skipped"] += 1
                continue
            street = _hc().street(row.get("address") or "") or str(row.get("address") or "").strip()
            zip5 = _zip5(row.get("zip") or "")
            owner_name = str(row.get("owner_name") or row.get("owner_entity") or "").strip()
            if not street or len(zip5) != 5 or not owner_name:
                continue
            st_key = na.normalize_street(street)
            if not st_key or st_key in seen["streets"]:
                continue
            if ctx.street_seen({"street": street, "street_key": st_key, "state": st_code, "zip": zip5, "city": city, "county_fips": fips}):
                seen["streets"].add(st_key)
                continue
            val = _num(row.get("market_value")) or ((_num(row.get("assessed")) or 0) * 1.8) or 55000.0
            ask_est = int(max(18000, min(140000, round(val * 0.72, -2))))
            yb = int(_num(row.get("year_built")) or 1945)
            sqft = int(_num(row.get("floor_area") or row.get("living_area") or 1050))
            why = str(row.get("reasons") or "open-data public distress target")
            cand: dict[str, Any] = {
                "street": street, "city": city, "state": st_code, "zip": zip5, "county_fips": fips,
                "ask": ask_est, "price_cut": False, "beds": 3, "baths": 1.0,
                "sqft": sqft, "year_built": yb, "units": 1, "property_type": "single_family",
                "agent_name": owner_name, "agent_email": "", "agent_phone": "",
                "office": {"name": owner_name, "email": ""}, "broker": {"name": owner_name},
                "raw": {"source": f"open_data_{mkey}", "details": [], "tags": ["off_market", "distress"], "flags": {},
                        "description": {"text": f"Off-market {city} distressed parcel ({why[:220]})"}},
                "listing_id": str(row.get("parcel_id") or row.get("parcel_pin") or row.get("parcel_i") or st_key),
                "url": "", "property_id": str(row.get("parcel_id") or row.get("parcel_pin") or ""),
                "description": f"Off-market {city} distressed entity parcel ({why[:220]})",
                "distress": ["off_market_distress"], "market": "indianapolis" if mkey == "indy" else mkey, "market_label": city,
            }
            if not OFFMARKET_V8217:
                cand["dom"] = 90
            if _pilot_block(owner_name=owner_name, owner_kind=owner_kind, listing_text=cand["description"], parcel_id=cand["property_id"]):
                out["skipped"] += 1
                continue
            email, verdict, found_meta = "", None, {}
            if lookups < 12 and (deadline is None or time.monotonic() < deadline - CONTACT_LOOKUP_MIN_SECONDS):
                lookups += 1
                try:
                    from engine import contact_enrichment as ce
                    res = ce.find_company_contact(owner_name, city=city, state=st_code, now=now, dry=False)
                except Exception:  # noqa: BLE001
                    res = {}
                ans_e = _usable_address(str((res or {}).get("email") or ""))
                ans_p = na.gv.norm_phone((res or {}).get("phone") or "") or ""
                if ans_p and ans_p not in seen["phones_stop"]:
                    cand["agent_phone"] = ans_p
                if ans_e and not _contact_ok(ans_e, seen) and ans_e not in seen["mailed"]:
                    v_res = verify_email(ans_e)
                    if v_res == SAFE:
                        email, verdict = ans_e, SAFE
                        found_meta = {"email_source": str((res or {}).get("source") or "open_data"),
                                      "email_evidence_url": str((res or {}).get("evidence_url") or "")}
            route = route_contact(email or None, verdict, cand.get("agent_phone") or None)
            seen["streets"].add(st_key)
            if route == "queue" and email:
                if OFFMARKET_V8217:
                    # v8.2.17: an off-market parcel has no ask, days on market, comps or buyer number. The old stub invented a buyer max
                    # (ask x 1.15) and "viable"; now only the public-record value is kept, flagged as an estimate, and the item is HELD.
                    uw_stub = {"arv_source": "open_data_est", "estimate_only": True, "public_market_value": int(val)}
                else:
                    uw_stub = {"arv": int(max(ask_est * 1.45, val)), "rehab": 20000, "buyer_max": int(ask_est * 1.15),
                               "max_contract": ask_est, "reach": 0.90, "viable": True, "arv_source": "open_data_est"}
                try:
                    item = build_deal_item({**cand, "agent_email": email, "email_verdict": SAFE, **found_meta},
                                           source=f"open_data_{mkey}", id_prefix="OD", now=now, underwriting=uw_stub, buyer_density=density)
                except Exception:  # noqa: BLE001
                    continue
                if OFFMARKET_V8217:
                    item["ask_estimated"] = True
                    item["needs_review"] = "open_data_estimate: ask is 72% of the public-record value, not a listing price"
                shaped, skipped_q = _shape(item, False, lists)
                why_ref = ("permanent", "on the queue's skip list") if skipped_q else gated_refusal(shaped, ctx, now)
                if eligible_refusal(why_ref):
                    added = append_items([item], queue="deals", hold=OFFMARKET_V8217)["added"]
                    if added:
                        seen["emails"].add(email)
                        seen["mailed"].add(email)
                        out["ingested"] += added
                        out[mkey] += added
            elif route == "sms" and cand.get("agent_phone"):
                srow = _sms_row(cand, "no_email", None)
                if srow:
                    out["sms_queued"] += sms_queue_add([srow])["added"]
    return out


RUNNER_HOOKS = {"queue_refill": run_queue_refill_hook, "brain_30m": run_queue_watch_hook}


def main(argv: list[str] | None = None) -> int:
    """`python -m engine.free_lead_sourcing --queue-watch | --queue-refill | --sms-digest [--dry-run]`: one line of counts on stdout."""
    import argparse
    ap = argparse.ArgumentParser(prog="python -m engine.free_lead_sourcing", description="Queue refill, depth watch and the SMS digest.")
    task = ap.add_mutually_exclusive_group(required=True)
    task.add_argument("--queue-watch", action="store_true",
                      help="directives, research inbox, then top the queue up while it is under refill_target (business hours)")
    task.add_argument("--queue-refill", action="store_true",
                      help="the off-hours hook: directives, research inbox, pacing, refill, ranker, SMS digest, weekly enrichment")
    task.add_argument("--sms-digest", action="store_true", help="mail the [SMS-QUEUE] digest of texts to send by hand to the operator")
    task.add_argument("--rescrub-hand-send", action="store_true", help="re-scrub national_dnc_unscrubbed SMS rows against state/national_dnc.sqlite")
    ap.add_argument("--area-codes", default="", help="--rescrub-hand-send only: comma-separated 3-digit area codes")
    ap.add_argument("--dry-run", action="store_true", help="--sms-digest only: counts, no mail and no write")
    args = ap.parse_args(argv)
    from core.config import load_dotenv
    load_dotenv()
    now = datetime.now(ET)
    if args.rescrub_hand_send:
        areas = [x.strip() for x in str(args.area_codes or "").split(",") if x.strip()] or None
        print(json.dumps(rescrub_hand_send(now, area_codes=areas), sort_keys=True))
        return 0
    if args.queue_refill:
        run_queue_refill_hook(now)
        return 0
    try:
        counts = queue_watch(now) if args.queue_watch else sms_digest(now, dry=args.dry_run)
    except Exception as exc:                                    # noqa: BLE001 - the exception's name only
        counts = {"error": type(exc).__name__}
    print(_flat(counts, None, prefix="queue_watch" if args.queue_watch else "sms_digest"), flush=True)
    return 1 if "error" in counts else 0


if __name__ == "__main__":
    # Run the CANONICAL module (engine.free_lead_sourcing), never this __main__ copy: engine.contact_enrichment imports
    # engine.free_lead_sourcing, and two copies of this module would keep two sets of process state (stopped providers, the lock registry).
    from engine import free_lead_sourcing as _canonical
    sys.exit(_canonical.main())
