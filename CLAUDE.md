# CLAUDE.md — System Brain for the NJ Wholesaling Engine

This file is the permanent architectural memory for this repository. Read it at the start of
every session. Keep it current: when you change architecture, data sources, or legal rules,
update this file in the same commit.

## v8.0.1 operator actions

The brain timer runs `scripts.autonomy_hooks.run_ceo_actions` with a 60-second timeout.
`engine/ceo_events.py` reads mailbox and SMS evidence. `engine/ceo_actions.py` filters
mandatory actions and sends only operator mail. The sender fallback shares the same
SQLite clock and task reservations. See [activation and data sources](state/MASTER_STATE.md).

## Mission

An autonomous, zero-budget deal-finding and underwriting system for a New Jersey real estate
wholesaler (18-year-old operator, **laptop and phone only — no car**, no paid data). The software does
the data harvesting, distress detection, owner lookup, comps, ARV/MAO underwriting, lead ranking,
outreach drafting and disposition prep. The operator spends their time on the phone and e-mail with
listing agents, sellers and buyers, negotiating and closing.

Target counties (priority order): **Middlesex, Union, Essex, Hudson, Passaic, Bergen, Camden, Mercer, Monmouth, Somerset,
Morris** (Mercer and Monmouth added in Phase 5: Trenton, Hamilton, Ewing; Asbury Park, Neptune, Long Branch, Freehold;
Somerset and Morris added 2026-11-10 after an agent offered a Franklin Twp listing: 13 harvest ZIPs, 8 focus towns, the
60 towns' 2027 Chapter 123 ratios for s6; Morris sheriff sales are on CivilView, Somerset's are a manual check).
Tri-state (2026-11-15): the listing harvest also rotates through the other ten NJ counties, Eastern Pennsylvania
(Philadelphia, Lehigh Valley, Bucks / Montgomery / Delaware / Chester) and Downstate New York (Westchester, Hudson Valley,
Long Island investor ZIPs), with state-aware pricing and offer terms (see "Tri-state expansion" below).
Target outcome: assignment fees of $15K–$40K per deal.

## 100% Virtual / No-Car Operation Protocol (operator update 2026-10-27)

The operator works only from a laptop and phone. Nothing in code, scripts or coaching may require
driving for dollars, door-knocking or an in-person visit by the operator.

- **Condition & occupancy, remotely:** listing photos/description, Google Street View + satellite links,
  FEMA flood and NJ parcel links, and a photo / 3-minute video-walkthrough request to the seller,
  tenant or listing agent (`engine/virtual_inspector.py`). Recorded answers go to `crm.confirm_occupancy`.
- **Reaching owners without a phone:** letters (`engine/direct_mail.py`, `manage.py mail-merge`) and the
  listing agent when the house is listed (stacked foreclosure + listing → agent phone, no skip trace).
- **Listing agents first:** B2B offers on stale/distressed listings are the default first call of the day
  (`READY_TO_CALL` queue, `engine/agent_outreach.py`); they need no skip-tracing and no driving.
- **Buyers are the boots on the ground:** during the inspection period a matched cash buyer / JV partner
  walks the property with the listing agent (lockbox showing) or seller and submits a bid
  (`engine/disposition.py`, `buyer_bids`). Introduce them **truthfully** — "my buying partner / the
  investor I may assign the contract to, as our agreement allows" — never as a "contractor" or
  "renovation crew" when they are the assignee (Consumer Fraud Act: no misrepresentation). Our PSA lets
  "Buyer and its contractors, lenders and assignees" inspect, and nothing is marketed before attorney
  review ends.
- Wording to avoid in generated text: "drive by", "door-knock", "stop by the house", "I'll come see it".

## Sprint Master Architecture

| Sprint | Scope | Status |
|---|---|---|
| **1. Data & Valuation Swarm** | DB layer, live NJ scrapers (sheriff sales, MOD-IV absentee/out-of-state, mailing-cluster cash buyers, stale listings, tax-sale import), owner/deed import + flip detection, comps/ARV/MAO underwriter with NJ tax drag + FRFPA floor, explainable scoring, swarm orchestrator, self-improvement log, daily briefing CLI | **Done (Phase 1)** |
| **2. Contacts, FRFPA Tracks, Call Scripts, Deal Docs & CRM Cockpit** | Contacts table + enrichment (listing agents, foreclosure defendants/heirs/executors, municipal ArcGIS owner layers, mailing cross-reference, entity lookup links), skip-trace export/paste/import, DNC guard (FTC/internal/Daniel's Law, calling hours), FRFPA occupancy classifier + covered-deal tracks (82% floor / equity-rescue referral), battle cards (playbooks A–E, 12+ objections), LOI/PSA/assignment/JV/deal-sheet generator with compliance gates, CRM (call log → stage → follow-up → rescore → coach), local web cockpit, buyer matcher, contact-readiness audit | **Done (Phase 2)** |
| **3. Virtual B2B Deal Machine, Signal Stacking, Virtual Inspection & Remote Disposition** | PII scrub of tracked files (`pii-scan`), all stale listings underwritten (listing-only condos via MLS type), list-to-MAO gap + striking distance, READY_TO_CALL queue, listing-agent LOI blast (email/SMS/LOI, SMTP 25/day, 48h follow-up), signal stacker (listed distress, portfolio owners, tax-sale local match) with [Nx STACKED] badges, virtual inspector dossier, direct-mail merge (Click2Mail CSV, Daniel's Law suppression), buyer hotzones, remote walkthroughs + buyer_bids → assignment/JV auto-fill, briefing A/B/C, four cockpit tabs | **Done (Phase 3)** |
| **4. Sanity Guard, Listed-Foreclosure Fast Track, Closing Coordinator, Inbound Funnel & Daily Execution** | Comp hygiene + ARV outlier guard (package deeds, price/$-sqft/ratio bands, ask/assessment/$-sqft caps, non-residential PASS) and the `outlier_guard` agent over every valuation; listed-foreclosure sniper queue with honest tracks + urgent agent packets, portfolio-owner scripts/letters; NJ contract-to-close milestones, sourced title/attorney directory, title order e-mail, ledger + 28% tax reserve; `site/` seller + buyer funnel with consent capture and inbound ingest; `manage.py today` + cockpit Today home + `PLAYBOOK.md` | **Done (Phase 4)** |
| **5. Command Center, Guided Autopilot, Human Copy, Clerk Filings & OPRA, Mercer/Monmouth** | `engine/human_copy.py` (plain 3-5 sentence e-mails, disclosures under `--- Offer Summary ---`, linter) across agent / fast-track / buyer / inbound / inspector messages; command center (KPI pills, My Setup → settings.local.yaml + .env, one-click swarm refresh with progress, step-by-step deal cards with send/outcome logging, kanban); desktop launchers; lis pendens agent (Union UCPA, Essex PRESS, Monmouth OPRS live + drop-in imports, Newark snapshot name lookup); OPRA requests + tax-list importer + Records page; Mercer/Monmouth harvest; GitHub Pages deploy behind `build-site --check` | **Done (Phase 5)** |
| **6. Quant Pricing, Funding Partners, Two-Step Funnel, Reply Negotiator, Item 14 & Double Close, Fast Skip-Trace** | `engine/quant_pricing.py` (end-buyer solve: ≥15% ROI and ≥$45K after rehab + contingency, closing, 6-month taxes/carry/capital, commission + NJ RTF/graduated fee; alpha ∈ [0.68, 0.80] calibrated from 1,162 recorded investor purchases → `config/market_calibration.yaml`; buyer_max / mao_target / mao_walkaway / opening_offer on every valuation; `manage.py calibrate` / `recalibrate`); `engine/jv_partner_vault.py` (jv_partners seeded from the top 30 named repeat buyers, Phase 0 cards, buy-box matching, proof-of-funds upload → "verified local capital partner" line); two-step funnel (Touch 1 opener, 48-h nudge, Touch 2 offer on reply; urgent listed foreclosures skip it); `engine/reply_negotiator.py` (paste the agent's reply → intents, counter, risk buffers, GREEN/YELLOW/RED/INFO, 3-sentence reply, AGENT_REPLIED + follow-up); `engine/deal_structure.py` (Section 37 / "Item 14" attorney-review rider with CPEA disclosure + tank-sweep inspection, Correa acknowledgment in the assignment, disclosed single-purpose-LLC option, assignment vs double-close net check); `engine/clipboard_skiptrace.py` (queue → manual links → one-click paste → DNC scrub → best mobile → READY_TO_CALL); cockpit: first-touch toggle, paste-reply panel, 🤝 Partners & POF, ⚡ Skip Trace, quant breakdown, structure card | **Done (Phase 6)** |
| **7. Google Calendar Auto-Connector & Real-Time Event Sync** | `engine/gcal_sync.py` (OAuth Desktop client → `setup-calendar` once → `config/token.json`; `calendar_events` outbox with natural keys = deterministic Google event ids); 🔥 agent follow-ups exactly 48 h after each e-mail (moved into calling hours), 📞 call-backs, ⚠️ attorney review 5 PM on the 3rd NJ business day (+ FRFPA cancellation end), 📋 closing milestones, 🚨 priority sheriff sales that move with adjournments, 🎯 10:00 daily goal; SQLAlchemy commit hooks → background push in the cockpit / CLI / swarm, offline queue, two-way pull (deletes respected, moved follow-ups move the CRM, legal dates restored); `sync-calendar`, `calendar_sync` swarm agent, 📅 cockpit button, `/leads/<id>` links | **Done (Phase 7)** |
| **8. True Zero-Click Autonomous Mode** | `engine/gmail_autopilot.py`: the My Setup Gmail address + app password read agent replies over IMAP (INBOX read-only, BODY.PEEK, only new UIDs, bodies downloaded only for matched mail: thread headers → known agent address → street in the subject), quoted history stripped, out-of-office / bounce handling, `inbound_replies` + `interactions.email_message_id`; a plain "still available" sends Touch 2 + LOI by itself in the agent's thread (In-Reply-To / References) after a human-paced delay inside send hours; everything else waits in 🔥 Action Needed for one click (`approve()`); 🚀 paced daily batch (25-60 s apart, 25 / 24 h); 5-minute background poller + `gmail_replies` swarm agent + `manage.py gmail`; actionable-only deck (agent e-mail or callable phone; Phase 0 partners only when reachable, the rest in Skip Trace); ✅ Interested turns the card into Touch 2; 🔥 calendar alert for replies; simple home (one button, live counts, Action Needed, optional card player) with the 12 tabs under Advanced Tools ▾ | **Done (Phase 8)** |
| **8½. Claude-Native Operation** | No dashboard needed: `.claude/commands/` (/inbox, /daily, /status, /reply) drive `manage.py inbox` / `gmail` from a Claude Code chat on the laptop; `autopilot-daemon` + `install-daemon` (macOS launchd) run the inbox hands-free 8 AM-9 PM; the 25/day cap is cold-only (`engaged` replies use `reply_daily_limit`); Gmail Sent is imported as the record (`sync_sent`); Touch 2 answers "buyer or realtor?", "want to see it?", "call me", backup offers; EXPIRED; wrong-parcel listings on HOLD | **Done** |
| **8¾. Firm Offers & 100 Calls a Day** | `engine/offer_math.py` (one firm number: buyer max − $10K, best and final buyer max − $5K, firm / ask-first / skip tiers, certainty checks, no re-trade, live firm-up), negotiator one move and no-number far-apart answers, `PRICING_VERSION` re-price in the cloud, `engine/call_sheet.py` (100 calls in four frozen blocks fitted around classes, chat codes via sealed notes), 40 cold e-mails / day in two opener waves, wider listing harvest (104 ZIPs) | **Done** |
| **9. Lead Sources & Learning at Scale** | NJ permits (demolition/alteration → flipper + condition signals), paid skip-trace provider adapters, older municipal owner layers with deed-match rule (Middlesex 2022, Passaic City 2023, Essex/Passaic 2017), Mercer sheriff list import once its format is verified, outcome-driven weight re-fits once calls are logged | Next |
| **10. Disposition at Scale** | Buyer list growth (more county deed exports + registered web buyers), deal sheets to matched buyers after attorney review, attorney-reviewed templates replacing the drafts, proof-of-funds tracking on bids | Planned |

## Directory structure

```
CLAUDE.md                     ← you are here
.claude/commands/             ← /inbox, /daily, /status, /reply: the operator runs the desk from a Claude Code chat on the
                                laptop (no web dashboard); Claude Code asks once per manage.py command ("always allow")
manage.py                     ← operator CLI (rich): briefing (A ready-to-call / B sheriff+estate spreads / C stacked),
                                lead, underwrite, buyers, stats, server, queue, script, call, occupancy, contract, docs,
                                skiptrace, dnc (+ --suppress-address), match, pii-scan, agent-blast, mail-merge,
                                inspect, stack, buyer-hotzones, walkthrough, bid, today, fast-track, closing, finance,
                                partners, inbound, site, build-site, install-shortcut, calibrate, recalibrate, vault,
                                skiptrace-fast, reply, structure, preflight, db-sync, setup-calendar, sync-calendar,
                                gmail, inbox, call-sheet, autopilot-daemon, install-daemon, swarm passthrough
Launch_Dashboard.command / launch_dashboard.sh / Launch_Dashboard.bat ← double-click launchers (generated by
                                scripts/install_desktop_shortcut.py; path-independent): start the server if needed,
                                wait for /api/health, open the browser
PLAYBOOK.md                   ← operator's step-by-step guide: setup, daily 2-hour routine, first agent calls, contract →
                                attorney review → assignment → paid, taxes
config/settings.yaml          ← all tunables (counties/towns, MAO %, fees, rehab $/sqft, scoring weights, cron)
config/sources/               ← source directories (realauction_nj.yaml: 91 tax-sale sites in target counties)
config/opra_towns.yaml        ← OPRA channel per town (clerk e-mail / portal / call first, source URL each) + the
                                statutory rules and GRC precedents the requests rely on
config/nj_closing_partners.yaml ← NJ title agencies / closing attorneys checked on their own pages (source URL each),
                                county → region, verification resources, quarterly-tax dates and rates (with sources)
config/nj_deal_costs.yaml     ← NJ RTF brackets + graduated fee (P.L.2025 c.69, seller pays; Treasury schedules cited),
                                end-buyer economics (ROI/profit floors, closing, holding, capital), alpha band, fee targets,
                                double-close and negotiation buffers
config/credentials.json / token.json ← the operator's Google OAuth Desktop client and saved sign-in (git-ignored;
                                token chmod 600); tests point both at paths that never exist
config/market_calibration.yaml ← `manage.py calibrate`: per-town / county / statewide lower-quartile of investor purchase
                                price ÷ equalized value + investor share of sales (aggregates only, no parcels or names)
core/states.py                ← NJ / PA / NY: state_for_zip, property_state (state_code → ZIP → NJ), assignable (PA never),
                                follow_terms / contract_terms_line / review_words per state
core/                         ← mail.py (Gmail TLS context from certifi, app-password cleanup, plain-English SMTP / IMAP
                                errors), config loader, polite HTTP client (per-host rate limit, retries, disk cache,
                                host stats), text/address utils (postal_title), NJ business days, geo, ZIP (ZCTA)
                                resolver; pii_scan.py (DB names in git-tracked files → `manage.py pii-scan`)
db/database.py                ← engine/session factory, create + additive migrations, init lock (thread-safe)
db/models.py                  ← ORM: properties, distress_signals, valuations, leads (+ occupancy, FRFPA track, CRM
                                fields, ready_to_call), contacts, interactions, dnc_entries, mail_suppressions,
                                buyer_matches, buyer_bids, closing_milestones, financial_ledger, generated_documents,
                                cash_buyers (+ web registration fields), jv_partners, deed_transfers, listings, agent_runs,
                                scoring_weights, swarm_state, calendar_events, inbound_replies (agent e-mails read from
                                Gmail); interactions.email_message_id threads replies to their lead
db/repository.py              ← idempotent upserts keyed on natural keys; parcel_id = COUNTY-MUN-BLOCK-LOT[-QUAL]
db/snapshot.py                ← `manage.py db-sync`: VACUUM INTO → xz → AES-256-GCM (PBKDF2-HMAC-SHA256, 600k) →
                                data/snapshots/ (< 45 MB parts + manifest); unpack verifies tag, SHA-256, quick_check;
                                ensure_database() (server + launchers) restores a missing / empty DB on a fresh clone
agents/base.py                ← BaseAgent: agent_runs bookkeeping, checkpoints, fault isolation
agents/scrapers/
  njgis_client.py             ← NJGIN MOD-IV parcel API client (queries, radius sales, municipality codes)
  sheriff_sale_agent.py       ← CivilView sheriff sales → parcels → SHERIFF_SALE / VACANT / ESTATE_OWNER
  nj_tax_assessment_agent.py  ← TaxAssessmentAgent (absentee/out-of-state) + CashBuyerAgent (mailing clusters)
  stale_listing_distress_agent.py ← homeharvest active listings: 60+ DOM, price cuts, distress keywords in the
                                `stale_listings:` ZIPs (+ auto-expansion towns); retires listings that left the market
  tax_sale_agent.py           ← RealAuction municipal tax lien sales (live if allowed, else saved-page import)
  owner_records_agent.py      ← imports county owner/deed exports, Newark 2020 snapshot; names buyers; flips
  lis_pendens_agent.py        ← clerk lis pendens / foreclosure filings: Union UCPA, Essex PRESS, Monmouth OPRS live;
                                data/imports/lis_pendens/<county>/ (saved .html / .csv) for the rest → clerk_filings →
                                LIS_PENDENS (+ ESTATE_OWNER) by block/lot, address or unique owner-name match
agents/enrichment/
  municipal_owner_layers.py   ← owner names from Jersey City / New Brunswick / Plainfield ArcGIS layers (PAMS_PIN join,
                                explicit outFields, skip records older than the last deed)
  listing_agent_enricher.py   ← listing-agent contacts (name, brokerage, phones, email) for stale MLS leads
  public_owner_resolver.py    ← foreclosure defendants → OWNER / HEIR_EXECUTOR / RELATIVE / DECEASED; mailing
                                cross-reference (owner lists, deed grantees); entity lookup links
  skiptrace_pipeline.py       ← export top N (CSV+HTML with manual people-search links), import CSV, paste parser
  signal_stacker.py           ← listed distress (foreclosure/absentee/tax lead also on the MLS → ACTIVE_LISTING + agent),
                                portfolio owners (shared mailing / entity name → PORTFOLIO_OWNER), condo-unit ambiguity
engine/
  market.py                   ← per-town sale/assessment ratio, median price, pre-1980 share (from NJGIN)
  equity.py                   ← purchase-money mortgage amortization → likely equity / free-and-clear
  comps.py                    ← public-record comps (equalized assessment ratio method) + percentile math;
                                CompHygiene (package deeds, price / $-sqft / sale-to-assessment bands)
  listing_comps.py            ← homeharvest sold comps ($/sqft method) + subject record lookup, disk cache
  homeharvest_provider.py     ← normalized wrapper around homeharvest (throttled; ProviderBlocked fallback)
  rehab.py                    ← NJ rehab tiers ($25/$50/$85 per sqft + age bumps + roof/HVAC buffer)
  underwriter.py              ← ARV/as-is → outlier guard → tax drag → rehab → fee → MAO 70/75 → anchor → FRFPA →
                                verdict; listing_gap (ask ÷ MAO, striking distance, ARV-vs-ask valuation conflict)
  valuation_guard.py          ← OutlierGuardAgent: re-cleans stored comps + subject guard on every valuation offline;
                                live re-underwrite for thin comp sets (COMPS_NEED_REFRESH)
  fast_track.py               ← listed foreclosures (sheriff sale + MLS): honest tracks, urgent agent script/packet,
                                countdown; portfolio owners: summaries, multi-address script, one letter per owner
  closing_coordinator.py      ← 8 NJ contract-to-close milestones (+ FRFPA recording), business-day deadlines, review
                                gate, disapproval, title order e-mail, partner picker, ClosingAlertsAgent
  finance.py                  ← ledger (income/expense categories), pipeline weighting, 28% reserve, quarterly dates
  inbound.py                  ← web seller / buyer submissions (local API, Formspree/webhook export, mailto text) →
                                lead + consent + underwrite + reply draft / cash_buyers + matching; site config
  today.py                    ← the 2-hour daily checklist (deadlines, 4 blocks) for CLI + cockpit Today tab
  human_copy.py               ← plain e-mail/SMS composition (subject variants, signature, Offer Summary block) + lint
                                (forbidden phrases, em-dashes, markdown, bullets, >110 words above the sign-off)
  autopilot.py                ← step-by-step deal deck (listed foreclosures → due follow-ups → MLS fixers), what/why/
                                action, send (SMTP / mailto / SMS) with edits, outcome buttons, daily goal, KPI pills
  offer_math.py               ← the one firm offer per lead (offer / best and final / tier / certainty checks / locked / firm_up)
  call_sheet.py               ← the daily 100-call sheet: tiers, frozen codes, block script, apply_codes
  quant_pricing.py            ← buyer-implied pricing: RTF / graduated fee, resale costs, buyer P&L, closed-form buyer_max
                                solve, local alpha from the calibration file, quant_offer (buyer_max, walk-away, target,
                                opening), counter_economics, harvest/aggregate/calibrate, recalibrate_all + metrics
  jv_partner_vault.py         ← jv_partners: seed from named repeat buyers (velocity), Phase 0 outreach (plain e-mail /
                                SMS / script), buy-box best_partner, POF upload (data/partners/, chmod 600), pof_language
  reply_negotiator.py         ← agent reply → amounts/intents (counter, available, under contract, POF, bidding war,
                                oil tank, tenants, CO, opt-out) → traffic light vs buyer_max/walk-away (risk buffers) →
                                3-sentence reply + SMS → AGENT_REPLIED, counter, stage, follow-up
  deal_structure.py           ← Item 14 / Section 37 attorney-review rider (assignment, CPEA disclosure, inspection +
                                tank sweep, access, investor disclosure), Correa acknowledgment, disclosed LLC option,
                                compare_structures (assignment vs same-day double close, RTF on leg B, C-9600)
  partner_principals.py       ← partner mailing-address families, likely principals (evidence + confidence), rank,
                                lookup links (people search by name/address, OpenCorporates, NJ business search)
  preflight.py                ← GO / VERIFY / HOLD per deck card, comp talking points, cheat sheet
  gcal_sync.py                ← Google Calendar: OAuth setup (credentials.json → token.json), desired events per lead
                                (follow-up / call-back / attorney review / FRFPA / milestones / sheriff sale / daily
                                goal), calendar_events outbox, pull → reconcile → push, commit hooks + background
                                worker, CalendarSyncAgent
  gmail_autopilot.py          ← Phase 8: read-only IMAP poller (new UIDs, headers first, bodies only for matched mail),
                                match (thread / agent e-mail / street), strip quoted text, auto-reply + bounce handling,
                                reply_negotiator → auto_queued Touch 2 (in-thread, LOI, human delay, send hours) or
                                needs_approval → approve() / dismiss(); paced outbound batch (pick_cards, start_campaign,
                                25-60 s, 25 / 24 h); background poller; status() for the simple home; GmailRepliesAgent
  vip_agents.py               ← VIP pocket-listing agents (sealed note {"vip_agent": e-mail}): a new address in their
                                e-mail → NJGIN parcel (class 2, not suppressed, not the signature) → pocket listing at
                                their price → live underwrite → answered as "still available" (firm number or net ask)
  daniels_law.py              ← Daniel's Law takedown inbox: nondisclosure requests from any sender (body + text / CSV /
                                PDF attachments) → every NJ address / phone suppressed (source daniels_law), our parcels
                                at that street too, recorded with a 10-business-day deadline, never answered by itself
  cold_guard.py               ← cold-mail safety for the one personal Gmail: weekly first-touch ramp, MX / A check on
                                every recipient domain, bounce pause (5+ AND > 8% in 7 days, resettable), Gmail block
                                codes → 7-day pause, quiet-inbox check
  firm_outbox.py / swarm_firm.py / streams/ ← the research firm (see "The 10-stream research firm")
  partner_blast.py            ← the operator's own short note to a county's best buyers + investor agents (sealed note
                                `partner_blast`, preview to the operator's inbox, any day 8-8, 45-90 s apart); auto_run
  ceo_audit.py                ← forensic audit of every e-mailed house (desk task `audit`, report to the operator)
  lead_scoring.py             ← the clone score: which listings get a cold opener (offer at 78%+ of ask, best first)
  listing_facts.py            ← living area + rents the listing itself states → property sqft + live re-value
  clipboard_skiptrace.py      ← Fast Skip-Trace Mode: queue (exempt estates → vacant sheriff → lis pendens → absentee),
                                parse pasted people-search pages (never fetched), rank, DNC scrub, save, READY flip
  operator_setup.py           ← My Setup: validate + write settings.local.yaml and .env (password never returned)
  opra_generator.py           ← OPRA tax-list requests (commercial-purpose certified), sent / due / received tracking
  tax_list_import.py          ← town tax-delinquent spreadsheet (CSV/XLSX) → TAX_DELINQUENT signals by block/lot
  site_build.py               ← static funnel build + publish gate (operator details, disclosures, no foreign contacts)
  scoring.py                  ← motivation / viability / priority with reasons (+ CRM engagement, stack bonus,
                                striking-distance boost); ready_to_call(); strategy brief
  briefing.py                 ← briefing sections shared by CLI + cockpit (ready, high-spread, stacked, counts)
  agent_outreach.py           ← B2B listing-agent packets: two cash options, unrepresented-buyer language, LOI, mailto/
                                SMS copy/SMTP (25/day), OFFER_SENT_TO_AGENT + 48h follow-up, opt-out → DNC
  virtual_inspector.py        ← Street View/satellite/FEMA/listing links, condition flags from MLS text, NJ remote
                                checklist, photo / video-walkthrough request messages
  direct_mail.py              ← pre-auction / estate / landlord letters → deals/mail_batches/<ts>/ (PDF, HTML,
                                Click2Mail CSV, manifest); proof watermark; suppression; mark_mailed
  disposition.py              ← buyer hotzones (town + product + price band), walkthrough window/scripts, buyer_bids
                                (invite → walked → bid → accepted/backup), accept → assignment / JV auto-fill
  frfpa_classifier.py         ← occupancy facts → FRFPA track (exempt vs covered) + covered-deal monetization
  compliance.py               ← DNC (FTC 31-day data, internal, Daniel's Law), calling hours, can_call()
  scripts.py                  ← battle cards: playbooks A–E, objection matrix, never-say lists, resources
  contracts.py                ← LOI / PSA draft / assignment / JV / deal sheet → deals/<property_id>/ md+html+pdf, gated
  crm.py                      ← log_call, follow-up cadence, confirm_occupancy (re-price), record_contract, queues
  debrief.py / ai.py          ← rule-based post-call coach; optional Claude note (redacted payload, opt-in)
  buyer_matcher.py            ← top-5 recorded cash buyers per top deal (geography, price, units, rehab, recency)
web/app.py + web/static/      ← local cockpit (FastAPI, 127.0.0.1 only, Host/Origin guard): 🏠 Home (Phase 8: 🚀 one
                                button, live counts, 🔥 Action Needed approvals, optional card player; /api/simple/*,
                                /api/replies/<id>/approve|dismiss); everything below sits under "Advanced Tools ▾":
                                🎯 Step-by-Step Deck (#/autopilot: command bar with KPI pills / My Setup / swarm
                                refresh / OPRA, step-by-step player, kanban),
                                🏛️ Records (OPRA, uploads, clerk filings), 🤝 Partners & POF (vault), ⚡ Skip Trace,
                                Today, dashboard,
                                battle station, Fast Track, Ready to Call, Agent LOI Blast, Inspector & Mail,
                                Walkthroughs & Bids, Closing & Money; serves site/ at /site/* (web.public_hosts may
                                reach only /site/* and POST /api/inbound/*)
site/                         ← static seller page + cash-buyer registration (site.js reads generated config.js;
                                `manage.py site --build` for GitHub Pages / Netlify); config.js + site_dist/ ignored
swarm/orchestrator.py         ← `python -m swarm.orchestrator` (list | run | job | run-all | daemon | status)
swarm/runner.py               ← dashboard refresh: quick (offline re-analysis) | full (daily pipeline) in a background
                                thread, one at a time, per-step progress for GET /api/swarm/status
swarm/self_improvement.py     ← audits health/coverage/spreads → logs/swarm_intelligence.md; tunes weights;
                                auto-adds high-spread towns (swarm_state.auto_expansion)
docs/nj_data_sources.md       ← verified data-source report (what works, how, limits, manual checklist)
docs/recon/                   ← raw recon: legal_rules.md, comps_listings.md, assessment_owner_deeds.md,
                                tax_sale_clerk_opendata.md, public_owner_layers.md, nj_owner_records_client.py
data/imports/                 ← operator-downloaded files (owner_lists/, deeds/, tax_sales/<Town>/) — git-ignored
data/exports/                 ← skip-trace queues (CSV/HTML) — git-ignored
data/snapshots/               ← the ENCRYPTED database snapshot (wholesaling.db.xz.enc[.partNN] + manifest.json) —
                                git-ignored while the repository is public (sent to the laptop as a private download)
deals/<property_id>/          ← generated LOI/PSA/assignment/JV/deal sheets — git-ignored (names sellers)
deals/agent_blast/, deals/mail_batches/ ← agent review pages and letter batches — git-ignored
logs/                         ← swarm_intelligence.md (committed); *.log (ignored)
scripts/national_autopilot.py ← standalone Mac-local national sender + reply / bounce poller (launchd; see "The national sender runs on the Mac"
                                and "24/7 Mac runner"); deploy/install_mac_runner.sh + com.maharsh.wholesale.plist install it;
                                engine/safe_state.py (checksummed state) and engine/push_notify.py (ntfy + Healthchecks) serve it
scripts/install_desktop_shortcut.py ← writes the three launchers + a Desktop copy (`manage.py install-shortcut`)
.github/workflows/            ← ci.yml (pytest); desk.yml (the cloud desk, self-chaining) + night.yml (overnight hand-off:
                                5:17 AM refresh, 7:00 start) + kicker.yml (cron net, unreliable here); deploy_site.yml (GitHub Pages: pii-scan + site tests + build-site
                                --check, from repository variables; skipped until SITE_FORM_ENDPOINT is set)
tests/                        ← pytest; parsers run against saved real pages in tests/fixtures/ (clerk/ = UCPA,
                                PRESS, OPRS pages with every party name replaced by an invented one)
wholesaling.db                ← SQLite database (git-ignored: contains names/addresses)
```

## Data-source access rules (learned 2026-10-26; details in docs/nj_data_sources.md)

- Automated: NJGIN parcels, CivilView sheriff sales, Census ZCTA, City of Newark ArcGIS snapshot,
  homeharvest (low volume, cached; Realtor.com ToS caveat). A refusal (403 → `ProviderBlocked`) is honored: the
  process sends Realtor.com nothing for `stale_listings.blocked_cooldown_hours` (`homeharvest_provider.mark_blocked`,
  stored in swarm_state `listing_provider_blocked` for the next process), and listing comps fall back to public records.
- **Manual download → automatic import** (the agents parse the files): county tax-board owner/deed
  exports (taxrecords-nj.com: robots.txt `Disallow: /`), RealAuction tax-sale pages (firewall serves
  browsers only), Essex TaxDataHub (reCAPTCHA). OPRA requests to tax collectors are the scalable route.
- **Realtor.com closed to generic crawlers (read 2026-12-17 on the VM)**: its robots.txt now has `User-agent: *` / `Disallow: /` (only
  ads.txt allowed) and an allowlist of named search / AI bots. `/frontdoor/graphql` is not named; the blanket rule covers it. Every
  homeharvest path (refill, sniper, sold comps, `listing_lookup`, the importer's live check) therefore requests nothing and reports
  "robots". That is a real disallow, not our parser: keep failing closed. Supply comes from Duet Sellers, research packs, RentCast
  within its caps and county / city open data.
- Never: impersonate a browser, solve/bypass CAPTCHAs, accept click-through terms for the operator, or
  crawl paths a robots.txt disallows. If a source starts refusing us, record it in agent_runs and fall back.
- Municipal ArcGIS owner layers (learned 2026-10-27, `docs/recon/public_owner_layers.md`): query only our
  leads' PAMS_PINs with an **explicit field list** — the Plainfield vendor layer carries raw SSN columns that
  must never be requested. Skip the Middlesex `mcgisportal` parcels service (looks like an accidental exposure).
- People-search sites (TruePeopleSearch, FastPeopleSearch, CyberBackgroundChecks) and entity search
  (NJ Business Name Search, OpenCorporates) are **manual links the operator clicks**; results come back via
  paste/CSV import. No scraping (ToS), no OpenCorporates API (key + share-alike licence). Voter-file lookups
  are not used (use restrictions).
- National DNC data is a manual download from the operator's FTC account (first 5 area codes free), loaded
  with `manage.py dnc --load`; it is stale after 31 days.
- County clerks (learned 2026-10-28, `docs/nj_data_sources.md` §6.2): Union UCPA, Essex PRESS and Monmouth OPRS
  are plain HTTP forms with no robots.txt and no CAPTCHA → automated, one search per document type per run.
  Passaic PRESS (robots `Disallow: /`), Hudson Acclaim (click-through terms), Bergen / Middlesex / Camden BrowserView
  (reCAPTCHA) and Mercer (login modal) are manual: the operator saves results into data/imports/lis_pendens/.
  A filing becomes a signal only on block/lot, address or a **unique** owner-name match — never on a guess; Newark
  name lookups in the City's 2020 snapshot count only when the deed book/page is unchanged in today's MOD-IV.
- Mercer sheriff sales are not on CivilView and mercercounty.org returns Akamai 403 to automated requests
  (robots.txt included): manual, never worked around.
- People-search pages in Fast Skip-Trace Mode (`engine/clipboard_skiptrace.py`, learned 2026-10-29): the operator opens the
  manual link, copies the page and pastes it; the code parses the clipboard text only and never requests those sites.
- OPRA (`engine/opra_generator.py`): the operator sends each request; every request certifies the commercial
  purpose (true for house buying, required by 47:1A-5(f)); one agency per request; follow the town's own channel
  (portal-only towns get the text to paste); never OPRAmachine (it publishes replies with owner names).

## NJ Legal & Market Rules (encode these in logic and scripts)

Operating rules, not legal advice — have a NJ real estate attorney review the contract templates
once. Full citations, statute text and open VERIFY items: `docs/recon/legal_rules.md`.

### Attorney Review (3 business days)
- Source: *N.J. State Bar Ass'n v. N.J. Ass'n of Realtor Boards*, 93 N.J. 470, modified 94 N.J. 449
  (1983); codified for licensees at N.J.A.C. 11:5-6.2(g). Covers 1–4 family / vacant one-family lot
  contracts **prepared by a licensee with a fee interest**; either party's attorney may disapprove
  for any reason.
- Count: delivery of the fully signed contract to **both** parties = day 0; the next 3 days that are
  not Sat/Sun/NJ legal holidays (N.J.S.A. 36:1-1, incl. Lincoln's Birthday, Good Friday, Election
  Day) end the period. Disapproval may go by fax, e-mail, personal delivery or overnight mail
  (*Conley v. Guerrero*, 2017). Code: `core/dates.py::nj_business_days_after()`.
- A wholesaler-as-principal contract is **not legally required** to have it — we include it
  voluntarily (protects the seller, reduces CFA exposure). Nothing is "binding", marketed to buyers,
  or charged for (title, inspection) until review ends with no disapproval.

### Tax Sale Certificates (N.J.S.A. 54:5) — verified, with corrections
- Interest is **bid down from 18%**; below 1% bidders bid a **premium** (earns no interest, returned
  on redemption). So 18% is the *maximum bid rate*, not a cap on the holder's return.
- On redemption the holder also gets a **redemption penalty on the certificate amount: 2% if >$200,
  4% if >$5,000, 6% if >$10,000** (54:5-61), interest on subsequent taxes at the town's delinquency
  rate (8% on first $1,500 / 18% above), and capped costs.
- There is **no redemption deadline**: the owner can redeem **until final judgment**. "2 years" is
  only the earliest a third-party holder may **file** foreclosure (municipality: 6 months; abandoned
  property: anytime). Judgments can be reopened only within 3 months (jurisdiction/fraud).
- Since **P.L.2024, c.39** (July 10, 2024) and *Roberto* (N.J. 2025), holders can't keep surplus equity;
  the owner may demand a sheriff sale/auction before final judgment to preserve equity.
- Why prime targets: equity-rich, cash-poor owners facing loss of the property; the certificate is
  redeemed from sale proceeds at closing. Aged certificates + stacked municipal liens = urgency.
  Always get the collector's certified redemption figure before offering.

### Judicial Foreclosure timeline (NJ is a judicial-foreclosure state)
1. **Notice of Intention to Foreclose** (Fair Foreclosure Act, N.J.S.A. 2A:50-56): 30–180 days before filing.
2. **Complaint + Lis Pendens** with the county clerk (N.J.S.A. 2A:15-6); **35 days** to answer (R. 4:6-1).
   Owner-occupied 1–4 family owners may use **Foreclosure Mediation**. Debtor may cure until judgment.
3. Uncontested → **Office of Foreclosure** → **Final Judgment** → **Writ of Execution**; the sheriff must
   hold the sale within **150 days** of the writ.
4. **Sheriff Sale** (salesweb.civilview.com). **Adjournments, N.J.S.A. 2A:17-36 as amended by P.L.2019,
   c.71 (eff. July 28, 2019): five total — 2 at the debtor's request, 2 at the lender's, 1 by
   agreement — each up to 30 calendar days**; more only by court order for cause. (Correction: the
   "two 28-day adjournments" figure has no statutory basis; 14 days was the pre-2019 rule. Court
   stays can use up the debtor's free adjournments — *Lazarus v. Tawil*, 2025.) Scripts never advise
   an owner on postponing a sale (that's a regulated "distressed property service").
5. After the sale: **10 days** to object/redeem (R. 4:65-5; 60 days with a bankruptcy filing). Surplus
   funds go to the owner by court motion. CWPP (P.L.2023, c.255) gives the owner/next of kin/tenant a
   right of first refusal at the upset price.
- Wholesale angle: listings give defendant, address, docket, plaintiff and **upset amount** (≈ payoff).
  Equity = value − upset − other liens. Typical NJ timeline from first notice ≈ 3–4.5 years.

### Foreclosure Rescue Fraud Prevention Act (N.J.S.A. 46:10B-53 to -68) — enforced in code
- Covers **owner-occupied 1–4 family homes in foreclosure or 90+ days delinquent**. Whether a plain
  wholesale purchase is covered is unsettled → **we treat these leads as covered**.
- Requirements if covered: notarized contract in **14-pt bold** with statutory notices; **10-business-day
  cancellation** (no deed signed before it ends); contract recorded within 10 business days; owner
  receives **≥ 82% of fair market value**; closing at an attorney/title office; lienholders notified.
  Penalties: treble damages, civil penalties, and it can be a crime.
- `engine/frfpa_classifier.py::classify()` decides coverage from occupancy facts. **Exempt**: not in
  foreclosure / not 1–4 family, entity owner (trusts are *not* exempt), confirmed tenant-occupied or vacant;
  **presumed exempt** (screening only): VACANT signal, absentee estate, absentee owner. **Covered**:
  presumed owner-occupied, estate with unknown occupancy (an heir living there is an owner-occupant),
  operator-confirmed owner/heir occupancy. Servicer tax-bill addresses are not evidence of absence.
- Covered leads are priced at ≥ 82% of as-is FMV. When 70% MAO is below that floor, `covered_track()` picks
  **WORKABLE_82_PCT_FLOOR** (a 75%-of-ARV buyer still leaves ≥ $10K), else **EQUITY_RESCUE_REFERRAL**
  (0.9·FMV − debt > $75K: refer to a listing agent/counselor — no referral fee while unlicensed,
  N.J.S.A. 45:15-3), else **FRFPA_BLOCKED**.
- Gates in `engine/contracts.py`: never generate a PSA for a covered lead (attorney drafts the statutory
  form); LOIs for covered leads ≥ the floor; a *presumed* exemption needs operator-confirmed occupancy
  (`crm.confirm_occupancy`, which re-prices) before any offer below the floor; no offer documents on
  EQUITY_RESCUE_REFERRAL / FRFPA_BLOCKED. `crm.record_contract` uses the later of attorney review and the
  10-business-day FRFPA cancellation before anything is marketed.

### Consumer Fraud Act & wholesale transparency (N.J.S.A. 56:8-1 et seq.)
- Unconscionable practices or misrepresentations → **treble damages + attorney fees** (56:8-19); AG
  penalties $10K/$20K. *D'Agostino v. Maldonado*, 216 N.J. 168 (2013): an "I buy houses" investor was
  liable under the CFA. Any violation of another law is a CFA violation in an AG action (2022 amendment).
- Every script, ad and contract says: we are **investors/principals, not licensed agents**; we **may
  assign the contract** to another investor; the seller should have an **attorney** review; no pressure.
  Never claim to be a cash buyer if we will assign; every marketing claim must be true and provable.
- Licensing risk: NJ has no wholesaling statute; repeatedly assigning contracts for fees can look like
  unlicensed brokerage (N.J.S.A. 45:15-1/-3: $5K/$10K per transaction; fee may be uncollectible).
  Bill **A4278 (2026, pending)** would require a license and a 30-day cancellation right. Market only
  the contract/equitable interest, only after attorney review ends; never pay unlicensed referral fees.
  Taking title (double close) is the most conservative structure.

### Calls, texts and personal data
- TCPA/TSR: call 8am–9pm recipient time; scrub against the National DNC registry (data ≤ 31 days old;
  first 5 area codes free, $85 each after); honor internal DNC requests within 10 business days and keep
  them 5 years; no prerecorded/AI/ringless voicemail to cell phones without consent. *Coffey v. Fast
  Easy Offer* (9th Cir. 2026): "we buy houses" outreach can be telemarketing.
- NJ (N.J.S.A. 56:8-119 et seq.): telemarketers must **register annually** with the Division of Consumer
  Affairs; within the first 30 seconds state name, company, phone number and purpose; no caller-ID spoofing.
- Enforced in code (`engine/compliance.py`, `engine/crm.py`): the cockpit shows a number as callable only
  inside 8am–9pm Eastern and not on any DNC list; numbers not covered by fresh FTC data are flagged
  "unscrubbed"; a DNC call outcome adds the number to the internal list immediately; Daniel's Law requests
  go in with source `daniels_law`. Listing agents' advertised numbers are B2B but still honor stop requests.
  Two-party-consent states (CA, FL, PA, MD, MA, WA, …): ask before recording. The optional AI coach sends
  only the town, deal numbers and redacted notes — never names, phones or street addresses.
- **Daniel's Law** (N.J.S.A. 56:8-166.1): on a nondisclosure request, stop disclosing that person's home
  address/phone (including mailing lists and vendor sharing) within **10 business days**; strict
  liability, $1,000+ per violation (N.J. Supreme Court, Aug. 2026). It is why NJGIN owner names are blank.
  **The takedown inbox** (learned 2026-11-10, `engine/daniels_law.py`, enforced in code): reports and digests print
  street addresses, so a request can come from anyone (a covered person or a privacy assignee). Every new INBOX header
  whose subject or sender may be a request (Daniel's Law, 56:8-166.1, nondisclosure, removal / privacy request, a
  privacy-assignee domain) gets its body read, attachments included (text, CSV, PDF), to the end; when the subject +
  body name the law or a do-not-disclose demand, every NJ address in it goes on `mail_suppressions` (source
  `daniels_law`) along with our own parcels at that street in that town (property or owner mailing address, stored
  form), and every phone on the internal DNC list. The request is recorded once in swarm_state `daniels_law_requests`
  (counts, sender domain, deadline = 10 NJ business days; no name, address, subject or body). Nothing is answered by
  itself. Calendar: a ⚖️ deadline event (9:00 on the deadline) plus a line in the ✅ actions and the 📊 status until
  the operator confirms with a sealed note `{"daniels_law": "<id>", "done": true}`; `{"suppress_address": "..."}` /
  `{"suppress_phone": "..."}` add what the parser missed (a scanned attachment). Run log: `daniels_law` count.

### Phase 3 operating rules (virtual B2B machine) — enforced in code
- **READY_TO_CALL** (`scoring.ready_to_call`): an underwritten lead with a callable contact (phone not on a DNC
  list, or a listing agent's e-mail) and an offer path. Listed leads must be within striking distance
  (75% MAO ≥ 75% of ask, no ARV-vs-ask conflict > 1.6×); unlisted leads need a deal verdict. Never
  EQUITY_RESCUE_REFERRAL / FRFPA_BLOCKED / SHORT_SALE_ONLY.
- **Listing-agent offers** (`engine/agent_outreach.py`): we are an *unrepresented buyer*; the agent may act as a
  disclosed dual agent or transaction broker only as the listing agreement and NJ rules allow — never imply we
  pay them or ask for part of their commission. Offers never exceed ask; the anchor is ≤ 90% of ask; listings
  below 75% ask-to-ceiling are not contacted. Every e-mail carries the investor/assignment disclosure, the
  operator's postal address (CAN-SPAM — SMTP refuses to send without it) and an opt-out line; ≤ 25 personalized
  e-mails per rolling 24 h; SMS is copied and sent by the operator, never automated. FRFPA-gated or
  occupancy-unconfirmed foreclosures get a no-price *inquiry*. An opt-out puts the agent on the internal DNC list.
- **Stacking**: distinct signal families (foreclosure, listing, absentee, tax, estate, vacant, code, portfolio)
  add +12 / +18 / +25 motivation for 2 / 3 / 4+ families; portfolio owners group only on absentee mailing
  addresses (no servicer, city-hall or care-of mailings) and entity names — never on a person's name alone.
- **Direct mail** (`engine/direct_mail.py`): letters never promise to stop, postpone or negotiate a foreclosure;
  they list HUD counseling / Legal Services of NJ, the investor + assignment disclosure, attorney review and
  (for an occupied home) the FRFPA protections; leads we can already call are skipped; suppressed addresses
  (`dnc --suppress-address`, Daniel's Law source `daniels_law`) are never mailed; without operator name, phone
  and postal address a batch is a watermarked PROOF that `--mark-mailed` refuses.
- **Remote disposition** (`engine/disposition.py`): no buyer invitation, walkthrough or bid before the seller
  contract's attorney review (and, if FRFPA-covered, the 10-business-day cancellation) has ended. Buyers are
  introduced as "my buying partner — the investor I may assign the contract to"; they may bring their own
  contractor. Walkthroughs start the next business day (tenant notice), one shared block per house.
  `bid_amount` is the buyer's total price (contract + fee); a bid below our contract price can't be accepted;
  accepting fills the assignment (or JV) with the buyer's legal name — unnamed mailing-cluster buyers must
  give one first; other open bids become backups.

### Phase 4 operating rules — enforced in code
- **Valuation guard** (`engine/comps.py`, `engine/underwriter.py::outlier_guard`, `engine/valuation_guard.py`):
  comps drop package deeds (one price + deed date on 2+ parcels — NJGIN's sales code shows "A" on them, so it
  can't be trusted), prices outside $40K–$2.5M (cap lifted when the subject's equalized value or ask is > $1.2M),
  $/sqft outside $60–850 when the area is stated, and sale-to-equalized-assessment outside 0.5–2.0. The subject
  ARV is capped to 1.25× a live ask when above 1.6× ask, else to 1.25× the equalized assessment when above 3.5×
  it, and always to $850/sqft of known living area (OUTLIER_CAPPED, confidence ≤ 40). Non-class-2 parcels are
  NON_RESIDENTIAL: PASS when unlisted (valued at the equalized assessment), unit-of-a-larger-parcel when listed.
  Capped / non-residential valuations are never READY_TO_CALL and never get an agent offer.
- **Listed foreclosures** (`engine/fast_track.py`): tracks follow the numbers — CASH_OFFER (exempt, deal verdict,
  best ≥ 60% of ask), FRFPA_FLOOR_OFFER (≥ 82% FMV, attorney-drafted), CONFIRM_OCCUPANCY (presumed exemption),
  SHORT_SALE (a cash offer the agent submits to the lender — the short-sale negotiation stays with the agent and the
  seller's attorney), EQUITY_MONITOR (no lowball), NO_OFFER. Scripts and packets never offer to stop, postpone or
  negotiate the sale, never imply paying the agent, always disclose investor / assignment.
- **Closing** (`engine/closing_coordinator.py`): recording a contract opens 8 milestones (+ FRFPA recording) with
  NJ-business-day deadlines; attorney review concludes the business day after its deadline unless a disapproval is
  recorded (which voids the contract and cancels the file); walkthrough / assignment steps refuse to complete while
  review is open. Closing books the fee once (idempotent ledger key).
- **Money** (`engine/finance.py`): 28% of net profit is reserved; due dates, thresholds and SE-tax factors come from
  `config/nj_closing_partners.yaml` with their IRS / NJ sources — update them every January. Not tax advice.
- **Inbound** (`engine/inbound.py`, `site/`): pages make only provable claims (no testimonials, no timelines, the
  seller pays normal seller costs incl. the realty transfer fee) and carry the investor / assignment / attorney-review
  / foreclosure-help disclosures. A phone is called only with the form's consent checkbox; that consent covers a
  National-registry number for this inquiry, but internal / Daniel's Law stops always win. Honeypot field rejects bots.
  `web.public_hosts` (a tunnel) can reach only `/site/*` and `POST /api/inbound/*`. Static mode sends submissions to
  a third-party form service (Formspree) — the operator's account holds them until exported and ingested.
- **Partners** (`config/nj_closing_partners.yaml`): only firms verified on their own page with a source URL; "investor"
  claims are quoted evidence, not endorsements — confirm assignment / double-close insurance by phone and check
  licenses (NAIC / DOBI) before use.

### Phase 5 operating rules — enforced in code
- **Human copy** (`engine/human_copy.py`): every e-mail is a 3-5 sentence plain note (aim < 85 words, hard limit 110
  above the sign-off), first name + `Full Name | Company` + phone signature, no stock phrases ("I hope this email
  finds you well", "opportunity", "excited", "formal letter of intent", …), no em-dashes, no markdown, no bullets
  above the signature. Everything required sits under `--- Offer Summary ---` (`--- Details ---` for a no-price
  inquiry): terms, unrepresented-buyer wording, investor / may-assign disclosure, postal address, opt-out. Copy
  says "I'm an investor buying for myself or a partner investor", never "we're cash buyers"; "off-market" only when
  the house isn't listed. tests/test_human_copy.py lints every track; the live packets are linted too.
- **Autopilot** (`engine/autopilot.py`): an edited e-mail must keep the postal address and the opt-out line or it
  isn't sent; texts are copied, never automated; "Interested" generates the written offer only through the LOI
  gates (no price on a presumed / covered FRFPA lead); one send = one logged interaction + 48-hour follow-up.
- **My Setup** (`engine/operator_setup.py`): writes only git-ignored files (settings.local.yaml, .env chmod 600),
  never returns the app password; `WHOLESALING_LOCAL_SETTINGS` / `WHOLESALING_ENV_FILE` point tests and demos at
  scratch files. "Live mode" = name, company, 10-digit phone, e-mail, postal address with ZIP.
- **Public site** (`engine/site_build.py`): published only when `build-site --check` passes (operator details from
  SITE_* repository variables, every disclosure present, no e-mail / phone but the operator's and the HUD / LSNJ
  help lines, no stray files) after pii-scan.

### Phase 6 operating rules — enforced in code
- **Pricing model** (`deal.pricing_model: quant`, `engine/quant_pricing.py`, `config/nj_deal_costs.yaml`): the end buyer's max
  price is the lower of (a) the closed-form solve where a rehabber still clears ≥ 15% net ROI and ≥ $45,000 after rehab + 10%
  contingency, 1.5% buyer closing, six months of taxes / insurance / utilities, 11% + 2 points capital (interest on half the rehab),
  a 5% commission + 0.5% seller closing and the seller's NJ Realty Transfer Fee (+ graduated fee over $1M) on the resale, and
  (b) alpha × ARV − rehab, where alpha ∈ [0.68, 0.80] = 0.70 + 0.5 × (local q25 − statewide q25) ± a density nudge, q25 being the
  lower quartile of recorded investor purchase price ÷ equalized value per town (≥ 8 purchases), county (≥ 20) or state
  (`config/market_calibration.yaml`, refreshed by `manage.py calibrate`). `mao_walkaway` = buyer_max − $10K (stored as
  `mao_aggressive`), `mao_target` = price at 16% ROI − the $15K / $20K / $25K fee by ARV band (stored as `mao_conservative`),
  `opening_offer` = target × 0.88, never above 90% of a live ask (stored as `anchor_offer`); the breakdown lives in
  `assumptions_json["quant"]`. The FRFPA 82% floor, guard flags and verdict rules are unchanged; `covered_track` uses the
  effective alpha. `fixed_pct` restores the classic 70% / 75% math. Measured on 2026-10-29 across all 2,042 valuations: striking
  distance 253 → 234 at the 75% gate and 180 → 171 at 78% (losses are alpha-bound thin markets and sub-$250K deals where the
  $45K floor binds; gains in Edison / New Brunswick / Union towns), end-buyer ROI at buyer max median 16.4%, min 15.0%.
- **Funding partners first** (`engine/jv_partner_vault.py`): until `autopilot.partners_needed` (3) partners are ACTIVE with a
  proof of funds on file, the deck opens with Phase 0 cards. Partner copy says what is true (the public deed fact, the
  operator's own intro line from `operator.intro`), proposes a JV with both as principals and no referral fee, and carries the
  investor / attorney-review lines, postal address and STOP. Offers say "acquiring with our verified local capital partner
  (proof of funds attached | available on request)" only when `best_partner(need_pof=True)` finds one whose buy box covers the
  deal; the document is attached only with `pof_share_ok`. POF files live in `data/partners/<id>/` (git-ignored, chmod 600).
- **Two-step funnel** (`autopilot.first_touch: opener`): an agent we have never written to gets Touch 1, the two-line
  availability question (no price, no link, no attachment; only the operator's name, phone, one company + postal line and the
  one-clause "no more" opt-out). Silence → one-line nudge at 48 hours. A reply (logged as AGENT_REPLIED) brings the lead back as
  "They replied: send the offer" with the priced note and the full Offer Summary (Touch 2). Listed foreclosures inside
  `urgent_days_to_sale` (14) skip the opener. `first_touch: offer` sends the priced note first.
- **Reply negotiator** (`engine/reply_negotiator.py`): the counter is checked against the buffered walk-away (oil tank $12K,
  tenants $9K, CO $2.5K from `negotiation:`); GREEN accept at ≤ walk-away (fee = buyer_max − counter), YELLOW counter at
  buyer_max − $12K when that is ≥ 92% of their number (the reply states the rehab, tax and carry figures), else RED hold at the
  walk-away with a 14-day drip; best-and-final is never above the walk-away; a counter below the FRFPA floor or a PASS /
  referral / short-sale verdict yields no price; "available" hands off to Touch 2; a proof-of-funds ask routes to the vault
  (or "call your top 3 matched buyers"); an opt-out suppresses the agent immediately. Every priced reply carries the Offer
  Summary and passes the copy linter (≤ 3 sentences, < 90 words above the sign-off).
- **Item 14 rider & structure** (`engine/deal_structure.py`): the rider is gated like the LOI, references the "No Assignment"
  section as numbered in the parties' contract (Section 37 on the current Form 118; Item 14 on the old NJAR form), asks for the
  CPEA property-condition statement (P.L.2024, c.32, N.J.S.A. 45:15-16.87(e)) and the flood addendum, a 10-business-day inspection
  with a tank sweep and escrow holdback, access for inspectors / partners / assignees, and tells the seller the buyer is an
  investor who may resell or assign for profit and may take title in an entity (CFA: nothing hidden). The assignment carries the
  Correa / Weintraub acknowledgment. Double close is recommended when the seller refuses the rider or the spread exceeds $30K;
  the net check charges transactional funding, both closings and the RTF (+ graduated fee) on the full B-to-C price; taking title
  in an LLC adds the C-9600 (10 business days) and GIT/REP-3 notes. The LLC membership-interest route is always disclosed.
- **Fast skip-trace** (`engine/clipboard_skiptrace.py`): only unlisted, underwritten leads with nobody to call enter the queue;
  pasted numbers are classified before they are saved (DNC numbers stay visible with confidence 0 and never callable;
  unscrubbed = not callable until fresh FTC data is loaded); wireless + recently reported ranks first; relatives are saved only
  for estates / deceased owners; READY_TO_CALL is recomputed on save.

### Day-1 deal-desk rules (learned 2026-10-29) — enforced in code
- **Partner families** (`engine/partner_principals.py`, `manage.py vault --unmask [--gis]`): cash buyers are grouped by a
  mailing key recomputed from the stored address (older rows kept the state in the key); untouched duplicate partners of
  one family are merged. Rank = 3 × purchases in 36 months + 6 × flips + $ deployed / $500K (≤ 12) + 4 per priority
  county + recency + 3 for a multi-LLC operator. A principal is named only from records we hold (imported owner lists /
  deed exports, parcels, deed transfers, contacts, cash-buyer links) at the same mailing address or owning the parcel at
  it; > 4 people at one address = a shared office (no principal). Every name carries basis + confidence; suppressed
  (Daniel's Law / stop) addresses are never shown or linked. Partner phones from a pasted people-search page are DNC-
  classified like any other number (a JV pitch is still a sales call) and never saved when on a list.
- **Comp kinds** (`engine/comps.py`): a detached house is never valued off condo units, townhouses, units in a 4+ story
  building, an address that sold more than once in the window, or 3+ sales on one street with an identical assessment
  (a townhouse row); condos / townhouses only off condos / townhouses (MOD-IV "COND", qualifier C…, MLS type); no
  new construction (built in the last 4 years) for a subject older than 30 years; listing comps beyond 2.5 × the radius
  or outside 0.6–1.6 × the median $/sqft are dropped; a thin listing set (< 6) more than 50% from the recorded sales
  yields to the recorded sales. The outlier guard re-applies all of it to stored comps.
- **FRFPA fair market value** (`engine/underwriter.py::frfpa_fmv`): the 82% floor uses the highest of our as-is
  estimate, the equalized assessment and 85% of a live ask — never our distressed-percentile number alone.
- **Pre-flight** (`engine/preflight.py`, `manage.py preflight --out data/exports/...`): every deck card is GO / VERIFY /
  HOLD. HOLD (comps flagged for refresh, < 3 comps, mismatched comp kinds, confidence < 45, ARV > 1.5 × ask, capped or
  non-residential) never reaches the deck. Listed foreclosures whose payoff exceeds our walk-away (SHORT_SALE track) come
  after the MLS fixers, labeled "lender short sale (low odds)"; a SHORT_SALE or CONFIRM_OCCUPANCY listing whose
  walk-away is under 60% of the ask is NO_OFFER.
- **Open at the payoff** (learned 2026-10-29, `engine/fast_track.py::offer_numbers`): a listed foreclosure whose payoff
  (sheriff upset) is above our opening but within our walk-away opens at the payoff (next $1,000), never above the
  walk-away or 90% of the ask; e-mail, text and the attached LOI share the number. Below the payoff the seller needs
  the lender's short-sale approval, which doesn't come before a sale date. The payoff still excludes the seller's
  commission and closing costs: ask the agent what the seller must net.
- **Partner copy** (`engine/jv_partner_vault.py`) says "distressed NJ deals", never "off-market": most deals the desk
  finds are listed (stale MLS fixers, listed foreclosures).
- **Sheriff payoff** (learned 2026-11-01, `agents/scrapers/sheriff_sale_agent.py::parse_detail_page`): CivilView's
  "Approx. Upset" field is often the old amount due (Bergen's sheriff prints "the approximate upset price listed below is
  not accurate"). The notice's own figure wins as `upset_amount` ("the upset price … is $530,000.00", "ESTIMATED UPSET …
  BID AMOUNT", "estimated upset price is … which includes interest, costs"); `payoff_estimate` = the highest of that,
  the field and the amount due (a plaintiff may also bid below its debt) and is stored as `amount_owed`;
  "subject to approximately $X … taxes, water" is `prior_liens`. `known_debt` = payoff + prior liens, and the outlier
  guard re-prices any valuation whose known debt moved, offline, on the next pass (quick or full refresh).

### Cloud-to-laptop database snapshot (learned 2026-10-29) — enforced in code
- `db/snapshot.py` carries the database between the cloud session and the operator's laptop as one encrypted file:
  AES-256-GCM (a wrong passphrase or one changed byte fails before anything is written)
  under a key derived by PBKDF2-HMAC-SHA256 (600,000 iterations, random salt) from a random 32-character passphrase
  (57-symbol alphabet, ~186 bits). (Fernet was considered and not used: it is AES-128-CBC + HMAC.)
- The passphrase lives only in `.env` as `DB_SYNC_KEY` (git-ignored, chmod 600) — never in the snapshot, the manifest,
  a commit or a log. manifest.json holds sizes, SHA-256 sums and table counts, nothing else.
- The repository is public, so `data/snapshots/` is git-ignored and pushing a snapshot was refused (2026-10-29): the file
  goes to the operator as a private download (the app's file card) and is dropped into `data/snapshots/` on the laptop.
  Committing one is a deliberate `git add -f` after the repository is made private, with pii-scan run first (it reads
  the snapshot bytes like any tracked file and must find 0 names). If the passphrase may have leaked, re-pack with
  `--new-key`.
- Unpack never overwrites a database that has data without `--force`, and `--force` moves the old copy to
  `data/backups/` first. `manage.py server` and the launchers unlock a missing / empty database (DB_SYNC_KEY from
  .env, or one prompt) and refuse to start on an empty database while a snapshot is waiting.

### Phase 7 operating rules — Google Calendar (learned 2026-10-29) — enforced in code
- **Access** (`engine/gcal_sync.py`): one data scope, `calendar.events` (events only: no e-mail, contacts or calendar
  settings), plus `openid` + `userinfo.email` at sign-in only to learn which account signed in. The operator's own
  "Desktop app" client in `config/credentials.json`; `setup-calendar` (or 📅 Connect in the cockpit) runs the browser
  consent once and writes `config/token.json` chmod 600. Both files are git-ignored.
- **Which calendar** (learned 2026-10-29): `setup-calendar --account <email>` pre-selects that account (`login_hint`)
  and refuses a sign-in as anyone else (nothing saved); `--calendar <email>` writes to another calendar the signed-in
  account may edit ("Make changes to events"), the fallback when a school / work Google Workspace blocks unverified
  apps (that calendar's default notifications then apply: reminders on an event belong to the account that made it).
  The choice lives in settings.local.yaml (`calendar.account`, `calendar.calendar_id`), never in a committed file.
  Switching account or calendar deletes this app's events (private property `njw=1`, nothing else) from the old
  calendar with the old token, resets the outbox and re-creates everything on the new one.
- **7-day sign-in** (OAuth app left in "Testing"): every connect stores `connected_at`; a 🔑 "Re-connect Google Calendar
  sync" event lands 6 days later at 10:15 with the exact `setup-calendar` command (`calendar.reconnect_reminder_days`,
  0 = off once the app is published), because the operator only reads the calendar and an expired sign-in is silent.
  An app left in "Testing" loses its refresh token after 7 days: the sync then reports "sign in again" and keeps
  everything queued; publishing the app (unverified is fine for one user) avoids it.
- **Events**: agent follow-up = exactly `calendar.followup_hours` (48) after the e-mail's logged time, moved to 10:00
  the next calling day when that lands outside 8am–9pm Eastern or on a Sunday (the CRM queue keeps its own 10:00 slot);
  call-backs at the CRM follow-up time; attorney review at 5:00 PM on the 3rd NJ business day after the contract date
  (`nj_business_days_after`, holidays skipped), FRFPA cancellation end at 5:00 PM when later; pending closing
  milestones at 9:00 on their due date; sheriff sales as all-day events for at most `sheriff_sale_limit` (25) leads
  (listed foreclosures with an offer path, then ready-to-call, then priority); one recurring 10:00 daily-goal event.
  Leads under contract get milestone events instead of follow-ups. Nothing is created in the past.
- **Sync**: `calendar_events` rows are keyed (`followup:<lead>:i<interaction>`, `review:<lead>:<date>`, `sale:<lead>`,
  `daily_goal`, …) and the Google event id is derived from the key, so re-runs, lost rows and a second machine update
  instead of duplicating. Commit hooks (after_flush → after_commit) queue the touched leads and a background thread
  syncs them; sync sessions carry `session.info["gcal_worker"]` so they never re-trigger. A sync commits after pull +
  reconcile and before any push, so no SQLite write lock is held while Google is called (a slow / offline Google
  never stalls the cockpit's own writes). Offline / 5xx / rate
  limits leave rows queued (attempts + last_error); the cockpit re-syncs every `background_minutes`, the swarm runs
  `calendar_sync` every 15 minutes and at the end of every pipeline.
- **Two-way**: pull first. An event the operator deleted becomes `dismissed` and is never re-created; a moved
  follow-up / call-back moves `lead.next_followup_at`; a moved daily goal keeps the operator's time; a moved attorney
  review, FRFPA date, milestone or sheriff sale is put back (legal facts). Our own cancellations (a newer touch, a
  disapproval, a closed lead) delete future events only; past events stay as history.
- **Privacy**: events may carry the street, county, ask, upset, our offer / walk-away, the listing agent's business
  contact and the dashboard link. Never a homeowner's or defendant's name or phone (call-backs say "the number is on
  the lead card", where the DNC + calling-hours checks run); no agent phone when it is on the internal or Daniel's
  Law list; an address under a Daniel's Law / stop suppression (property or owner mailing address) appears only as
  "lead #<id>", without the CivilView link.

### Phase 8 operating rules — Gmail autopilot & the one-button home (learned 2026-11-02) — enforced in code
- **Reading the inbox** (`engine/gmail_autopilot.py`): the My Setup Gmail address + app password (SMTP_USER /
  SMTP_APP_PASSWORD in .env) on imap.gmail.com:993. INBOX is selected **read-only** and every fetch is BODY.PEEK, so
  nothing in the operator's Gmail is marked read, moved or deleted. Each check reads only UIDs above the last one
  seen (per account + UIDVALIDITY in swarm_state); the first check looks back `lookback_days` (14). Headers come first.
  A body is downloaded only for a bounce or a message matched to one of our leads:
  1. In-Reply-To / References hold a Message-ID we sent or received (`interactions.email_message_id`); else
  2. the sender is a listing agent we wrote to (their street in the text picks the listing, else the one we wrote to
     last); else
  3. an unknown sender's subject names a street we e-mailed about (this one always waits for approval).

  Unmatched mail is never downloaded or stored. A matched reply keeps only the agent's own words: quoted history,
  Outlook header blocks and "Sent from my iPhone" are stripped, capped at 4,000 characters. Out-of-office and
  automatic replies are ignored. A bounce takes the dead address off the agent's card (noted, phone kept). One
  e-mail per Message-ID (unique `inbound_replies.message_id`), so a second poller in another process never
  processes or sends twice (the auto-send claims its row with a conditional UPDATE).
- **What goes out by itself** (`auto_send_touch2`, default on): only Touch 2, and only when every one of these holds:
  - the reply says available, with no number and no other topic (tank, tenants, CO, POF, bidding war, estate,
    short sale, under contract, stop);
  - its only question, if any, is "what's your offer?";
  - it matched by thread or by the agent's own address;
  - the priced packet builds with no warning and its LOI generates;
  - pre-flight shows no price blocker: FRFPA, payoff, condo / townhouse unit, unit count, sheriff sale inside 10
    days, outlier / non-residential, ARV above every comp, confidence under 50;
  - a listed foreclosure is on the CASH_OFFER track.

  It goes out in the agent's own Gmail thread (In-Reply-To / References, "Re:" subject) with the one-page LOI, 4-11
  minutes after the reply and only inside `send_hours` (8 AM to 8 PM Eastern), logged as OFFER_SENT_TO_AGENT with
  the 48-hour follow-up. Nothing newer may have happened on the lead; otherwise it waits for approval.
- **What waits for the operator**: every counter, accept, question, POF ask, bidding war, risk item or under-contract
  note goes to 🔥 Action Needed with the light (🟢 DEAL WORKS AT $X — Your Est. Profit = buyer_max − their price;
  🟡 counter; 🔥 hold) and the negotiator's drafted answer.
  - One click (`approve()`) sends it in their thread. An edited answer must keep the postal address and the opt-out
    line (CAN-SPAM).
  - A priced answer attaches an LOI at that price through the normal gates (`contracts.generate`).
  - An opted-out agent gets nothing.
  - Nothing negotiates by itself.
  - An opt-out reply ("no more", "remove me") suppresses the agent at once.
  - A 🔥 calendar alert (key `reply:<lead>:r<id>`, color sage) lands ~10 minutes after a reply that waits (inside
    calling hours). It carries the street, the light and the numbers, never the agent's message (it may name the
    seller). It disappears when the reply is approved or dismissed.
- **The 🚀 batch** (`start_campaign` / `run_daily_outbound_autopilot`): today's deck in money order (urgent listed
  foreclosures, due follow-ups, MLS fixers). It picks only cards that have the agent's e-mail and pre-flight GO or
  VERIFY. Short sales, cards with warnings and priced notes with a pre-flight blocker stay for the card player. Each
  send goes through `autopilot.send` (same gates and logging), 25-60 s apart (`pace_seconds`), inside the rolling
  25-per-24-hours limit and `send_hours`, one batch at a time, ⏹ Stop between e-mails. Texts are never automated.
- **Actionable-only deck** (`autopilot.actionable`): a card appears only with the agent's e-mail or a phone that is
  on no stop list (internal / Daniel's Law always win). Leads whose reply waits in Action Needed or the Touch 2 queue
  are off the deck. Phase 0 partner cards show only partners with an e-mail or a DNC-clear phone (a JV pitch to a
  person's phone is a sales call). The rest wait in ⚡ Skip Trace (`needs_lookup`). A phone / e-mail that reaches the
  linked cash-buyer record later is paired onto the partner (`pair_contacts`).
- **✅ Interested on a call** (`agent_outreach.last_touch`): the listing agent saying "send it" on the phone
  (SPOKE_NEEDS_OFFER with a listing-agent contact) counts as their answer. The card turns into Touch 2 (priced
  note, LOI on SMTP) right away, even when they were called before any e-mail.
- **The home page** (`#/`): the giant button, live counts (e-mails sent today, replies found, offers delivered, next
  auto-check), Action Needed and the optional card player. The 12 tabs and the lead search sit under "Advanced
  Tools ▾" (`#/autopilot` is the full step-by-step deck with the kanban). The UI copy says "AI" (operator branding).
  The reply reader and negotiator are rule-based: no model is called and nothing leaves the laptop but Gmail.
- **Send failures are sentences, not 500s** (learned 2026-11-02: the Send button showed a bare "Internal Server Error"
  because `autopilot.send` only converted RuntimeError, so smtplib / ssl exceptions escaped):
  - `core/mail.py`:
    - certifi certificates for SMTP (465 SSL / 587 STARTTLS) and IMAP (the python.org macOS build has no CA store
      until "Install Certificates.command");
    - `clean_app_password()` drops spaces / hyphens;
    - `explain()` turns sign-in, certificate, bad-recipient, network and limit errors into one actionable
      sentence, never containing the password;
    - `GmailSendError(fatal=…)`: sign-in / certificate / network failures stop a batch after the first card.
  - `operator_setup.sync_from_disk()` (called by `smtp_ready()` and `gmail_autopilot.credentials()`) picks up
    settings.local.yaml / .env edits made outside the running server by mtime.
  - The send endpoint returns:
    - 409 for Gmail failures;
    - 503 for "database is locked", naming the refresh step and warning that a sent e-mail may already be in Sent;
    - for anything else, the app-wide handler answers JSON and writes the traceback to `logs/server.log`
      (`manage.py server`, rotated, git-ignored).
  - A failing offer PDF becomes a warning (the e-mail no longer claims "attached"). The calendar commit hooks log
    and never break a save.
  - ⏹ Stop refresh (`swarm/runner.stop()`, `POST /api/swarm/stop`) skips the remaining steps.
  - 🔌 Test Gmail (`POST /api/setup/test-gmail`, `manage.py gmail --test [--send-test]`) signs in to both servers
    and says which side fails and why.
  - SQLite runs WAL with busy_timeout 120 s (agents checkpoint per lead, so locks are short).
  - Gmail hanging up (learned 2026-11-02: "SMTPServerDisconnected: Connection unexpectedly closed" on the 4th offer
    of the first `inbox` run): `deliver` tries again after 5 s and 20 s (`outreach.smtp_retry_waits`) on a transient
    failure only (`core/mail.is_transient`: hang-up, 421 / 4xx, connection reset; never a refused sign-in,
    certificate, refused address or blocked port). When the line dropped while the message itself was going out, the
    Sent folder is searched for its Message-ID first (found = sent; can't look = stop and say "check Sent"), so an
    agent never gets two offers. One inbox run sends its offers 8-20 s apart (`reply_pace_seconds`) and stops at the
    first failure every e-mail would share; the rest stay queued, the failed one is re-queued by the next check.
- **First live replies** (learned 2026-11-02):
  - A broker's iPhone signature ("Sample Real Estate", "Over 20 Million Dollar Sales Volume") was read as a $20M
    counter plus an estate sale. Fixes:
    - `strip_quoted` now cuts at a sign-off line ("Sincerely," / "Thanks," / "--") and at "sent from my iPhone"
      anywhere on a line;
    - ESTATE ignores "real estate";
    - a counter outside 0.2-2.5x the larger of ask and ARV is dropped with a warning.
  - A short reply naming the attorney ("Yes. Attorney") answers our opener's "or already in attorney review?". It
    reads as UNDER_CONTRACT (attorney_ambiguous): the draft asks them to confirm and asks for the first call (no
    congratulations), with a 7-day follow-up.
  - Touch 2 after a reply opens "Thanks for getting back to me on <street>." When the LOI is generated it says
    "The 1-page written offer is attached"; if the PDF fails, it falls back to "I'll send over the written offer
    today".
  - A company name equal to the operator's own name is printed once in the signature.
  - One sure way to send the offer (a logged "still available" with no offer out yet):
    - The lead page's ✉️ Next e-mail to the agent box (`GET /api/autopilot/<id>/card`) and the reply panel's
      ✉️ Send this offer from Gmail now both go through `autopilot.send`. Touch 2 goes in the agent's thread
      (`gmail_autopilot.reply_thread`), and any queued / waiting reply for the lead is closed
      (`resolve_open_replies`), so the queue never sends a second offer.
    - ⏩ Send the offer now (`POST /api/replies/<id>/send-now`) skips the 4-11 minute wait with every other check.
    - "✉️ Send my offer instead" sits on Action Needed cards with no number ("Yes. Attorney").
    - The box defers to Action Needed when the waiting reply named a number.
    - Nothing else goes out while a row is "sending".
    - Every inbox check re-reads replies still waiting with the current parser (`refresh_open_replies`). A
      counter the new reading drops is cleared on the lead.
### Claude-native operation (learned 2026-11-02, operator's 25 openers → 8 replies in 90 minutes) — enforced in code
- **The interface is a Claude Code chat on the laptop**, opened in `~/realestateauto`. The slash commands in
  `.claude/commands/` run the CLI:
  - `/inbox` → `manage.py inbox --json`;
  - `/daily` → refresh, `gmail --dry-run`, `gmail --run`;
  - `/status`;
  - `/reply <house> <words>` → `gmail --find` + `gmail --reply LEAD --body-file F [--price N]`.

  The web dashboard is optional (`pkill -f "manage.py server"`). A cloud Claude session has no route to the laptop's
  Gmail (SMTP 465 / IMAP 993 are blocked there, and the app password lives only in the laptop's .env), and its
  Gmail connector may be signed in to another account: answer agents from the laptop.
- **Hands-free** (`manage.py autopilot-daemon`, installed in macOS launchd by `manage.py install-daemon` as
  `com.khatri.wholesale.autopilot`, log in logs/daemon.log): every 5 minutes between 8 AM and 9 PM Eastern it runs
  `run_inbox`:
  1. import Gmail Sent;
  2. read new replies;
  3. send every "still available" offer;
  4. keep the calendar in sync.
- **The 25/day cap is for cold e-mail only** (`outreach.daily_email_limit`: openers, first offers, nudges to agents
  who never wrote back). Anything to an agent who replied (`engaged`: Touch 2, approved answers, /reply, in-thread
  follow-ups) counts only against `reply_daily_limit` (150, under Gmail's ~500). The 25 openers of 2026-11-02 had
  silently queued every Touch 2 ("daily limit reached").
- **Gmail is the record** (`gmail_autopilot.sync_sent`): replies the operator types in Gmail itself (phone, web,
  another computer) in a lead's thread are imported from the \Sent folder (found by its special-use flag, any
  language):
  - an offer when the text says "Option 1: $X" or "offer … $X", else a follow-up;
  - the waiting / queued reply is closed, so the autopilot never sends a second offer on top.
- **What the agent asked shapes Touch 2's first line** (`reply_negotiator` intents, `agent_outreach.build_packet(reply_flags=…)`):
  - ASKS_ROLE ("buyer or a realtor?") → "I'm the buyer: an investor … not a realtor …";
  - ASKS_SHOWING ("interested in seeing it?") → photos / video first, walked during the inspection period (no car,
    no claim of a partner we don't have);
  - CALL_ME → "I'll give you a call; … here they are in writing", follow-up at the next call slot (~3 h, 9 AM-8 PM);
  - BACKUP ("contract but not sure it's going through", and a bare "Yes. Attorney") → "a clean backup offer in case
    the current contract doesn't go through";
  - EXPIRED ("Listing expired") → a no-price "if the owner still wants to sell" note, which waits for approval.

  A leading "yes" answers our "is it still available?". A leading "no," / "sorry," never negates what follows ("No,
  sorry it sold" is sold). These four flags are auto-send eligible; numbers, risk topics and other questions still
  wait.
- **Wrong parcel = HOLD** (`preflight.listing_parcel_miles`): when the MLS listing's own coordinates are more than a
  mile from the parcel it was linked to (2026-11-02: "14 Example Ave, Iselin" sat on a South River parcel 10.4 miles
  away; 25 of 1,410 listings), the card is HOLD, so it is off the deck, never auto-priced, and the negotiator drafts a
  no-price "confirm beds / baths / sqft / condition" note. `stale_listing_distress_agent` no longer links a parcel
  more than `MAX_PARCEL_MILES` (1.0) from the listing (a county-wide fallback hit the same street in another town).
- **Second-morning replies** (learned 2026-11-03):
  - "Never happen… We are at 470.00" is a REJECT with a $470,000 counter: a 3-digit number after "we are at" /
    "wants" / "under contract at" is thousands even with decimals ("469.9" = $469,900); a bare "$150.00" (HOA, fee)
    stays literal and "HOA is $X" is never a price. When they're under contract with someone else (this reply or an
    earlier BACKUP), the RED answer keeps us the backup at the walk-away, never above it.
  - **Facts before a price** (`reply_negotiator.fact_check_issue`): when pre-flight says the price rests on the wrong
    comps (a condo unit priced off other units' sales, a 3-family off 1- and 2-family sales) or on the wrong house (HOLD:
    wrong parcel, outlier, low confidence), "still available" gets a no-price answer: it answers their question (buyer
    or realtor, want to see it, call me, backup) and asks for the one fact (same-size unit sales + HOA; the rent roll;
    beds / baths / sqft / condition / net). `kind = "fact_check"`, no LOI, logged AGENT_FOLLOWUP_SENT. It goes out by
    itself (`auto_send_fact_check`, default on) under the Touch 2 conditions, and `approve()` never attaches an offer
    LOI to it (before this, approving the wrong-parcel note attached an LOI priced off the other house).
  - `gmail --approve / --dismiss / --send-offer / --reply` take the street ("14 Example") as well as the id: unique
    match only, streets that start with the words first, leads we e-mailed first.
  - `autopilot-daemon --daily-openers N [--openers-at 10:30]` (and `install-daemon` with the same flags) sends the 🚀
    batch once per weekday after that time, inside send hours, under the 25 / 24 h cap; the day is claimed in
    swarm_state (`daemon_daily_openers`) before the first e-mail. Off unless the flag is given.
- **Hands-off operation** (learned 2026-11-03, the operator wants no dashboard and updates in the cloud chat):
  - `manage.py set-gmail [--email]` saves a new app password typed at a hidden prompt in the operator's own Terminal
    (never pasted into a chat), keeps the rest of .env (DB_SYNC_KEY), and tests both Gmail servers.
  - 📊 `desk:<YYYYMMDD>` (gcal_sync.desk_status_event, `calendar.desk_status_event`, color graphite, all day, free, no
    reminder): the Mac's daily report on the calendar, rebuilt on every full sync (the daemon kicks one each cycle):
    sent / replies / waiting counts in the title; WAITING ON YOU with the exact `gmail --approve "<street>"` command,
    going out next, Gmail failures, offers sent, answered without a price, calls, cold e-mails in 24 h. Streets and
    numbers only (no agent message text, no homeowner names; suppressed addresses as "lead #<id>"). A cloud Claude
    session can't reach the Mac, so its scheduled check-ins read this event (and the 🔥 reply / follow-up events) through
    the Google Calendar connector and report in the chat.
  - The daily-goal event no longer points at the dashboard ("🎯 Daily outreach: N agent e-mails (autopilot)").
  - The daemon reads the inbox 8 AM-9 PM but sends only inside `send_hours` (8 AM-8 PM): run_inbox(send=in_send_hours()).
  - `inbox` prints progress on stderr while it paces the sends ("next one in 14 s"), so a pause never looks like a hang.
  - A 🔥 reply alert is timed from when the Mac READ the reply (the later of `received_at`, Eastern, and `created_at`,
    UTC → Eastern), not from when the agent sent it: replies read hours late (Mac asleep, no daemon) used to get no
    alert at all because it landed in the past.
- **One yes for the whole inbox** (learned 2026-11-03, the operator came back to a full inbox):
  - `gmail --approve-all [--yes]` (`gmail_autopilot.approve_all`) lists every drafted answer waiting on the operator,
    asks once, and sends each through `approve()` (LOI at the drafted price, CAN-SPAM lines, stop list), 8-20 s
    apart, stopping at a Gmail failure every e-mail would share.
  - Rows matched only by a street in the subject, rows with no draft, and agents who asked to stop are left for a look.
  - `/go` (`.claude/commands/go.md`) is the one command for a Claude Code chat on the Mac: pull, inbox, one question,
    approve-all, install the daemon if missing, today's batch, calendar sync, a short report.
  - A cloud session can't use a Mac folder unless the Mac offers it under Remote Control; that isn't available to every
    account yet, so the desk runs in a Claude Code session on the Mac itself.
- **The Mac runs itself** (learned 2026-11-03, the operator handles calls only; `engine/mac_desk.py`):
  - **Self-update:** every 30 minutes (`autopilot-daemon --update-every`) the daemon fetches its branch. New commits
    are pulled with `pull --rebase` (local commits kept), and `pip install -e .` runs when pyproject.toml changed;
    then the daemon restarts on the new code (os.execv).
    - Uncommitted edits are parked in a named stash ("autopilot self-update …: local edits parked"), never merged
      half-way into running code.
    - A conflict aborts the rebase and the Mac keeps the code it had.
    - **A Claude session on the Mac commits and pushes its own code fixes right away, without asking** (the
      operator asked never to be asked to commit), so nothing gets parked.
  - **Unattended desk agent** (`.claude/commands/autopilot.md`): while replies with a draft wait, inside 9 AM-7 PM,
    at most every `--agent-every` (90) minutes, the daemon runs `claude -p <the autopilot prompt>`. That is headless
    Claude Code on the operator's own sign-in, found by `mac_desk.find_claude` or recorded by `install-daemon`.
    - Its `--allowedTools` are only manage.py inbox / gmail / lead / script and Read: no edits, no other shell.
    - It approves drafts that fit, writes its own short answer when a draft doesn't fit (`gmail --reply`), and
      leaves accepts, call requests and legal / tenant / foreclosure questions for the operator (their 🔥 event
      stays).
    - Its report goes to logs/agent.log.
  - `gmail --reply --price N` refuses N above the lead's walk-away (`mao_aggressive`) unless `--over-walkaway`
    (the operator only), so no unattended run can be talked above it.
  - A bounced agent e-mail with a phone on the card sets the next call slot, so the call lands on the calendar.
  - Signature IDs are not prices: `reply_negotiator._ID_NUMBER` drops "License #: 0897105", "Lic#", "MLS #",
    "NMLS" numbers before amounts are read (a Redfin license number had read as an $897K counter).
  - The 🔑 calendar re-connect event says how to publish the OAuth app, so the 7-day sign-in stops for good.
  - "Please call me" answered by e-mail: the follow-up the answer set (the call slot, under 20 h after the e-mail) is
    the calendar event, titled "📞 Call <agent> about <street> (they asked you to call)", not a 48-hour follow-up.
- **The cloud desk** (learned 2026-11-03, the operator can't keep a laptop open; `engine/cloud_desk.py`,
  `.github/workflows/desk.yml`):
  - **Runtime:** GitHub Actions every 15 minutes, which reaches Gmail directly. It reads replies 8 AM-9 PM and sends
    8 AM-8 PM: Touch 2, fact checks, `auto_approve`, the 10:30 openers. Then it syncs the calendar. The data refresh
    (run-all) runs at ~5:17 AM, and an encrypted backup goes out after 8 PM. One run at a time (concurrency group).
  - **Turning it on:** three repository secrets, SMTP_USER, SMTP_APP_PASSWORD and DESK_KEY (≥ 16 random characters).
    Until they exist, every run exits in its first step.
  - **State:** `data/cloud/state.enc` in the Actions cache: database + settings.local.yaml + token.json +
    credentials.json, AES-256-GCM under HKDF(DESK_KEY). It is restored with prefix `desk-state-` and saved under a new
    key every run.
    - A cache-service failure is not a lost cache (learned 2026-11-11: "Failed to GetCacheEntryDownloadURL" read as a
      miss, the desk started from the previous night's backup and re-sent five e-mails it had sent that day). A miss is
      retried once; the backup is used only when `gh cache list` shows no `desk-state-` entry at all, otherwise the run
      sends and saves nothing. Task `forget` + input `state` = a run id drops that run's saved state (one that started
      from a stale backup), so the next restore picks the newest good one.
    - The repository is public: runs print one JSON line of counts (stderr to /dev/null). No message text,
      addresses or names ever reach the log.
  - **Handoff, no command:** the first run with no state mails itself "[njw-cloud] ready for the handoff" with its
    X25519 public key, derived from DESK_KEY.
    - The Mac daemon checks Sent every 30 minutes (`mac_handoff`). It seals its database + config to that key and
      mails them to itself as "[njw-bundle] db <stamp> i/n" parts (12 MB each, SHA-256 in the body).
    - It then writes `data/runtime_cloud.json` and goes idle (self-update and config hand-over only).
    - A later `setup-calendar` on the Mac sends a "config" bundle the cloud applies on its next run.
    - Bundles open only with DESK_KEY; the nightly backups use the same format, so a lost cache restores from the
      newest one (up to a day old).
  - **What goes out without a person** (`gmail_autopilot.auto_approve`, `auto_approve: true`):
    - no-price notes (facts first, numbers on hold, listing expired, under contract);
    - holds / counters / backups at or under the walk-away, only when the agent's number was stated plainly
      (`ParsedReply.counter_explicit`: right after "wants" / "is at" / "would take" ...).
    - Accepts, unclassified questions and signature numbers stay for the operator.
    - Their calendar alert is a call ("📞 COUNTER-OFFER RECEIVED: call <agent> about <street>" / "📞 Call <agent>
      about <street>: they replied"), since the operator handles calls only.
  - **Acting from a cloud Claude session:** `workflow_dispatch` (the inputs are public: ids only, never text or a
    price):
    - task `approve` + reply #: send the drafted answer;
    - task `dismiss` + reply #: a call settled it;
    - task `offer` + lead #: the lead's next e-mail, the same as `gmail --send-offer` (Touch 2 at the desk's own
      price, with the Offer Summary and the LOI, in the agent's thread).
    - task `note` + a **sealed note** (learned 2026-11-03: the operator reports calls in the chat): JSON items
      `{"lead", "reply", "price", "over_walkaway", "call", "channel", "notes", "followup_at", "agent_phone",
        "close_replies"}` ("followup_at" with no "call" sets the next touch after the reply) sealed with
      `manage.py cloud --seal <pub>` to the desk's X25519 public key. Every run prints that key as `pub`.
      - The public run page shows only ciphertext, and only repository writers can dispatch.
      - `apply_note`: a reply goes through `send_custom_reply` (signature, address, opt-out; price → LOI, refused
        above the walk-away unless the operator chose `over_walkaway`, e.g. when the stored valuation is for the
        wrong parcel); a call goes through `crm.log_call` (debrief source `chat_note`) after the reply, so its
        follow-up is the next call.
      - Calendar: a missed call becomes "📞 Try <agent> again … (no answer last time)"; a conversation becomes
        "📞 Call <agent> back … (check in)" carrying the chat note's facts. Only `chat_note` notes reach the
        calendar: Claude keeps them to business facts, never a homeowner's name or phone.
      - Every call script ends with a voicemail line.
      - `street` (in place of `lead`: a unique street match) and `agent_email` + `agent_name` (learned 2026-11-04: "please
        contact Geri, who I've CC'd" while the agent travelled): the colleague is saved as the listing agent's e-mail and
        the item's `reply` goes to her in the same thread (`send_custom_reply(to=...)`).
      - `close_replies` (learned 2026-11-04, Claude reads the business inbox through the Gmail connector, read-only):
        a reply Claude settled (a polite no, "sharing with the sellers") is dismissed with the reason, so the desk
        sends nothing more on it and its call-sheet row says "SKIP TODAY: settled by e-mail". A no ("no where
        close", "best of luck") is a REJECT even on a HOLD listing: never a second fact-finding note.
  - **After the handoff the Mac never writes to the calendar** (learned 2026-11-03: its background sync overwrote
    the cloud's 📊 report with its stale copy). `gcal_sync.handed_off()` reads `data/runtime_cloud.json`: then
    `configured()` is False and `sync()` talks to no one. `setup-calendar` on the Mac saves the new sign-in and
    mails it to the cloud at once. When the Mac's Gmail app password no longer works, it first asks for a new one
    at a hidden prompt (`set-gmail`). The Mac's original password had been pasted into a chat, so it gets revoked.
  - **Every call event carries a word-for-word call script** (`gcal_sync.call_brief`, "--- Call script (word for
    word) ---"): reply calls, "call me" follow-ups and 48-hour follow-ups. The operator is new to real estate
    (2026-11-03: "give me full scripts for everything"), so every script, here or in the chat, is spoken lines, not
    hints. It holds:
    - the house (multi-family, beds / baths / sqft / year / days on market / ask);
    - our open / aim / walk-away, or "Don't name a price" with the pre-flight reason, never above an offer
      already sent; an ask-first house whose own number needs a check (no living area, old comps: "agree to
      nothing" on the call sheet) gets no yes on the call either, only "let me run it" and the square-footage question;
    - the exact opener (name, phone, purpose) and a "bad time" line;
    - who we are, and the questions for that fact kind (condo, units, basics);
    - the answers to "what's your offer?" (priced, too low, their number under / over the walk-away; or no price),
      "wholesaler / assign?", "proof of funds?" and "want to see it?";
    - "let me check and get back to you" for anything else;
    - the closing line and the never-say rules;
    - "tell Claude in the chat what they said".

    48-hour follow-ups say the call is optional (the morning batch e-mails the nudge). From the cloud, events
    carry no dashboard link, and the 📊 report says "by the cloud desk".
- **Google Voice** (learned 2026-11-03, the operator's number is Google Voice on the business Gmail):
  - Voice has no API for software to send texts or place calls; automating its web app would break Google's terms
    and "never impersonate a browser". Automated texts / AI calls to cell phones are also off-limits (TCPA; texts are
    never automated here).
  - So the desk **reads** Voice: with "Forward messages to email" and "Get voicemail via email" on in Voice settings,
    texts (`…@txt.voice.google.com`, "New text message from (xxx) xxx-xxxx") and voicemails (`voice-noreply@google.com`,
    "New voicemail from …") land in the inbox the desk already reads.
  - `gmail_autopilot.voice_kind / voice_phone`: a notification is read only when its number is a listing agent we
    contacted (`Known.phones`); any other number is never downloaded. `strip_voice` keeps the agent's words (no footer,
    links or "Transcript:").
  - The reply is analyzed like an e-mail (`match_method` voice_text / voice_mail, channel sms_in / voicemail) but
    never answered by itself: `auto_touch2_block` / `approve()` refuse it.
  - `from_email` is stored empty: replying to the Voice relay address would send an SMS from the operator's number.
    `reply_thread` skips voice rows, so later e-mails never thread onto them.
  - Its calendar event is "📞 Call <agent> about <street>: they texted you / left you a voicemail", with the drafted
    text (`sms_text`) to send by hand.
- **One firm offer, final and on the record** (learned 2026-11-03, the operator: "every offer we are giving are complete
  lowballs" and "when we give the offers, they are final"; $5K-$10K fees are fine). `engine/offer_math.py` is the only
  place a price is decided; the e-mail, LOI, call scripts (battle card, calendar, call sheet), strategy brief, pre-flight,
  fast track and negotiator all read `firm_offer()` / `locked()`:
  - buyer_max from `quant_pricing` (unchanged floors); **offer = buyer_max − $10K** (`fees.target_fee`), ≤ 90% of the ask;
    **best and final = buyer_max − $5K** (`fees.min_fee`), ≤ the ask; no anchor discount, no ranges, one move only;
  - FRFPA 82% floor raises the offer (a floor above the final = no offer); a listed foreclosure's payoff between offer and
    final becomes the offer (next $1K); a payoff above the final = lender short sale, no firm number;
  - tiers: **firm** (final ≥ 80% of ask and every certainty check passes) states the number; **ask_first** (65-80%, or a
    certainty issue) asks what the seller needs and says yes at or under the final; **skip** (< 65%, HOLD, no-offer
    verdict, broken valuation) is not contacted;
  - certainty checks: pre-flight not HOLD, living area on record, median comp sold ≤ 12 months ago (`firm.max_comp_age_months`),
    ARV ≤ 1.05 × the top comp, no move-in-ready retail wording without distress words, unit count / condo comps confirmed,
    FRFPA occupancy confirmed;
  - `locked()`: nothing later states less than a written offer, nothing ever exceeds the final;
  - negotiator: their number ≤ final (less tank $3.5K / tenants $9K / CO $1.5K buffers, never under a sent offer) =
    accept (with "Before you accept, confirm: …" for any certainty issue); within 92% = "my best and final is $X";
    more than 25% apart and no number in writing yet = "too far apart", **no number**, 30-day check-in;
  - auto-answers: priced ones only when the agent stated the number plainly and the lead passes every certainty check;
    no-number ones ("too far apart", "not now", ask-first Touch 2) go out by themselves;
  - rehab: the listing description sets the tier (`rehab.apply_description`: "as is" / "needs work" → MEDIUM / HEAVY,
    $30 / $55 / $110 per sqft + age bumps, 0 / 5 / 10% extra contingency); `reprice()` re-reads it;
  - `offer_math.PRICING_VERSION`: the cloud desk re-prices every stored valuation (~20 s) on its first run under new
    rules, on every refresh and on task `recalibrate`; waiting drafts are rebuilt when their numbers change;
  - firm-up (task `firmup` does only this, today's call-sheet houses first whatever their reach, ~13 s each, ≤ 45 in
    15 minutes): the daily refresh re-values up to `call_sheet.firm_up_daily` (30) ask-first listings whose only gap is stale
    data live with recent sold MLS comps; a number an agent names on a call that fits the final is written only after
    the same live re-value clears the certainty checks.

  Nov 3 data after the re-price: 4 firm, 226 ask-first, 1,042 skip among 1,272 listed leads (447 of the skips are
  under 65% reach). tests/conftest.py pins the classic gates for the shared fixtures; `@pytest.mark.production_gates`
  tests run the live rules.
- **100 calls a day** (learned 2026-11-03/04, the operator: "I can make ... like 100 a day"; `engine/call_sheet.py`):
  - each weekday the desk builds one sheet (≤ `crm.call_queue_size` 100; 25 on Saturday, none Sunday) and freezes it
    (swarm_state `call_sheet`), so "A07" means the same call all day: T0 replies waiting, T1 sheriff sale ≤ 21 days, T2
    due follow-ups (≤ 4 tries), T3 firm offers, T4 ask their number; one row per phone (≤ 3 streets), never a fax or a
    stopped number, nothing re-called within 2 days (T0-T2 excepted);
  - calendar: four `callblock:<YYYYMMDD>:<A-D>` events (25 rows each, one word-for-word script), fitted around the
    operator's own events (classes) read with `CalendarAPI.busy` (a block shrinks to a ≥ 40-minute gap, never past
    8:30 PM); a lead on the day's sheet gets no separate follow-up event that day;
  - reporting: "A01 vm, A02 340 roof, A03 send, A04 stop, A05 cb thu 2pm" in the chat → Claude seals one note of
    `{"code", "result", "notes"}` items (`manage.py cloud --seal <pub>`), task `note` → `call_sheet.apply_codes`: every
    listing on that phone is logged; "send" e-mails the firm offer; a number ≤ final is written only with certain
    numbers (else the live re-value first, else held for the call-back); "stop" = internal DNC; `manage.py call-sheet
    [--script | --report "A01 vm, …"]` does the same locally;
  - e-mail volume: 40 cold / 24 h (25 → 40; 60 only after two weeks with < 2% bounces and no spam flags), 30 openers a
    weekday in two waves (`DAILY_OPENERS`, `OPENER_WAVES` 10:30, 14:00), 20-45 s apart, one new cold e-mail per agent
    address per 72 h (`gmail_autopilot.agent_cold_gap_hours`), and a lead on today's call sheet is called before it
    is e-mailed.
- **Speed and purpose** (learned 2026-11-04, the operator: "make the entire process more efficient ... everything has
  purpose"):
  - **Every ~6 minutes, 7 AM-9 PM**: desk.yml runs only by dispatch, and its last step starts the next run
    (`CYCLE_SECONDS` 360; GITHUB_TOKEN may dispatch workflow_dispatch). It dispatches only when no desk run is queued,
    so a note or approval dispatched meanwhile goes first and carries the chain (never counting itself: GitHub's run
    list can still show a just-started run as queued, which stopped the chain on 2026-11-10 at 6:17 PM). GitHub's own cron had fired twice in
    a day and, sharing desk.yml's concurrency group, could cancel a queued note: the safety net is now
    `.github/workflows/kicker.yml` (every 20 min + the 5:17 AM refresh), which dispatches only when no desk run is
    running or queued.
  - **No call or cold e-mail on a house an investor can't win**: `offer_math.condition()` reads the listing text;
    "retail" (move-in-ready / renovated / new construction, no distress words) is tier skip (`firm.skip_retail`).
    Nov 4: every "no work needed / new kitchen / new construction" conversation was a dead end. Replies and follow-ups
    (T0 / T2) are still answered. Nov 3 data: 422 listings skip as retail; 121 remain (2 firm, 73 fixer ask-first).
  - **Fixers first**: the sheet ranks T3 / T4 by condition (fixer before unknown) then reach, and each row shows the
    listing's own words ("listing says: estate sale, sold as-is, needs tlc").
  - **Only deals that convert** (`offer_math.convertible`, the same test for calls, cold e-mails and 48-hour nudges;
    replies are always answered): a firm number, a listed foreclosure with a number, a listing that reads as a fixer, or
    a neutral listing 120+ days on the market / price-cut with our final at 80%+ of the ask. Not: retail / new
    construction, condo / townhouse units without fixer words (today's A13 / A18 / A21: HOA, unwarrantable financing,
    retail buyers), anything else. Nov 3 data: 81 listings qualify. Task `sheet` (`call_sheet.rebuild_unstarted`)
    rebuilds the blocks nobody has called yet with today's rules; started blocks keep their codes.
  - **Volume without wasted touches** (learned 2026-11-04, the operator: "send the most e-mails possible to the deals
  that could work"; the first funnel: 1,447 listed, 68 convertible, 46 never e-mailed, 17 of 40 cold e-mails used,
  28 replies to 75 e-mails in 7 days, 3 bounces):
  - GitHub's cron is not relied on (kicker.yml fired 0 times in its first 95 minutes): after 9 PM the last desk run
    dispatches night.yml (own concurrency group, waits ≤ 5.5 h per hop), which starts the 5:17 AM refresh; a run
    before 7 AM hands off again (wake 07:00) to start the daytime chain. The hourly Claude check-in restarts a broken
    chain from 7:41 AM;
  - cold call-sheet rows (T1 / T3 / T4) get their opener e-mail the same morning (the call follows it); only follow-up
    rows (T0 / T2) wait for their call (`gmail_autopilot.held_for_calls`);
  - desk task `revalue` (2026-11-17) re-values every flagged listing live in one 35-minute pass, fixers first (771 were
    waiting while the opener deck had 14 cards); the second cold slot skips the ~2.5-minute deck rebuild when the run's
    first drip found no card (`drip_skip` no_cards / limit); the run log's `t` gives seconds per phase;
  - each daytime run re-values up to 3 listings flagged `comps_need_refresh` (fixers first, ≤ 40 s, 150 / day:
    `offer_math.trickle`) and 4 unvalued listings (`value_new_listings` cap 4, 1 minute), so supply grows all day;
  - the first cloud harvest (2026-11-04): 104 ZIPs, 10,252 listings seen in 41.6 minutes, not blocked; listed leads
    1,447 → 2,796 with 1,567 unvalued. So after 9 PM the last desk run first dispatches task `value`
    (`value_new_listings`, cap 600, 70 minutes at night / 30 in the day), whose own hand-off then starts night.yml;
  - `DAILY_OPENERS` 35;
  - the refresh's run-all may take 80 minutes before 7 AM and 40 in the day (job timeout 100); a cut-off is not a
    failure (agents commit as they go; the state is saved in `finally`) and the rest of the run still happens;
  - listing-agent openers go out on the days in `OPENER_DAYS` (desk.yml "0-6" since 2026-11-14, the operator: "agents work
    all weekend"; default Monday-Friday, `gmail_autopilot.opener_days`); B2B cold mail stays weekdays. A sealed note's
    `{"firm_reply": "<their e-mail>"}` answers that prospect's newest reply (the id isn't visible in Gmail);
  - three opener waves (`OPENER_WAVES` 10:30, 14:00, 16:30); each sends its share of what is LEFT of the day's
    `DAILY_OPENERS` (swarm_state `sent_total`), so a short morning supply is made up after the calls and the firm-up;
  - a call-sheet lead is held from e-mail only until it is dialed: a reported no-answer / voicemail
    (`gmail_autopilot.unanswered_today`) gets the e-mail the same day;
  - desk.yml checks for a queued run before its ~6-minute wait, so a note or approval starts at once;
  - every hand-off (desk.yml's next run, night.yml's hop / wake) goes through `dispatch()`: a GitHub 5xx is retried
    after 15 / 45 / 90 / 180 s, and a run that got queued despite the error counts as done (2026-11-06 7:38 PM: one
    HTTP 502 on the dispatch had stopped the evening chain);
  - task `stats` (`engine/outreach_stats.py::funnel`) prints counts only: listed, valued, tiers + top skip reasons,
    convertible, reachable, never e-mailed, cold / all e-mail in 24 h, replies and bounce % in 7 days;
  - a note item's "agent_phone" + "agent_name" saves a different person the office named as the listing agent (her own
    contact, not the office's e-mail); a note or approval run before 5:17 AM hands back to night.yml for the 5:17 refresh
    (it used to hand off with wake 07:00, which would have replaced the sleeper and skipped the morning refresh);
  - follow-ups due any time today are T2 rows on the 5:17 sheet (a no-answer from last night is due at 10:00; left off the
    sheet, each had become its own calendar event: 40 "Try again" events at 10:00 on 2026-11-05); a number reported on a
    call that is far above our final (final < 80% of it) sets the next touch to the ~30-day check-in, not tomorrow;
  - a due follow-up whose house is now tier skip (retail, too far, HOLD) takes no sheet slot (it would only print "SKIP
    TODAY"), and due follow-ups are ranked conversations first (the agent replied or a call reached them), then oldest
    due (`call_sheet._talked`): 2026-11-09, 19 of 100 rows were skips while 19 fresh follow-ups and three promised
    call-backs got separate 10:00 events;
  - Touch 2 ("Thanks for getting back to me on ...") answers only the agent's FIRST reply: once any e-mail of ours went out
    after it (`agent_outreach.past_touch2`), a later reply's card is never the batch's opening Touch 2 (`autopilot.build_card`
    returns None; the reply desk / the chat owns it). 2026-11-12, 14 Example Ave: our max, her "no", and eight days later
    the 10:30 batch sent "what would the seller need to net?" ("Hi we went thru this already");
  - the ask-first note ("what would the seller need to net?") goes out once per lead (`asked_net_before`): an agent who
    answers "please submit an offer in writing" waits for a number or the one fact the number needs (2026-11-05, Tracy);
  - a lead's fact question (beds / baths / sqft, rent roll, unit sales + HOA) goes out once: `asked_facts_before` keeps
    auto-answers and `auto_approve` from asking it again after the agent answered (2026-11-05, 14 Example Court);
  - a bounced address is remembered (swarm_state `bounced_emails`, `agent_outreach.record_bounce`) and `deliver` refuses
    it from then on, whichever card still carries it (2026-11-04: a 48-hour nudge went to an "inbox full" address that
    had bounced that morning; first-week bounce rate 3.8%, 5 of 130);
  - a sealed note item `{"operator": {"phone": ...}}` changes the operator's details on the desk (validated, saved in
    its settings.local.yaml): every e-mail, LOI, call script and voicemail line follows.
  - Gmail dropping the line (2026-11-05: a TimeoutError and an IMAP "abort" each failed a whole run) costs one inbox
    check, not the run: `_work` reports `gmail_error` with the exception name, the calendar still syncs, the run stays
    green, and the next run picks up from the last UID it saw. The config-bundle check at the start of every run is
    guarded the same way (`config_check` = the exception name); a calendar error reaches the public log only as a
    short code (`cloud_desk.calendar_code`: busy-403 / busy-429, offline-<Exception>, auth, error-<status>).
  - A config bundle from the Mac (a calendar re-connect) brings the Mac's settings.local.yaml, but operator details
    changed on the desk by a sealed `operator` note stay (`set_operator` lists them under `cloud_desk.operator_keys`;
    `apply_bundle` keeps them). 2026-11-06: the Mac's re-connect had put the old phone back into every script.
  - "Proof of funds?" in every call script (block events, call briefs, `call-sheet --script`) and the battle card is
    answered from the vault (`jv_partner_vault.pof_answer`): "Yes, it comes with the written offer" only when an
    active partner's proof of funds is verified, else "Not a letter today. I'm lining up the funding with a partner
    investor ..." (CFA: every claim true). The battle card no longer offers to close in our company's name.
  - A reply we already answered is never answered again (`gmail_autopilot.answered_since`): when one of our e-mails
    to that lead went out after the reply came in (a sealed note, an approval, the operator's Gmail), `approvable`
    holds it and `auto_approve` closes it ("answered already"). 2026-11-06: the desk read Jean's 7:37 reply only
    after Claude's 7:51 answer and sent a second, contradicting note at 8:04.
  - "We just arip'd it" (ARIP = attorney review in progress) reads as under contract, and "feel free to show for
    backup" / "as a backup" as BACKUP (which wins, so the backup offer can go out). 2026-11-06, 14 Example St.
    "Are you interested in a tour?" is ASKS_SHOWING (photos / video first), not an open question.
    "Price is firm. but might have some other things for you" (2026-11-11, 14 Example St) is OTHER_LISTINGS: the "not now"
    / hold answer adds "yes, please send me the others ... the same day" and the actions say to mark the agent VIP; a
    "still available" that also offers other listings waits for a person (not in `AUTO_OK_INTENTS`).
    "Just started review" / "currently in review" is under contract (it answers our opener's "or already in attorney
    review?"); "your offer is in review with the seller" is not. "I anticipate it not being anything the seller would
    consider" / "won't even consider" is a no. A call slot set by a bounce is titled "📞 Call <agent> about <street>
    (your e-mail bounced)" and its script opens "my e-mail to you bounced", never "they asked you to call".
    "I was under contract a month ago, but it's back on the market" / "it WAS under contract" is available, not under
    contract (2026-11-06, 14 Example Ave: the desk had congratulated the agent); so is a bare "currently back on the market. Last
    buyer fell thru" (2026-11-10, 14 Example St), unless it's conditional ("if it comes back on the market"). "I can't reach out to you
    if I don't know a number you're looking to come in at" (2026-11-10, 14 Example St) asks for our offer, like "what's your number?".
    "We have a signed offer ... so that we can complete attorney review" (2026-11-10, 14 Example Ave) is under contract
    ("send a signed offer" is not). "The escrow amount is too low" (2026-11-11, 14 Example Ave) is a deposit point, not a
    price no (`_NOT_PRICE_LOW`); it had been answered "my ceiling is $X ... if the seller's thinking changes". "We have a few offers" with nothing of
    ours in writing gets a written best and final only on a firm number: an ask-first house or one with a certainty
    issue (no living area, old comps) gets "facts first" (the one fact, or the seller's net), no number (14 Example Ter).
    "I did pass on your offer. Prior to responding my client requests proof of funds" (2026-11-12, 14 Example Ave) is forwarding, not a no (`reply_negotiator.forwarded_offer`: "pass ... along", "pass it on to", an agent's "I did / have pass(ed) on" next to the seller responding / requesting); the bare "pass" had sent "my ceiling is $X" instead of the proof-of-funds answer. "We'll pass" / "the seller will pass on this one" stay a no.
    "It is still aviilable" / "availble" (typos) read as available (2026-11-06, 14 Example Ct had waited as a question).
    New York's "contracts went out" / "contracts are out" / "out for signature" / "contracts signed" (2026-11-15, 14 Example
    Ave: the seller's attorney sent the contract for signing) is under contract; "send a contract out" is not.
    "We're in a rental lease or the people are gonna be buying them ... already been discussed and accepted" (2026-11-15,
    14 Example Hwy) is a deal with someone else (under contract), and an "accepted" with no offer of ours in writing
    (`lead.offer_amount` empty) is never an acceptance of our number: the desk had headlined "THEY ACCEPTED $370,000"
    from an opening offer it never sent.
    "Its being sold for this price currently" (2026-11-16, 14 Example 9: still available, the seller is subdividing) is the
    listing, never SOLD: "being sold" / "be sold" don't count.
    "She has had two offers under $640,000 that she did not accept" (2026-11-16, 14 Example Ln) is an offer the seller turned
    down, never their number (`_OFFER_BEFORE` + `_TURNED_DOWN_AFTER`).
    "We have had offers, just not enough to get the property sold" (2026-11-16, 14 Example 9 S: the desk had congratulated
    the agent on a contract) is a goal, never SOLD (`_GOAL_SOLD`: "get / have / want it sold").
    "The home is not officially under contract yet ... still technically available" (2026-11-16, 14 Example Ln) is
    available: `_negated` also looks past adverbs (officially / yet / technically / currently ...) between the "not" and the words.
    "It is sold as is" is the condition, never SOLD (the desk had congratulated an agent on a contract that
    didn't exist); "the asking price is $549k" / "listing price is 525,000" / "asking is 395, make an offer" is
    the list price quoted back, not the seller's number (`_LIST_BEFORE`), unless "firm" / "net" follows.
    "It is near asking price" / "close to asking" / "around list price" / "just under asking" (2026-11-07, 14 Example Rd, the
    answer to "what would the seller need to net?") is their number = about the ask, never stated plainly
    (`reply_negotiator.near_ask_asked`; not "nowhere near" / "not close to", never a question).
    "They would want at least asking $375,000" / "nothing less than asking" / "seller wants asking" (2026-11-09, 14 Example Dr)
    is their number = the ask, stated plainly (`_FULL_PRICE`: "at least" / "no less than" before "asking"; bare "asking").
  - A sealed note item's "sqft" / "beds" / "baths" (an agent's e-mail or a call) is saved on the property
    (`sqft_source` "agent") and the house is re-valued live (`cloud_desk.save_facts` → `offer_math.firm_up`): most
    "agree to nothing (the living area isn't on record)" rows wait only on the size. The run log adds
    `facts_saved` / `now_firm` counts. "taxes" (the agent's annual figure) is saved as `Property.annual_taxes`
    (`raw_json["annual_taxes_source"]` "agent") before the re-value. A note item's "condition" (light / medium / heavy, + "condition_facts") is the
    agent's first-hand condition (2026-11-15, 14 Example Road: "roof 17 years old in great condition, kitchen a few
    years old"): kept in `Property.raw_json["agent_condition"]` and it wins over the listing's words and the age
    guesses in the live valuation (`rehab.estimate(agent=...)`) and every re-price (`assumptions_json
    ["rehab_from_agent"]`).
- **Done is visible** (learned 2026-11-04, the operator: "anytime I confirm I did something it gets a check mark or a
  color … I will have class and miss some calls"):
  - call blocks: the title counts what is left ("📞 Call block B: 9 to call · ✅ 16 done"); reported rows are ✅ in a
    "Done" part, "SKIP TODAY" rows ⏭; nothing left = "✅ Call block B: all done", graphite (`colors.done` 8), no reminder;
  - a passed block keeps updating ("⏩ … moved to Catch-up calls") and its unreached rows go to one
    `callblock:<day>:catchup` event (tangerine), same codes: the first free 30+ minutes after the last block with
    calls, else (an evening class, 2026-11-04) the first free 30+ minutes from now; it stays put (calendar state
    `catchup`) until its time passes, then moves forward; anything still left is on tomorrow's sheet by itself; row
    status uses the sheet's own date (`call_sheet.refreshed(..., day)`);
  - with no free 30 minutes left today (2026-11-04: class, blocks C-D, an evening reception), missed rows join the
    next block that hasn't ended ("📞 Call block C: 20 to call + 16 from earlier", "--- Also from earlier blocks ---");
    after the last block they go on tomorrow's sheet by themselves;
  - a plain thank-you ("Sounds good! Thank you!", `reply_negotiator.is_ack`) after a no-price note is dismissed with
    nothing to answer and no call; after a priced offer it is read like any reply (it may be an acceptance);
  - a short yes to our "mind if I check back in about 30 days?" ("Sure, you can absolutely", "Sure. Talk to you soon", `rn.is_checkin_ok`,
    only when our last answer asked to check back: `gmail_autopilot.asked_to_check_back`) is dismissed and the check-in
    stands; no Touch 2 goes out by itself once the agent gave a number on the house (`earlier_counter`); the answer
    greets the person who wrote (a colleague the agent handed the thread to, or a teammate writing from an address we
    don't have: their display name, `gmail_autopilot.writer_contact`, never saved by itself), not the card's agent;
    the ask-first note answers "interested in showing it?" too (photos / video first); "I have another one 9 Oak Ave
    ... $509,000" is another listing's price, never their number (`_other_house_price`); "my number is still good" only
    when an offer went out; "Prob 550" /
    "around 480" / a bare "550" read as thousands, never "stated plainly" (2026-11-04: Geri, Juliet);
    "Full price" / "seller wants asking" / "firm on list price" is their number = the ask, stated plainly
    (`reply_negotiator.full_price_asked`; not after "below" / "under" / "not", never "what's the asking price?");
    their number above our final while our own number still needs a check (`certainty_issues`: no living area, old
    comps) gets no ceiling or best-and-final in writing: "facts first" asks for the one fact (`_doubt_ask`) instead;
  - a row whose agent e-mailed back today and was answered says so ("THEY E-MAILED BACK (…; the desk answered by
    e-mail)"), or "SKIP TODAY: they e-mailed back (off the table for now)" when the door is closed;
  - follow-up / call-back / reply events handled today (`gcal_sync.handled`: the operator's call or an approved /
    dismissed reply; or a desk e-mail when no newer event replaced it) stay in place as "✅ …" graphite with
    "✅ DONE <time>: <what happened>" and no reminder; one that was only rescheduled (a new call slot, a moved
    call-back) becomes "⏩ … (moved to 5:15 PM)", never ✅; handled ones later in the week are removed as before;
  - events Claude made by hand with the Calendar connector are marked the same way (✅ + colorId 8) when the operator
    says they're done;
  - (operator 2026-11-15) events Claude makes with the Calendar connector go on the operator's school calendar only
    and invite **no one**: never the operator's business Gmail as a guest (the operator reads one calendar); edits to
    those events use notificationLevel NONE. Agent phones the operator gives go in the event's title and PHONE line.
- **Rows follow the day**: block events re-read every row on every sync (`call_sheet.refreshed`): "DONE 11:00
    (voicemail): skip" once reported in the chat, "THEY E-MAILED BACK: read it in Gmail first" when an agent wrote back,
    the current firm words, or "SKIP TODAY". Codes stay frozen.
- **Wider listing supply, safely** (learned 2026-11-03, goal ~100 listing-agent calls a day; Nov 2 data: 648 of 1,110
  foreclosure / estate / vacant signals sat outside the 71 harvested ZIPs, 177 listing leads had no valuation, 37
  agent "phones" were fax lines). Rules now:
  - **Where**: `stale_listings:` in config/settings.yaml (104 quoted ZIPs, `min_days_on_market: 60`,
    `max_list_price: 900000`); `DEFAULT_ZIPS` in the agent is only the fallback. Towns in swarm_state.auto_expansion
    add the ZIPs our own parcels show there (≥ 5 parcels and ≥ 10% of the town, ≤ 4 per town); a town with no parcels
    yet is noted, never guessed.
  - **A busy database** (2026-11-17: one SQLite "database is locked" from run-all's parallel writers killed the morning
    harvest 3 minutes in, 0 of 125 ZIPs counted): an `OperationalError` on one ZIP rolls that ZIP back, waits
    `LOCK_WAIT_SECONDS` (20) and goes on (`zips_db_busy`); `zips_harvested` is kept current. Task `stats` prints the
    last harvest's `harvest_status` / `harvest_errors` / `harvest_error_kinds` (exception names only).
  - **A refusal**: the harvest stops at the first `ProviderBlocked`, keeps every ZIP already harvested (committed per
    ZIP), records it in the run notes, metrics and swarm_state, and asks nothing until the pause ends (see the data-source
    rules). Never retried around.
  - **Off the market = out of outreach**: a pending / contingent / sold listing retires its STALE_LISTING signal at once;
    a listing missing from its ZIP's last 3 successful harvests (`deactivate_after_missed_harvests`; an empty answer is
    not a harvest; history in swarm_state `stale_listing_harvests`) becomes `off_market` and its signal is retired; the
    stacker never matches an off-market listing (its ACTIVE_LISTING retires). Back on the market = active again.
    `scoring.listing_off_market()`: its listing agent stops counting for READY_TO_CALL and the striking-distance bonus,
    the call queue's cold part (`best_phone(live_listing_only=True)`) and the autopilot deck skip it (unless the agent
    already replied); agent_outreach.candidates / fast_track already require an active listing signal.
  - **Fax lines are never callable**: `core.text.is_fax_label`; advertiser fax numbers are never saved as a phone (an
    agent with a fax + e-mail is an e-mail contact), the harvest stores the first non-fax number (+ `listing_agent_fax`),
    `listing_agent_enricher.scrub_fax_contacts` moves old fax numbers off contacts (raw_json["fax"]), and
    `compliance.callable_phone` / `can_call`, `crm.best_phone` / call queue, `scoring.ready_to_call` and the deck card
    refuse a phone labelled fax.
  - **Every listing lead gets a number**: `value_new_listings` (engine/underwriter.py `NewListingValuationAgent`, after the
    top-N underwriter in run-all and the dashboard's full refresh) values open leads on a live listing with no current
    valuation, highest priority then newest, `underwrite.new_listing_cap` (300) per run inside `new_listing_max_minutes`
    (20, ~90 valuations at the ~13 s measured live: the cloud desk's run-all has a 45-minute limit); the daemon's nightly
    2:10 run gets 120 minutes (`agents.schedule_options`, passed only to scheduled runs). A try with no comps waits
    `new_listing_retry_days` (3). Unmatched listing parcels carry the listing's own coordinates, so they can be valued.
- **The flat-fee AI Deal Desk** (2026-11-09 pivot, `engine/deal_desk.py`; the operator chose software over a license):
  buyer boxes from recorded deeds per buyer family (towns by mun_code, 36-month purchases, q25-q75 price band without
  package deeds, 1- vs 2-4 family); `select_buyers` = every named-principal family (≤ 34) then the top multi-buy LLCs
  (≤ 20, ≥ 3 purchases). A one-page landscape **Weekly Deal Digest** per buyer: up to 10 deals in their towns (then
  counties) whose quant buyer max fits their band, a mix of MLS fixers / listings (buyer max ≥ 75% of the ask, never
  retail, HOLD, outlier or off-market; the listing agent's business e-mail and a phone on no stop list), sheriff sales
  with room over the upset (an upset under 25% of buyer max is a partial figure: skipped) and pre-foreclosures (FRFPA
  note). No owner / defendant names; suppressed addresses never appear. Footer: $500 30-day trial, then $1,000/month
  flat, zero commission or per-deal pay, the client is the buyer from their own inbox and approves every offer, "not a
  licensed broker ... paid the flat fee only, never on a deal" (N.J.S.A. 45:15-3: one act for a fee is brokerage), the
  operator's contact, postal address and "no more". Desk task `digest` mails them to the operator's own inbox
  ("[njw-digest] <date> i/n", 10 PDFs each); the run log shows `digests` / `digest_rows` / `digest_mails` only.
  "Named" = a person on record behind the family (a deed contact that isn't the entity again, or the vault's likely
  principal); fewer named families leave room for more LLCs (54 in all). "Owner @ <address>" cluster buyers (no name)
  and buyers with fewer than 3 deals in their box this week get no page.
- **Prospects** (`prospects` table, `deal_desk.seed_prospects` / `update_prospect`): one row per digest buyer, stages
  NEW → CONTACTED → SAMPLE_SENT → CALL_BOOKED → TRIAL → PAYING (or LOST), with public business contacts (website,
  business e-mail / phone, LinkedIn URL) and their source. A sealed note item `{"prospect": {"entity", "stage",
  "email", "website", "phone", "linkedin", "source", "notes", "next_touch", "fee", "alias"}}` updates it; "alias" (the
  deed name, e.g. "Owner @ <mailing>") lets the company found for an unnamed cluster buyer name its digest. Contacts come from
  business sources only (never people-search sites, OpenCorporates or a guessed e-mail pattern).
- **Flipper-connected agents** (`deal_desk.flipper_agents`, sent with every digest run and alone by task `agents` as
  "[njw-agents] <date>" + CSV): +5 per listing of a house a recorded cash buyer owns (a flip resale), +0.5 per active
  cash-buyer family in the town for each fixer listing (0.15 otherwise, capped at 12 so volume can't win), +3 if the
  agent already wrote back; shared office inboxes (info@, office@, ...), bounced / stopped agents and stop-listed phones
  are left out.
- **✅ Today's ten** (`deal_desk.daily_actions`, `gcal_sync.actions_event`, key `actions:<YYYYMMDD>`, blueberry):
  replaces the 100-call blocks. One weekday block of at most ten actions, fitted into the first free 45 minutes
  from 11:00 around classes: agent replies waiting (≤ 4, "send #id"), call-backs due with agents who talked to us
  (≤ 3), then flipper pitches (prospect follow-ups due, prospects with a business e-mail to forward the digest to; only
  when nobody has a contact, "find a business e-mail for ..."). With DAILY_OPENERS "0" the recurring 🎯 daily-goal
  event is not desired and is deleted from the calendar.
- **The desk's own number in a note** (2026-11-09, warm threads answered from the chat): a sealed note item with
  `"price": "firm" | "final" | "sent"` and `{price}` in its "reply" gets the desk's locked number written in and the LOI
  attached at it (`offer_math.note_price`): "firm" = the one offer (on a house whose only gap is the reach, the same
  offer math, `FirmOffer.opening`), never under a number already sent; "final" = best and final; "sent" = restated.
  HOLD, retail, FRFPA, verdict skips, certainty issues (no living area, old comps) and an offer already above today's
  final are refused and nothing is sent, unless the item has a no-price `"fallback"` text, which goes instead;
  `"at_least"` keeps an older two-option offer's higher option. Run log: `desk_priced` / `desk_fallback` counts only.
- **Paused 2026-11-09 (operator pivot away from cold MLS wholesaling)**: desk.yml `DAILY_OPENERS: "0"` (no new cold openers or
  48-hour nudges) and `CALL_SHEET: "off"` (`cloud_desk._work` builds no call sheet and clears today's frozen one, so the call
  blocks leave the calendar). Replies to agents who already wrote back, the data harvest, valuations and the calendar keep
  running. Set `"35"` / `"on"` to restore.
- **The 10-stream research firm** (2026-11-09, the operator: "route every listing, sheriff sale, deed and tax record
  through 10 revenue streams"; `engine/swarm_firm.py`, `engine/firm_outbox.py`, `engine/streams/`):
  - **Contract** (`engine/streams/base.py`): each `sN_*.py` defines `STREAM` (a `Stream` with `key`, `cadence_hours`,
    `run_hours`); `run(session, ctx)` returns a `StreamResult` (counts, PDFs written to `ctx.out_dir`, proposed
    `Outbound` e-mails). Streams never send. Flat-fee research only: no referral fees or pay tied to a deal or a client
    (N.J.S.A. 45:15-3; NJ RPC 7.2(c) / Joint Opinion 741: per lead fine, never per retained client); no opinion of
    value (N.J.S.A. 45:14F: an appraisal needs a license); no private individual's name in a product; every address
    through `address_ok` (Daniel's Law); public records / listing text / our math only, never private e-mail content.
  - **Outbox** (`firm_outbox`): `enqueue` stores each Outbound under its natural key (never twice) after the stop
    lists (bounced, OPTED_OUT / LOST target, a listing agent's dnc contact, our own address) and the sequence rule
    (`pitch_ok`). `send_due` sends by priority inside rolling-24 h caps (`research_firm.caps`: p1 replies + released
    samples 150, p2 deal-desk first touches 12, p3 specialty first touches 18, `nudges` 20), cold mail weekdays 8 AM-8 PM
    Eastern, `per_run` 6, under the account-wide `reply_daily_limit`. Every message: signature, postal address, "no
    more" opt-out; cold ones also "A business solicitation from <company>." and a `List-Unsubscribe` mailto header.
    A failing send retries up to 3 times.
  - **The B2B playbook** (research 2026-11-10, scratch report "b2b_playbook"; the operator stays on the personal Gmail at
    $0 with plain 2-sentence openers, no separate domain):
    - **One sequence per target** (any stream): Touch 1 from the stream (2 plain sentences, at most 45 words above the
      sign-off, every stream's test enforces it; e-mails queued before a copy change are rewritten by
      `firm_outbox.COPY_FIXES` before they go; naming one real public-record
      street, no attachment / link / price), then the outbox's own nudge (`queue_nudges`, `nudge_days` 3: "want me to
      send <SEQUENCE_WORDS noun>? It's one page and free.") and close-the-loop (`close_days` 6 later: "Last note from
      me ... I won't follow up."), both in the prospect's thread, plain text, weekdays only. Streams pick Touch-1 targets
      with `firm_outbox.pitch_ok` and never propose a follow-up (a stream's commercial follow-up is skipped at enqueue);
      after `rest_days` (60) a finished sequence may get a new Touch 1 with fresh data. A reply, opt-out, bounce or
      stage change ends it.
    - **The 2-step funnel**: a pitch's PDFs become the held sample (the masked `sample_path` copy: rows 1-2 in full,
      street / docket / entity hidden after), released in their thread when they say yes; "start" / "set it up" gets
      the payment link (`payment_link(s)`, empty until the operator makes a Stripe Payment Link) and a TRIAL / PAYING
      target gets the full weekly report by itself (`deliver`). A reply is filed under the stream of the message it
      answers, and a yes releases only that stream's sample.
    - **Volume** (`engine/cold_guard.py`): `ramp` first touches a day by week since the first B2B pitch ([30] since 2026-11-12, the operator's yes; was [20, 30])
      (2026-11-09), never above p2 + p3; one cold send every 8-15 minutes at random (`cold_gap_minutes`); no attorney /
      CPA / cost-seg / 1031 cold mail after 6 PM or on a Friday afternoon (`professional_last_hour`).
    - **Stop rules** (operator 2026-11-10): every e-mail's domain is checked in DNS before it goes
      (`cold_guard.dead_domain`, dnspython: an MX record, else an A / AAAA record; NXDOMAIN, null MX or neither = dead,
      kept off every list, never counted as a bounce; any DNS error or a resolver that can't answer MX for gmail.com =
      "can't tell", send). Only 5+ bounces AND > 8% of the window's cold sends inside 7 days (`bounce_pause_count`,
      `bounce_pause_rate`, `bounce_window_days`) pause every cold e-mail (B2B, nudges, listing-agent openers) until it
      drops; a sealed note `{"cold_guard": "reset"}` restarts the count (2026-11-10: the operator cleared the 3-bounce
      pause). Gmail `550 5.7.1 ... unsolicited`, `421 4.7.28`, `550 5.7.28` or `550 5.4.5` on a send or in a bounce still
      pauses cold mail 7 days (`cold_pause`), and a reset never clears it. A "Delivery Status Notification (Delay)" /
      "Delivery incomplete ... Gmail will retry" (DSN `Action: delayed`, no `failed`) is not a bounce
      (`gmail_autopilot.delay_only`; 2026-11-11: two delays had closed targets and tripped the pause); a bounce logged by
      mistake is undone with a sealed note `{"unbounce": [e-mails]}` (`agent_outreach.unbounce`). A soft failure (the recipient's server never answered after Gmail's retries: Status 4.4.x, "did not accept our requests to connect", "remote server is misconfigured"; or a full inbox, 5.2.2) keeps the address off every list but doesn't count toward the pause (`gmail_autopilot.soft_bounce`; 2026-11-13: 3 dead servers + 2 full inboxes had tripped it with 5 truly invalid addresses); `{"uncount_bounce": [e-mails]}` takes earlier ones out of the count. The run log says which (`cold_paused`: "bounces" or "gmail_block", no counts). Replies always go. 0 B2B replies to
      25+ first touches in 5 business days = "probably the spam folder: seed test" in the status.
    - **Copy**: every price "plus NJ sales tax" (N.J.S.A. 54:32B-3(b)(12); the operator registers NJ-REG before the
      first invoice); never "worth", "ARV", "equity", "over-assessed", "savings" in an e-mail; never pay tied to a deal,
      case or client; every count real; never a data pitch inside a listing-agent buyer inquiry. Use a P.O. box as the
      postal address when the operator has one.
    - **Agents never get our numbers**: a listing agent's digest (s2 `audience="agent"`) shows listing / public-record
      facts only (no ARV, repairs, max buy, room: a value for a licensee is a CMA, REC Bulletin 13-05); a buyer's own
      digest keeps them as screening arithmetic for their own bid (N.J.S.A. 45:14F-21(c)).
  - **Partner notes** (2026-11-14, `engine/partner_blast.py`; the operator needs a co-buyer for the Asbury Park
    deposit by Tuesday): a sealed note item `{"partner_blast": {"county", "limit", "subject", "buyer_body",
    "agent_body", "key", "preview", "recent_days", "exclude", "buyer_share"}}` picks the county's best cash buyers /
    flippers (firm targets whose area is the county, `s1.target_counties`) and then the listing agents closest to the
    flippers there (`deal_desk.flipper_agents`, which now lists each agent's `counties`), about half each. Never: a
    stop-listed / bounced / closed address, an agent in deal talks, the listing agents of our live offers or anyone
    at their brokerage (its own domain, or the same brokerage name for an agent writing from gmail / yahoo), an open
    reply, a target already in a conversation (stage past CONTACTED), anyone
    e-mailed in `recent_days` (3), anyone this `key` already reached. Each gets the operator's own words (greeted by
    first name when a person, signed with the first name), queued as `kind="partner_note"` (stream s1, cold: ad line,
    postal address, "no more", List-Unsubscribe, DNS check, bounce pause), sent ANY day 8 AM-8 PM (the operator's
    call), 45-90 s apart (`partner_gap_seconds`), inside the day's first-touch ceiling; its other queued first touches
    step aside ("partner note sent instead"). `preview: true` queues nothing and mails the list to the operator's own
    inbox ("[njw-blast] <date> <county> preview") for Claude to check in Gmail; the run log has counts only
    (`blast_picked` / `blast_buyers` / `blast_agents` / `blast_queued` / `blast_preview_mailed`). `firm_target` items in
    the same note are applied first, so researched firms are candidates, and `include` (their e-mails) puts them at
    the front of the list when they pass every rule. Copy rule: no address, no house's price, a
    rounded band only (N.J.S.A. 45:15-3), and never a claim of a partner or proof of funds we don't have (CFA).
  - **Address guard** (operator 2026-11-14, after a co-buyer got both street addresses and prices in his first answer):
    no e-mail in a partner / buyer-note thread (any target that got a `partner_note` or `buyer_note`) carries a street
    number + street name (`firm_outbox.STREET`) until the recipient agreed not to go around us
    (`FirmTarget.data_json["nda_signed"] = 1`). `enqueue` marks such a row `blocked`, `send_due` re-checks queued rows,
    `answer_reply` raises `AddressBlocked` (the note's `note_errors` says so) and `partner_blast.queue` refuses a body
    with a street. A partner's yes or question is answered at once, by itself (`nc_ask_text`, greeted by the same
    person-name test as every greeting: a brokerage in the name field gets "Hello,", 2026-11-15 "Hi Keller,"): the blast's own
    `town` / `summary` (stored per blast key in swarm_state `partner_blasts`; `auto_spec` writes one; a note item
    `{"partner_info": {"key", "town", "summary"}}` sets it) and "Reply \"I agree not to contact the listing agent or
    seller directly without Maharsh\" or give me a quick call ... and I'll send the exact addresses and agent threads".
    That sentence in a reply (`_AGREE`, which also reads the same promise in the partner's own words: "I will not contact either
    party and work with you", "we won't go around you"; 2026-11-17 Yara) marks `nda_signed`; after a call, `{"nda_signed":
    "<e-mail>", "via": "call"}` (+ `"memo": true` queues the waterfall memo in their thread, `firm_outbox.queue_memo`).
    Then the addresses may go (a warm action for Claude / the operator). The 1-page JV / non-circumvention term sheet
    (flat fee at closing or a profit split) lives in `deals/partners/` (git-ignored).
  - **Deal locks** (operator 2026-11-14, `engine/deal_locks.py`, after 14 Example Ave's "Not interested ... client not
    interested in assignment of contract" got the same $500,000 ceiling e-mail and PDF it had received on Nov 12, the
    may-assign line included): swarm_state `deal_locks`, set by sealed-note items.
    - `{"human_only": {"street" | "lead" | "email", "no_assignment"}}`: nothing goes to that deal's agent or that address
      by itself (Touch 2, fact checks, `auto_approve`, the outbound batch, queued auto sends, firm-outbox sends other
      than the operator's own `answer_reply`, released samples). A reply on it waits as needs_approval and the operator
      gets one "[njw-hold] <street>: reply waiting for your YES" e-mail (their words + the drafted answer, NOT sent;
      `send_alerts`, every desk run; run log `hold_alerts`). Answers go out only by a sealed-note reply or task approve.
      `{"release_hold": {...}}` undoes it.
    - A reply that says the seller won't take an assignment (`reply_negotiator` intent NO_ASSIGNMENT) marks the lead
      no_assignment and human_only by itself.
    - `{"direct_buyer": {"street" | "lead", "entity"}}`: the money partner's LLC buys directly; the LOI's buyer is the
      entity and says "not assignable", and every priced answer's "Who's buying" line names it (`deal_locks.disclosure`)
      instead of "and/or assigns ... may assign". Set it only once the partner is really the buyer (CFA).
    - **Parked, never repeated** (`gmail_autopilot.parked_reason`): a plain no (REJECT, no counter, no contract /
      backup / question / POF) after a written offer at or above the drafted price is dismissed with no reply.
  - **Master fixes** (operator 2026-11-14, after "class / exam" wording, a repeated ceiling, repair-math answers and a
    $350,000 first number on 14 Example St; `tests/test_master_fixes.py`):
    - **No personal schedule**: `human_copy.personal_words` ("class", "classes", "exam", "exams"; not "class 4" or
      "first-class") is a hard error at `agent_outreach.deliver` (a lead e-mail becomes needs_approval), in
      `firm_outbox.send_due` (row blocked) and in `answer_reply` (the note errors). The line to use:
      `human_copy.BUSY_LINE` ("I'm tied up in meetings and property reviews most of the day, so e-mail or text is the
      fastest way to reach me."). Never school / lecture / student / campus in anything written for a counterparty.
    - **Live negotiations wait** (`deal_locks.warm`, `deal_locks.warm_human_only`): a lead with `offer_amount`, an offer
      stage (OFFER_SENT_TO_AGENT / OFFER_MADE / NEGOTIATING / UNDER_CONTRACT / ASSIGNED) or an OFFER_SENT_TO_AGENT
      interaction is human-only: its replies wait as needs_approval ("live negotiation ...") with the [njw-hold] alert,
      the outbound batch skips it, firm-outbox rows tied to it are blocked. A plain no after our written offer is still
      parked with no reply. `deal_locks.locked` = only the explicit sealed-note locks.
    - **One ceiling per house** (`deal_locks.CEILING`, `ceiling_sent`, `record_ceiling`): "my ceiling is / stays",
      "best and final", "my max (on ...) is" goes out once per lead; `deliver` refuses a second one (swarm_state
      `deal_locks.ceiling_sent` + approved / auto-sent replies that said it), whoever drafted it.
    - **The polite close** (`negotiation.polite_close_at_ask`): their number at the ask (within 1%), or any counter / no
      once our ceiling or offer is in writing: "Understood, thank you for letting me know! My as-is cash numbers don't
      reach $<their number or the ask> right now, but if the seller's plans change down the road, please keep me in
      mind." No number, no repair / tax / carry math anywhere in the negotiator's answers (the YELLOW best and final
      opens "I've gone back over my numbers carefully, and $X is more than I can pay as-is").
    - **The 75% floor** (`firm.min_offer_to_ask`, `offer_math.floor_block`): a first number in writing under 75% of the
      ask is never sent (`note_price` "firm" / "final" raise; Touch 2 becomes the ask-first net question), unless the
      seller signaled a lower number (`lead.last_counter_amount`: the base is then the lower of the two) or distress
      (sheriff sale, lis pendens, estate, tax lien, vacant, "motivated / must sell / bring offers" in the listing).
    - **A live thread reads like a person** (`outreach.conversational_replies`, `human_copy.conversational`): negotiator
      answers, Touch 2 after a reply and `send_custom_reply` carry no "--- Offer Summary ---" / "--- Details ---" block
      and no postal or opt-out line (cold first touches keep all of it; `approve()` / autopilot edits no longer demand
      them on engaged threads). A priced answer keeps the tenant options / risk terms and one line under the signature
      (`deal_locks.short_disclosure`): "I'm an investor buying as a principal, cash and as-is, not a licensed agent; the
      purchasing entity (me, or one I designate, which may include my investment partner) is named before attorney
      review ends." (a direct buyer: "Buyer: <LLC>, buying directly as a principal; this offer is not assignable."). The
      attached LOI keeps "and/or assigns ... may assign" in full (CFA). Never "investment group".
    - Tests pin the old behavior for the shared fixtures (`conftest._pre_ceo_engine`: conversational off, warm hold off,
      floor 0, polite close off); `tests/test_master_fixes.py` runs the live rules.
  - **B2B replies**: the inbox check (`gmail_autopilot.poll_gmail_replies`) downloads a message matched to a pitch's
    Message-ID, or from a pitched address that isn't in a lead thread, into `firm_replies` (`firm_outbox.handle_reply`):
    `classify` -> opt_out (target OPTED_OUT at once) / not_interested (LOST) / interested (INTERESTED, a warm action) /
    question (REPLIED); a reply ends cold touches and skips queued pitches. A bounced pitch is remembered and the target
    LOST. Sealed-note items: `{"firm_reply": id, "reply": "...", "stage": "TRIAL"}` answers in their thread (priority
    1, no ad line) or closes it; `{"firm_target": {...}}` adds / updates a target.
  - **Orchestrator** (`swarm_firm.tick`, every daytime desk run with `FIRM=on`): seeds `config/b2b_targets.yaml` once a
    day, runs due streams one transaction each inside `budget_seconds` (150; a crash is recorded by name and never stops
    the others; `firm_stream_runs`), then `send_due`. Task `firm` prints counts only (`sN_found` / `_products` / `_sent`
    / `_queued` / `_error`, `firm_mrr`, `firm_waiting`, `firm_warm`); task `firm-run` runs every stream now (900 s).
    `manage.py firm-status [--json]` / `firm-run [--only s2,s6] [--dry-run]`; `/firm-status`, `/check-in`. Recurring
    revenue counts only targets in TRIAL / PAYING (no projected pipeline money).
  - **s1 acquisitions** (`s1_acquisitions.py`, 6 h): the desk's funnel counts + every lead with a live agent conversation
    matched to its top 3 recorded cash buyers (buyer_matches, internal: nothing is marketed before a contract's attorney
    review). **"Buyers ready"** (operator 2026-11-10: a funded buyer ready the day a seller signs): live offers = leads
    with `offer_amount` and an agent reply / OFFER_SENT_TO_AGENT in 21 days, not dead / under contract / off the market;
    with 2+ of them, flipper / investor_agent / investor_friendly_broker targets whose stated county, town (-> county via
    our parcels), own listings or deed family overlap their counties get a 2-sentence buy-box intake ("I'm working on a
    few as-is houses in <counties>, <$275K-$650K>, and may have one under contract soon. Do you buy cash there, and
    what's your buy box (towns, price, rehab level)?"). We don't hold those contracts, so no address, no house's
    price, no spread (N.J.S.A. 45:15-3; no daisy-chaining): the band is rounded outward to $25K, >= $50K wide. Key
    `s1:buyers:<target>:<iso-week>`, `buyers_per_run` 8, one per target per 14 days, 2 ever (the 2nd a one-sentence nudge
    in the thread), kind `buyer_note` (counts against the first-touch caps, carries the solicitation line, never starts or uses
    up a data sequence), nothing attached and nothing released on a yes (a firm reply for the operator); never a
    target with mail queued or another stream's held sample, never an agent in deal talks. Metrics: live_offers /
    buyer_targets / buyers_queued. **s2 AI Deal Desk SaaS** (`s2_deal_desk_saas.py`, hourly 9-4 weekdays): flippers with
    a business e-mail (prospects) and the top flipper-connected agents become targets; each run builds a digest for up
    to 4 due targets (flippers: their deed towns, never a house they own; agents: the towns they list in, never their own
    listings). Touch 1 (2 sentences, no attachment): what the deed records / their listing counts show, then "We just
    underwrote <street> (<ask> ask) and N other <fixer / stale listings, sheriff sales> in <county> this week; want the
    1-page numbers sheet?" (the street: an MLS row first, a sheriff sale with its date only, never a pre-foreclosure, a
    house we have an offer on, or a suppressed address). The digest's masked sample + "$500 for the first 30 days, then
    $1,000 a month flat, no commission or per-deal fee" waits for their yes; follow-ups are the outbox's nudges. An
    agent's Touch 1 says "I just pulled <street> (<ask>) and N other ... into this week's investor sheet". Never an agent in deal talks (a reply or a lead e-mail in
    30 days), never a target in s1's buy-box conversation (30 days); greetings use a person's first name only ("Hello,").
    A researched flipper or investor brokerage with no deed or listing records of ours (`stated_profile`) gets a sheet for
    the county printed on its own site (header "Towns:") and "I came across <company> while putting together this week's
    investor sheet for <county>" (never "your deed records" / "your listings"); brokerages get the agent sheet.
  - **s3 surplus research** (`s3_surplus_overages.py`, daily): sold-to-third-party sheriff sales (status / history "Purchased
    - 3rd Party", or a recorded sheriff's deed NU code 12 to a non-plaintiff grantee) and a 60-day watchlist where value
    minus known debt >= $75K (association / municipal plaintiffs and upsets under 25% of value left out). CivilView
    carries no winning bid, so surplus = bid - payoff - prior liens only when a bid is on record; otherwise "winning bid:
    from the recorded sheriff's deed or the sheriff (OPRA)". One-page county PDFs (docket, sheriff #, plaintiff lender,
    upset, liens, formula; never a defendant / person name), "for attorneys only", law footer (N.J.S.A. 2A:50-37, R.
    4:64-3, R. 4:57-2, 46:30B-106 finder limits, Zanolini). 2-step funnel (2026-11-10): Touch 1 is two plain sentences, no
    file / link / price ("This week we compiled the upset, payoff and stated-liens file for N upcoming and recent Essex County
    sheriff sales, including <street> (sheriff # n). Would the case breakdown be useful for your practice if I e-mailed it over?":
    the true count, the first row, never a defendant); the county PDF's masked sample (docket and sheriff # share one line,
    so both are hidden on rows 3+) and the flat price wait as the held Touch 2; follow-ups are the outbox's nudges. Pitched to `foreclosure_surplus_attorney` targets: $400/month
    or $150 a county report, never a percentage or per retained client (Joint Opinion 741).
  - **s4 contractor rehab triggers** (`s4_contractor_leads.py`, daily): a negation-aware classifier over live listing text
    (OIL_TANK / ROOF / HVAC / STRUCTURAL / FULL_GUT; "new roof", "no oil tank", "tank removed", home-warranty "roof leak
    protection" don't fire) + entity purchases in 120 days (FRESH_FLIP); per-county one-page reports quoting <= 12 words of
    the public listing (no phones / e-mails / names), pitched to the five contractor kinds with their own trade's rows
    first, $500/month per county. Touch 1 (2026-11-10): "We read the listing descriptions and recent investor deeds in
    <County> County, and <street> in <town> came up with an oil tank in the listing (N more on this week's list). Want
    the address list for your trade?" (trade words no stronger than the classifier reads; a deed row says "an investor
    company bought ...", never the company); the county sheet's masked sample (street, brokerage and a deed row's buyer
    hidden after row 2) waits for a yes.
  - **s5 hard-money borrower feed** (`s5_hard_money_feed.py`, daily): entity buyer families only (no person names, no
    "Owner @" clusters, no suppressed mailing addresses), >= 2 purchases in 36 months, in-rehab counts (bought <= 9 months)
    and resales listed; one-page feed of the top 40, "not a consumer or credit report", pitched to lenders, $750/month.
    Touch 1 names the top company with a house we may name (bought in the lender's county in the last year first; the
    town from the recorded deed's parcel); `company_like()` keeps people, family trusts, estates and "Owner @" clusters
    out of the feed and the e-mails; the sample hides the entity after row 2.
  - **s6 tax-appeal evidence** (`s6_tax_appeals.py`, daily): official Chapter 123 ratios for all 267 target-county towns in
    `config/streams/nj_chapter123_ratios.yaml` (tax year 2027 certification of 2026 ratios, promulgated 2026-10-01; refresh
    every October and check in January for Tax Court amendments). Internal Chapter 123 screen (assessment above 1.15 x R on
    similar recorded sales, >= 15% reduction) picks the properties; the PDF prints only recorded facts, per-sale
    "assessment / sale price", the range and "If the true value were V, the Chapter 123 assessment would be R x V" with V
    blank, the deadline (April 1; Monmouth January 15; May 1 in revaluation towns) and, at the top in body type, "Public-record
    data; not an appraisal, BPO or CMA; no opinion of value" (N.J.S.A. 45:14F). No value, savings or "over-assessed".
    2-step pitch (2026-11-10, trimmed to <= 45 words 2026-11-14): Touch 1 is two sentences, no attachment, no "$"
    ("<street> in <town>, one of N homes there taxed over 12,000 dollars a year, has 5 similar recorded sales nearby, and
    <town>'s Chapter 123 ratio is X%. Want the comparable-sales packet for it before the April 1 deadline?"); that property's packet (its own sample, nothing
    masked) waits with the price and its deadline for their yes; follow-ups are the outbox's nudges.
    Targets the outbox would skip (week key used, touches used up, inside the gap, a row queued) take no pitch slot.
    Pitched to tax-appeal attorneys: $100 a packet or $500/month.
  - **s7 graduated-fee cliff net sheets** (`s7_mansion_tax_cliff.py`, daily): dead zones solved on a $500 grid from the YAML
    tiers via quant_pricing (above $1M to $1,010,500; $2M to $2,021,000; $2.5M to $2,513,000; $3M to $3,016,000; $3.5M to
    $3,518,500); a listing priced inside one gets a one-page net sheet and a free courtesy note to its agent (one per
    listing ever, one per agent per 30 days, none to a lead e-mailed in 30 days). Supply: s7 runs its own daily $1M+ pass
    first (`engine/streams/s7_highvalue_harvest.py`: homeharvest for_sale `price_min` / `price_max` bands around every dead
    zone in 45 high-value towns, two queries a town, provider throttle and `ProviderBlocked` honored, ≤ 12 minutes / 100
    queries, only where the stale harvest ran in the last 3 days, dead-zone listings stored with their agents through the
    stale agent's helpers and retired when they leave). Touch 1 = greeting + 2 sentences with the fee arithmetic ("at
    $1,007,198 your seller crosses New Jersey's graduated transfer-fee line and pays about $10,163 more ... Want the 1-page
    net sheet showing both prices?"); the net sheet is the held sample with a no-charge note; agents become kind
    `listing_agent` targets; none to an agent in deal talks or already in another stream's sequence.
  - **s8 contract fallout** (`s8_contract_fallout.py`, hourly 8-8): pending / contingent -> for_sale transitions (snapshot in
    swarm_state `s8_listing_status`) and under-contract / backup replies 14-60 days old with the listing still live; a
    non-commercial note in the agent's thread ("my offer of $X still stands" only when our written offer <= today's final,
    else "what would the seller need now"), at most 5 per run, only agents we already talked to (`cold_ok: false`);
    detections kept in swarm_state `s8_fallout` {"items": [...]} for the digest.
  - **s9 cost-seg / 1031 feed** (`s9_cpa_1031_feed.py`, daily): Table A entity purchases of 2+ unit / class 4 property
    $500K-$5M in 18 months (deed exports, cash-buyer purchases, MOD-IV); Table B listed multi-family / class 4 with a last
    recorded sale 8+ years ago and ask >= 1.5x it (implied growth > 12%/yr dropped as nominal deeds); no owner names; "may
    qualify; the client's CPA decides" (100% bonus only for <= 20-year components acquired after 2025-01-19; NJ decouples).
    Table A rows now show the property's street. 2-step pitch (2026-11-10): Touch 1 names the first row in the prospect's
    own county (else New Jersey), no "$" ("including 12 Elm St in Elizabeth (bought for 1.2 million dollars in March
    2026)"; 1031 intermediaries hear about a long-held listing); the feed for that scope, named row first (Table B first
    for intermediaries), is rendered and its one-page masked sample (rows 1-2 in full, property + entity / brokerage
    hidden after) waits for their yes; follow-ups are the outbox's nudges.
    Pitched to cost-seg firms, 1031 intermediaries, real-estate CPAs, $500/month.
  - **s10 pre-MLS distress** (`s10_pre_mls_distress.py`, daily): lis pendens, tax certificates / delinquencies, estates and
    sheriff sales with a fresh adjournment (snapshot `s10_adjournments`) on unlisted properties; adjournments left = 5 -
    used (N.J.S.A. 2A:17-36); an INTERNAL one-page queue mailed to the operator's own inbox ("[njw-s10] <date>",
    `StreamResult.internal` -> `swarm_firm.mail_internal`, written under `internal/` so no client delivery picks it up);
    never an e-mail to a homeowner (FRFPA: letters only, operator approved). The listing-agent docket sheet (operator
    2026-11-10: "weaponize s10"): per town, properties with a foreclosure lis pendens filed in the last 30 days or a
    sheriff sale in the next 30 (+ tax-sale / estate records of the same 30 days) on no MLS listing, provable only where
    the ZIP was harvested within 7 days (`stale_listing_harvests`) and no live `listings` row matches; columns property,
    filing, filed or sale date, docket / sheriff #, "Assessed value (public record)"; the sheriff's published upset on
    sheriff-sale rows only, no other debt figure, no names, `address_ok` on every row; footer "contact homeowners only as
    NJ law and your brokerage allow (FRFPA ...; no rescue promises)". Targets: LISTING_AGENT contacts with a business
    e-mail (no office inbox, `firm_outbox.stop_reason` clear) and a live listing in that town, ranked by
    `deal_desk.flipper_agents` score, else listings there; never in deal talks (`s2.in_deal_talks`); an existing target
    is reused as is, a new one is kind investor_agent, stream s10. ≤ `agent_pitches_per_run` (6) a weekday run, one per
    agent per 14 days (`s10:agent:<email>:<iso-week>`). Touch 1: "Hi <First>, we pulled N new foreclosure filings and
    sheriff sales in <Town> this month that aren't on the MLS, including <Street>. Want the docket sheet, either to talk
    with the owners about listing or to work with us on the investor side?"; Touch 2 = the sheet's masked sample + "$250
    a month per town (`agent_price_monthly`, 99 in settings), flat, no referral fee and nothing tied to a listing or sale
    (N.J.S.A. 45:15-3)"; follow-ups are the outbox's nudges; an agent already in another stream's sequence is skipped. Run log: agent_targets / agent_pitches / agent_sheets (counts).
  - **s11 sheriff-sale bid sheets** (`s11_sheriff_bid_sheets.py`, daily, 2026-11-10): every active SHERIFF_SALE 1-21 days
    out (not closed, stayed, on hold or unseen on CivilView for 14 days; never a bare-number "UNMATCHED" parcel), one PDF
    per county in sale order: sheriff # / docket, address, MOD-IV facts, the plaintiff by name (a lender, association or
    town, never a person: `plaintiff_name`, also used by s3), the notice's upset / judgment as printed, stated prior liens,
    adjournments used / left per party (2 debtor, 2 lender, 1 agreed: N.J.S.A. 2A:17-36), the recorded-sales range for the
    town and product (min-max of public-record sales, never "value") and the rehab tier; a surviving-lien checklist
    (municipal liens and tax certificates, association 6-month priority, IRS 120-day redemption, senior mortgages, the
    10-day objection window, deposit terms), "order a title search from a licensed title producer ... not a title search,
    title insurance, legal advice or an appraisal" and the FRFPA line. Touch 1 names one sale 3+ days out; a one-page
    masked sample; $199 a month per county or $39 a property, plus NJ sales tax. Targets: cash-buyer families that took
    title by a sheriff's deed (`sheriff_families`: NU code 12 or a sheriff grantor) synced from prospects as
    `sheriff_bidder` (s2 leaves those families to s11).
  - **s12 town market reports** (`s12_town_market_reports.py`, daily, 2026-11-10): per town a one-page report built only from
    the county deed exports we hold: arm's-length class 2 sales ($30K+) for the last 3 and 12 settled months (the 60 days
    before the newest recorded deed are still filling in), count, median price, median $/sqft, company-buyer share, by
    product; the pipeline as counts only (sheriff sales placed only when the address names the town, "at least N" when
    some are unplaced); the MOD-IV implied tax rate with the Chapter 123 ratio; s7's dead-zone listing count where s7's
    pass covers the town; a ready-to-send 4-sentence e-mail box. Any figure from fewer than 5 sales is suppressed; no
    address, name or single sale (REC Bulletin 13-05 / N.J.S.A. 45:14F footer). Pitched to listing agents with 3+ live
    listings in a reported town (kind `farm_agent`); $79 a month per town or $149 exclusive, plus NJ sales tax; s12
    delivers each subscriber's own town monthly itself (never another town's or an exclusive agent's file). Supply grows
    with the county deed exports the operator drops in (today: Elizabeth only).
  - **s13 builder teardown digest** (`s13_builder_teardowns.py`, daily, 2026-11-10): live listings in the target counties
    whose own words read as a teardown or a lot (negation-aware: listings that address builders, teardown / knock down,
    build your dream home, value is in the land, subdivide, buildable, two lots; "oversized lot" / zoning only when not
    retail; a bare "builder" never counts) or whose MOD-IV land share (`assessed_land` / land + improvements) is 60%+ on a
    house built 1960 or earlier; condo / non-residential / new construction / wrong-parcel rows left out. One sheet per
    county with 3+ rows plus an all-county sheet (street, lot, land share, built, living area, list price, days listed,
    the listing's own words, the brokerage; "not an appraisal, BPO or CMA; no opinion of value"; zoning and demolition
    approvals are the buyer's). Pitched to `builder_developer` targets: "<street> in <town> is listed as \"builder's
    opportunity\" on a 0.31-acre lot, one of N teardown and lot listings I found in <county> this week"; the sheet's first
    page is the held sample; $249 a month for one county or $499 for all nine, plus NJ sales tax. Supply follows the
    harvested ZIPs (mostly urban today; suburban builder towns need their ZIPs in `stale_listings.zips`).
  - **B2B targets** (`config/b2b_targets.yaml`, 585 firms, 539 with a published e-mail, each with the page it is printed
    on; +327 from research agents on 2026-11-10): 78 hard-money lenders + 8 mortgage brokers, 53 oil-tank firms, 51 HVAC, 47
    roofers, 33 rehab GCs, 31 dumpster firms, 44 builders / developers (seeded to s13), 34 1031 intermediaries, 15 cost-seg
    firms, 17 CPAs, 59 tax-appeal attorneys (taxpayer side; firms that defend towns left out) and 55 surplus attorneys (owner-side, defense and tax-lien firms; lender-side foreclosure firms left out: they never buy owner-side surplus research), 28 investor brokerages, 25 flippers ("we buy houses" companies), 7 transaction coordinators (unseeded: no
    product for them). Measured on the Nov 2 snapshot (forced run, 43 s): s1 101 convertible
    of 1,449 listed; s2 4 digests; s3 257 rows / 8 PDFs; s4 97 triggers / 11 PDFs; s5 22 entities; s6 19 packets of 1,795
    high-tax parcels; s7 0 in a dead zone; s9 119 triggers; s10 123 rows.
  - **First live day (2026-11-09), fixed the same afternoon**:
    - targets are seeded whenever `config/b2b_targets.yaml` appears or changes (`swarm_firm.targets_digest`), never
      marked done while it is missing (the first run predated the file and every specialty stream had nobody to pitch);
    - s10's PDF goes in `StreamResult.internal`, so `mail_internal` sends "[njw-s10] <date>" to the operator's inbox;
    - pitch copy states only counts the data shows ("3 fixer listings and 1 investor resale around Elizabeth", never
      "a lot of"); a buyer family filed under a person is "you", never named in a subject; subjects say "week of
      <Monday>" (`streams.base.week_of`);
    - reply reader: an amount beside a value / fixed-up / comps cue with nothing about the seller in between is a value
      opinion, not a counter ("more like $645,000 give or take vs $670,000"); "the ability to take her house off the
      market by going into contract if ..." is hypothetical, not a contract; "tenants will be out before closing" adds
      no tenant buffer;
    - a priced reply sent from a sealed note carries "Who's buying: an investor buying as a principal ... may assign
      the contract" when its text doesn't say it (the attached LOI says it too);
    - run log: `sN_waiting` per stream (s1 = agent replies needing approval);
    - Touch 2 never goes out by itself once an offer is on record (`lead.offer_amount`): 14 Example Ave got its opening
      offer e-mail again after three offers, because "no repairs or credits available for the buyer" read as
      "it's available" (the bare pattern had no word boundary: "cred-its available"); "available" after credits /
      repairs / financing / concessions / times is never the house (`reply_negotiator._AVAIL_NOT_HOUSE`);
    - the inbox step is repeated once after a Gmail timeout (60 s per socket operation): 6 of 29 runs had lost it.
  - **VIP pocket-listing agents** (operator 2026-11-10, `engine/vip_agents.py`): an agent who offered to send her
    other as-is / estate listings is marked with a sealed note `{"vip_agent": "<e-mail>"}` (swarm_state `vip_agents`).
    When she e-mails an address we don't have, the same inbox check finds the parcel on NJGIN in a target county
    (residential class 2 only, never a suppressed address or her signature's office), stores a pocket listing
    (Listing + ACTIVE_LISTING, source `vip_agent`, her price as the ask, her words as the description), makes her the
    listing agent, underwrites it live and reads her e-mail as "still available" on that house (`match_method`
    `vip_pocket`): the desk's one firm number when every certainty check passes (sent by itself under the Touch 2
    rules), else the no-price net question. A street we already hold in the same town is reused; one the parcel
    lookup can't find stays on the original thread for a person.
  - **Written answers, no stalls** (`reply_negotiator`): a "call me" with no number gets "I'm tied up in meetings and
    property reviews most of the day, so e-mail or text is the fastest way to reach me; the seller's as-is bottom line
    and big repair items?" (or a call-window ask when the agent won't negotiate
    by e-mail); a proof-of-funds ask with no verified partner gets "no letter today; the sqft and condition?" instead of
    the old promise of a letter. Both are `SAFE_NO_PRICE` (sent by themselves).
  - **Calendar** (`calendar.mode: firm`, `gcal_sync.firm_mode`): only the 📊 10-Stream Firm Status (key `desk:<day>`,
    the stream table above the desk's own lines), attorney-review / FRFPA / closing deadlines, the sign-in reminder and
    a ✅ event of at most 5 warm actions (an agent accepted; a B2B prospect said yes). Follow-up / call-back / reply /
    sheriff-sale / call-block / daily-goal / today's-ten events are no longer desired, so their future copies leave the
    calendar on the next full sync. Tests pin the old full mode (`conftest._full_calendar`).
- **The CEO re-architecture** (2026-11-14, the operator's master directive after 3 weeks of live data):
  - **Forensic audit** (`engine/ceo_audit.py`, desk task `audit`): every house the desk e-mailed, classed accepted /
    warm / dead / engaged / silent from the stored replies; rates by offer-to-ask band, units, condition, tenants,
    estate, days on market, price cut, county, living area on record; opener and Touch-2 progression; firm-stream sends
    vs replies; dropped threads (agent wrote last; sends are naive Eastern, replies UTC: compared in one zone); the top
    15 clone deals. Mailed to the operator ("[njw-audit] ..."); the log has counts only. First run (152 houses): 50%
    reply to openers, 17 warm, all price agreements at 82-89% of the ask, 0 warm under 65%; living area on record
    54% vs 38% reply; subscription pitches 1 reply in ~72 sends; s1 buyer notes 2 replies in 20.
  - **Clone score** (`engine/lead_scoring.py`, settings `clone:`): cold listing-agent openers go only where our offer
    (buyer max - target fee) is 75-94% of the ask (`min_offer_ratio` / `max_offer_ratio`; above it the comps are
    probably off), 72% only on a day with fewer than `fallback_when` (15) corridor candidates (`lead_scoring.eligible`,
    ranked after them), asks $180K-$900K (`min_ask` / `max_ask`: what local flippers fund), never retail or off-market,
    best score first (2-4 units, tenants / rents, estate, listed foreclosure, 75+ / 120+ days, price cut, fixer words,
    `investor_towns`, living area on record), in `agent_outreach.candidates`. The price is untouched.
  - **Note items** (2026-11-14): `"offer_on_table": N` on a lead item records an offer already made (e-mail or call) as
    the written offer (never lowered) and sets the lead NEGOTIATING ("notes" kept on the lead; the audit counts it
    warm); `{"brief": "<street>"}` mails the house's facts, listing, valuation, comps, firm offer and thread to the
    operator ("[njw-brief] ..."), after any facts in the same note were saved and re-valued; `close_replies` takes
    `true` as well as a reason (a boolean had crashed after the reply went out, rolling back the record of a sent e-mail).
  - **Listing facts** (`engine/listing_facts.py`): the living area ("approx 2,400 sq ft", "each unit is 1,100 sq ft"
    x units; never a lot, garage, basement or commercial area, never an estimate) and rents the listing states; a
    stated area is saved (`sqft_source` "listing_text") and the valuation flagged `revalue`, which `offer_math.trickle`
    re-values live (no pre-flight HOLD). Run in every daytime desk run before the trickle.
  - **Frozen streams** (`research_firm.frozen_streams`: s2-s7, s9-s13): no new cold pitch or nudge (`firm_outbox.frozen`);
    replies, released samples and paid deliveries still go. Daily cold budget 40 = 26 listing-agent openers
    (desk.yml `DAILY_OPENERS`) + 14 partner / buyer notes (`research_firm.ramp` [14]).
  - **Auto partner notes** (`partner_blast.auto_run`, settings `partner_auto:`): a reply that accepts, a counter within
    $25K of our final, or a proof-of-funds ask on a house we can price queues one partner-note blast for its county
    (county, product, a rounded $50K+ band: never the address or our number), once per house, 2 a day, no county blasted
    in the last 7 days, one partner note per address per 14 days.
  - **Two options on tenant-occupied houses** (`reply_negotiator.tenant_option_line`, `negotiation.tenant_in_place_*`):
    every priced answer and Touch 2 on a house with tenants (the agent said so, or the listing says tenant-occupied /
    states rents) adds "Two options: $A delivered vacant at closing, or $B with the lease(s) in place" (B = A less the
    larger of 6% and $15K, down to $1,000) in the Offer Summary. Vacant is the seller's to deliver (Anti-Eviction Act).
  - **Reader fixes from the audit**: "accepted the offer ... under contract" is another buyer's offer (14 Example St);
    "will not work", "not (the) offer he is looking (for)", "not looking for a sale to a flipper", "would not go much
    below" are noes.
  - Tests pin the pre-CEO behavior for the shared fixtures (`conftest._pre_ceo_engine`); the new rules have their own.
- **The scale-up: 110 cold e-mails a day** (operator 2026-11-14, "maximum outreach on the two things that convert";
  `tests/test_scale_up.py`):
  - **Volume**: 80 listing-agent openers a day on clone deals (desk.yml `DAILY_OPENERS` "80", every day) + 30 partner /
    buyer notes (`research_firm.ramp` [30]); the frozen subscription streams (s2-s7, s9-s13) still send 0 cold.
    `outreach.daily_email_limit` 140 (openers + room for nudges), `reply_daily_limit` 250 (Gmail allows ~500).
  - **One clock** (`cold_guard.cold_gap_ok` / `note_cold_send`, `outreach.cold_gap_minutes` [4.5, 6.5],
    `shared_cold_clock`): every cold first touch (an opener or a partner / buyer note) waits a random 4.5-6.5 minutes
    after the last one; `cold_guard.on_pace` spreads each daily cap evenly over 8 AM-8 PM (an hour's share + 1, the
    shortfall made up later). Replies, approved answers and nudges in an existing thread don't wait for it.
    The desk run within `cold_gap_slack_minutes` (1.5) of the random target sends, never sooner than
    `cold_gap_floor_minutes` (3.5) after the last cold e-mail (2026-11-15: a 6.2-minute target missed the ~6-minute run
    cycle and cold mail went every 12 minutes, ~60 a day; then a 4.5-minute floor skipped every other ~5.2-minute run,
    because the send step lands at a different minute each run, and cold mail went every ~9 minutes, ~85 a day; the
    caps and `on_pace` hold the volume, not the floor). **Fair share** (`cold_guard.yield_to_notes`, `firm_outbox.note_share`): the drip runs before
    the firm outbox in every desk run, so it gives the slot to a waiting partner / buyer note whenever the notes are
    further behind their daily cap than the openers are behind 80 (2026-11-15 morning: 0 of 30 partner notes had gone
    while the openers took every slot); a slot no note used is not given up again for 30 minutes.
  - **The drip** (`gmail_autopilot.drip_openers`, desk.yml `OPENER_DRIP` "on", `CYCLE_SECONDS` 270 for a ~5.5-minute
    cycle; 300 gave cold mail every ~8 minutes, ~90 a day): each desk run sends at most ONE new opener (when the clock and the pace allow) plus up to
    `outreach.drip_followups_per_run` (3) Day-3 / Day-7 nudges and Touch 2 cards, same gates and logging as the 🚀
    batch; swarm_state `daemon_daily_openers` counts the day's openers and nudges. `OPENER_DRIP` "off" = the old waves.
    **Second cold slot** (2026-11-16: a run takes ~8.5 minutes end to end, so one cold e-mail per run capped the day near
    85 of 110; 36 of 80 openers by 6:30 PM): at the end of every `run` (after the burner tick and the calendar sync) the
    drip is asked again, then one firm-outbox send; the same clock / pace / fair share decide, so it sends only when the
    gap since the run's first cold e-mail has passed. Run log `slot2` = "opener" / "note"; desk.yml `SECOND_COLD_SLOT`
    "off" turns it off.
  - **Day 3 and Day 7** (`outreach.nudge_days` [3, 7], `agent_outreach.first_followup` / `next_nudge`): an unanswered
    cold first touch gets a one-line nudge on Day 3 and Day 7 (10:00, Sunday -> Monday), then nothing; a live thread
    keeps the 48-hour follow-up. Empty `nudge_days` = the old 48-hour cadence.
  - **Clone tiers** (`clone.tiers`, `lead_scoring._tiered`, `tier_floors` [0.78, 0.72, 0.65]): Tier 1 = our offer at
    78-94% of the ask on a 2-4 family, fixer, listed foreclosure or 60+ days; Tier 2 = 72-78% with a motivation sign
    (price cut, tenants / rents, estate, "as-is" / "cash only", fixer words, 75+ days) plus any other 75-94% listing;
    Tier 3 = a fixer / estate / 2-4 family / listed foreclosure in `tier3_counties` or an investor town whose living area
    isn't on record yet (the opener asks "still available?"; the seller's net comes before any price), 65%+ when we have
    a number. Never retail, off the market, outside $180K-$900K or above 94%. The 75% floor still governs any written
    number (Touch 2 at 72-75% is the ask-first net question unless the seller is distressed).
  - **Listing facts everywhere** (`listing_facts.enrich(limit=None)`, `units_stated`): the morning refresh and desk task
    `facts` read every live listing's stated living area, rents and "2-family" / "triplex" / "3 unit" (kept in
    `Listing.raw_json["parsed"]["units"]`; the clone score uses it, the property record isn't changed). Task `facts` then
    re-prices everything offline and re-values every newly sized house live (`offer_math.trickle`, 45-minute budget,
    Realtor.com throttled) and prints the tier counts (`tier1` / `tier2` / `tier3` + `_new` = never e-mailed).
  - **Harvest** (`stale_listing_distress_agent.qualifies`): every price cut and every 2-4 family comes in whatever the
    days on market (was 60+ days, cuts at 45+, distress words); 8 more investor ZIPs (Sayreville, Red Bank, Belmar,
    Bradley Beach, Keyport, Lodi, Clifton); back-on-market houses come from s8's status snapshot.
  - **Partner notes in every live county** (`partner_auto`: `daily_sweep`, `house_gap_days` 7, `county_gap_days` 2,
    `max_per_day` 6, `limit` 15, `live_days` 21): besides the blast when a reply turns warm, every house with our number
    on the table and the agent in touch inside 21 days re-blasts its county (county + product + band only) every 7
    days, a county at most every 2 days, one note per address per 14 days; the outbox paces them on the shared clock.
  - The bounce / Gmail-block auto-pause, the DNS check, the stop lists and the warm-thread hold are unchanged and cover
    the new volume. Tests pin the old behavior for the shared fixtures (`conftest._pre_ceo_engine`).
- **Tri-state expansion** (2026-11-15, operator: "all 21 NJ counties + Eastern PA & Downstate NY with state-aware
  pricing & partner matching"; `tests/test_tri_state.py`). Sources (checked 2026-11-15) are in config/nj_deal_costs.yaml
  `states:`.
  - **Which state**: `core/states.py::property_state` = `Property.state_code` (new column; None = NJ), else the ZIP
    (NJ 070-089, PA 150-196, NY 100-149), else NJ. Every NJ record and every NJ rule is unchanged.
  - **Pricing** (`quant_pricing.costs_for(state, city=, county=)`, `transfer_tax()`; the underwriter passes the house's state
    and city): NJ = costs() itself (RTF + graduated fee, seller pays). PA = state 1% + local (usually 1%; Philadelphia 3.578%
    since 2025-07-01 = 4.578% total, Allentown 1.5%, Reading 4%, Chester City / Upper Darby / Radnor 1.5%, Coatesville 2.5%,
    from the Chicago Title "Variations From 1% Local Transfer Tax" chart of 2026-01-21), split 50/50 as customary: the end
    buyer pays half buying (joins the closing %) and half reselling; Philadelphia's tax rate 1.4%. NY = state 0.4% + city
    (Yonkers 1.5%, Mount Vernon 1.5% since 2024, Peekskill 1%), seller pays; the 1% mansion tax at $1M+ is the buyer's
    (above the harvest's $900K cap); the buyer's attorney $3,000 + 1% title / searches, the seller's attorney $2,500, a
    7-month hold, 2.5% taxes when the listing states none. Peconic Bay towns (2% buyer tax) are not harvested. Outside NJ
    there is no recorded-purchase calibration: alpha = 0.70 (`alpha_default`). The ROI / profit floors are the same.
  - **Offer terms** (`contracts._build_loi_state`, `core.states.follow_terms` / `contract_terms_line`, `deal_locks.disclosure`
    / `short_disclosure` / `buyer_name`, `agent_outreach._state_words`): PA = a 10-business-day inspection and due-diligence
    contingency with full termination and deposit refund; the buyer purchases directly, in its own name or a disclosed
    joint-venture entity it is a member of (one deed, one transfer tax); never "and/or assigns", never assigned or sold for a
    fee: Act 52 of 2024 (RELRA, eff. 2025-01-04) makes wholesaling an equitable interest a licensed activity and Philadelphia
    licenses residential wholesalers. NY = "subject to a formal contract drafted by the seller's attorney and reviewed /
    approved by the buyer's attorney, and a 10-business-day physical inspection before contract execution"; the seller pays
    the transfer taxes; assignment only as that contract allows. Openers outside NJ ask "still available, or already under
    contract?" (not attorney review). The NJ PSA draft and the Item 14 rider are refused outside NJ (the attorneys draft).
    A NY owner-occupant in foreclosure: the Home Equity Theft Prevention Act (RPL 265-a) is named in the LOI, like FRFPA.
  - **Listing facts** (`listing_facts.taxes_stated` / `payload_taxes`): with no MOD-IV outside NJ, the Realtor.com payload's
    latest `tax` (stored on the listing at harvest) or the description's "Taxes: $6,432" / "$450/mo" fills
    `Property.annual_taxes` when empty (`annual_taxes_source` "listing"); sqft / rents / units as before.
  - **Harvest rotation** (`stale_listings.rotation`, `rotation_plan` / `advance_rotation`, swarm_state `stale_rotation`): the
    125 core NJ ZIPs every morning, then `groups_per_run` (1) of 12 expansion groups (181 ZIPs: NJ Burlington / Gloucester,
    Atlantic / Cape May, Ocean, Cumberland / Salem, Warren / Sussex / Hunterdon; Philadelphia north and west / south, Lehigh
    Valley, PA suburbs; Westchester, Hudson Valley, Long Island) inside `max_minutes` (15), so the 80-minute refresh keeps
    its time to underwrite; the night `value` task harvests the next group first (`rotation_only`, <= 15 min) and then
    values for 55 minutes, so each group comes round every 6 days. The cursor moves only past a group harvested in full. A PA / NY listing never touches NJGIN: it becomes a listing-only property
    (`{ST}-{COUNTY}-LISTING-{street}-{zip}`, state_code, county, the listing's beds / baths / year / sqft / point, payload tax,
    2-4 units from the words) and is valued off sold listing comps. Price cuts, 2-4 families and the off-market sweep work
    the same everywhere.
  - **County rosters** (`deal_desk.county_roster` / `county_rosters`): `flipper_agents` adds listing signals that need no deed
    records: +1.5 per 2-4 family, +0.75 per fixer, +2 per flip resale the payload shows (sold <= 18 months ago, listed at
    1.25x+; `last_sale_price` / `last_sale_date` now stored on the listing), capped at 10; so every active county, PA and NY
    included, has investor agents for `partner_blast.pick`. Desk task `facts` logs `roster_counties` / `roster_ready` (15+) /
    `roster_agents`.
  - **Global ranking** (`lead_scoring._tiered`, `diversify`, settings `clone:`): inside each tier the clone score plus the
    flipper's profit spread (1 point per $10K above the $45K floor, max 8); then at most 25% of the day's 80 openers per
    county and one listing per agent up front, the rest after. `tier_counts` adds `t12_nj` / `t12_pa` / `t12_ny`.
  - **Philadelphia city on hold** (operator 2026-11-15): `outreach.cold_hold_zip_prefixes` ["191"] (`core.states.cold_hold`):
    no cold opener, first offer or nudge to a listing in a 191xx ZIP (the clone score marks it ineligible and
    `agent_outreach.deliver` refuses a cold send; a reply to an agent who wrote back still goes), and the two
    Philadelphia rotation groups are `enabled: false` (no harvest). Pennsylvania volume = the 39 Lehigh Valley + suburb
    ZIPs. Reason: the 4.578% transfer tax and the city's Residential Property Wholesaler License.
- **ack_wait_quietly** (2026-11-15, Joy at 14 Example Pl: "I'll send you a response on Monday" had been drafted an answer
  asking for a number): `reply_negotiator.wait_promise` reads a short reply that only promises an answer later ("I'll
  send you a response / get back to you / let you know on Monday", "waiting to hear from the seller", "let me check with
  the seller and I'll get back to you", "my client is traveling so I will do my best to get in touch. Standby."), with no
  question, number, price / contract / tenant / POF talk, stop request,
  "available" or ask for our offer. Intent ACK_WAIT: no reply is drafted and **no e-mail goes out, on any deal** (human-only
  and warm ones too); the row is dismissed ("ack_wait_quietly: ..."), the promised day is kept (today / tomorrow / a
  weekday / end of week / next week; none named = 3 business days) and the lead's follow-up is the next business
  morning after it at 9:30 (`rn.record`). swarm_state `ack_waits` holds lead -> {reply, day, promised, followup} (no
  text); a new reply on the lead clears it (`clear_wait`); `overdue_waits` feeds the ✅ calendar event ("<street>: the
  agent promised an answer on Monday and nothing has come. Follow up today"). Rows read before the rule are re-read
  and closed the same way (`refresh_open_replies`), and a row closed from the chat (`close_replies`) that is a promise
  registers its follow-up too. A bare sign-off ("I will Thank You! Have a great Day!", "Will do", 2026-11-16 14 Example Hwy /
  14 Example Ave: `reply_negotiator._SIGNOFF`) is the same quiet wait with no day named. `tests/test_wait_and_holds.py`.
- **Email-first week** (operator 2026-11-15: the cell can't call or text through Nov 22; `outreach.email_only_until`
  "2026-11-22", `human_copy.email_only()` / `busy_line()`): no copy invites a call. A partner's yes gets
  `firm_outbox.NC_ASK_EMAIL` ("Reply \"I agree ...\" and I'll send the exact addresses and numbers right over by email"),
  "call me" is answered "I'm tied up in property reviews today and fastest on email this week. What did you want to go
  over, and where does the seller need to be for a clean as-is cash close?", and Touch 2 after "call me" says the numbers
  are in writing instead of "I'll give you a call". Empty or past date = the old wording (tests pin it off).
  No e-mail signature prints the phone that week (`human_copy.sig_phone`; 2026-11-16 an agent dialed it and it didn't work);
  the operator's details keep it for scripts and documents.
- **Four warm-lead rules** (operator 2026-11-16, from that day's [njw-hold] misreads; `tests/test_master_fixes.py -k rule`):
  1. **Walkthrough logistics** (`reply_negotiator._WALKTHROUGH`, `_live_deal`): on a deal with our offer (or an offer stage /
     a human-only lock), "24 hours notice for the tenants to let us in" / "appts on my calendar" is intent
     WALKTHROUGH_LOGISTICS, kind `walkthrough_logistics`: a scheduling answer, never a number or another LOI.
  2. **No second net question** (`agent_outreach._asked_net`, `_missing_facts`): once the ask-first "what would the seller
     need to net?" went out, a later Touch 2 ("What's your offer?") asks only for the facts the number needs (square
     footage and rent / occupancy, or the certainty check's own fact), packet reason `facts_followup`; it may go by itself
     once (`gmail_autopilot._ask_first_sends` < 2 and no fact question before). The same holds in the negotiator's
     "several offers" answer (2026-11-16, 14 Example Ter): after the net question it steps aside with no number
     ("MULTIPLE OFFERS: STEP ASIDE") instead of asking again.
  3. **Price drop = new ask** (`_PRICE_DROP_BEFORE`, `ParsedReply.new_ask`, `apply_price_drop`): "we dropped the price to
     $590k" (even wrapped across lines) is never their number; `record()` writes it on the live listing signal and the
     listing row (only a cut to 50-100% of the old ask) and notes it on the lead; PRICE_DROP is auto-send-eligible.
  4. **Mortgage-payoff floor** (`_PAYOFF_FLOOR`): "can only take $485k with paying off the mtg" / "bottom line" / "needs to
     net" above our reach (final < 92% of it) is a hard seller floor: the two-sentence polite close, not a facts question.
- **Contract status, once** (2026-11-16, 14 Example Ave: "It's not under contract - contracts are out" got "congratulations
  on getting it under contract" right after the agent corrected us): "not under contract" next to "contracts are out" /
  "out for signature" is BACKUP (sent for signing, nobody signed); and once an earlier agent reply on the lead was read as
  under contract or backup (`_contract_status_discussed`), the negotiator never congratulates again ("Thanks for
  clarifying ... a clean backup"). "I'll keep you posted" is an ack_wait (no e-mail); `clientcare@` is a brokerage inbox. "I will definitely keep you in mind" after our polite close is a thank-you (`rn.is_keep_in_mind`):
  dismissed with nothing to answer, whatever our last e-mail said. "Sure will! Thank you again" (14 Example St) is a thank-you too. On a live
  deal, a short "Any time this week" (14 Example Ave, `_AVAILABILITY`) is walkthrough logistics like rule 1: "I'll confirm
  a day and time for the walkthrough", no number. "Recent Sold 5 Comps" is comp data, never SOLD, and "listed on the South Jersey MLS for 600k"
  is the list price (14 Example Ave, 2026-11-17); "We will forward the email to seller" is a quiet wait (14 Example Ter).
- **Rent rolls are never prices** (2026-11-16, 14 Example Ave: "the superintendent ... pays $450 per\nmonth" read as "ACCEPT
  & LOCK UP NOW: $450,000"): the unit / label checks also read across a wrapped line, and an amount after a tenant /
  unit / super / rent word plus "pays" / "at" / ":" (`_RENT_CONTEXT`) is rent. Priced answers on a PA / NY house carry
  no NJDEP / N.J.S.A. / N.J.A.C. risk lines (`_risk_lines(intents, state)`).
- **Note items for live threads** (2026-11-16): `"cc"` (an address or a list) on a lead item copies a co-listing agent on
  that answer (live threads only, never a bounced address); `"attach_from": "<Gmail message id>"` on a `firm_reply` item
  forwards that inbound message's attachments (PDF / Word / Excel / images, <= 12 MB each, 17 MB in all; found read-only
  by X-GM-MSGID in All Mail, `gmail_autopilot.forward_attachments`) in the answer: the agent's lease and rent ledger to
  the money partner. The message text is never stored. `"subject"` + `"new_thread": true` + `"cc"` on a `firm_reply` item
  send the answer as a fresh e-mail (its own subject, no In-Reply-To, a Cc header; `firm_outbox.cc` column) to the same
  person: 2026-11-16, Matthew's full update "not buried in the 7-message thread".
- **Proof of funds before presenting = priority partners** (operator 2026-11-17, 14 Example Stocking Ln: "No offer can be
  presented without proof of funds"; `partner_blast.auto_run`, `partner_auto.pof_*`, `tests/test_partner_blast.py -k proof`):
  a POF_REQUEST reply on a house with our written offer tags the deal `needs_pof_priority` (swarm_state, lead id ->
  since / county) and queues one blast to the county's top `pof_limit` (10) money partners at once (key `pof-<lead>`,
  county + product + band only), outside `max_per_day` and the county gap (`pof_max_per_day` 4), even for a house the
  auto trigger had already decided. Those notes sort first among queued cold mail (`firm_outbox.send_due`) and take the
  drip's next cold slot (`firm_outbox.pof_note_waiting` -> `cold_guard.yield_to_notes(priority=True)`), every other
  slot only (when the last cold e-mail was a note, the slot is the opener's: 2026-11-17, ten POF notes had taken every
  slot from 8 AM and no opener went for 2.5 hours). A drip run that sends nothing logs why (`drip_skip`: limit /
  yield_note / no_room / no_cards / no_opener_card / pace / clock / paused / off_hours). Never a claim
  of proof of funds we don't have (CFA).
- **Two-way cross-audit** (operator 2026-11-17): the operator drafts prompts in a strategist chat; before acting, every
  status, reply, number and claim in a pasted prompt is checked against the live Gmail threads and the desk's numbers
  (`[njw-brief]`; a sealed note `{"brief": "<street>"}` mails one); a newer e-mail, an unmentioned reply or a mismatch is
  flagged and handled, and sent copy is corrected until every claim is true (first audit: a $98K profit that was $75.6K,
  an "attorney-approved" walkthrough that was only "any time this week", competing $550K cash offers left out).
- **Notes that wait for the send window** (operator 2026-11-17: replies written at 2 AM must go out at 8 AM, laptop open or
  not; `cloud_desk.hold_scheduled` / `run_scheduled`): a sealed-note item with `"not_before": "<ISO, naive = Eastern>"` in the
  future is held in the encrypted desk state (swarm_state `scheduled_notes`) and applied by the first desk run inside send
  hours after that time, before the inbox step, so the desk's own answers never go on top. An item whose agent (lead
  items: an e-mail touch on the lead) or prospect (firm_reply by e-mail: a sent firm-outbox row) got an e-mail from us after
  it was queued is dropped (`scheduled_skipped`). Run log: `note_scheduled`, `scheduled_applied` / `_skipped` / `_waiting`.
- **Hard pass = dead, no reply** (`reply_negotiator.hard_pass`, intent HARD_PASS, `negotiation.hard_pass`,
  `tests/test_hard_pass.py`; 2026-11-14 14 Example Ave got the ceiling PDF two minutes after "Not interested ... wish you
  the best in your home search", 2026-11-17 14 Example Ave "call other agents with nonsense"): "not interested" (nothing
  after but thanks / at this time), "wish you the best ... search", "call other agents", "nonsense", "we went thru this
  already", "stop wasting my time" win over every other intent (never in a question or after if / unless): kind
  `hard_pass_no_reply`, no draft, no LOI, the row dismissed, the lead DEAD + human-only (`deal_locks.mark_dead`; the
  agent's address too when they said go away altogether). `deal_locks.hard_passed` re-reads every inbound reply on the
  lead, even one we answered by mistake, and `agent_outreach.deliver` refuses any e-mail on a dead or hard-passed lead.
  "The accepted offer is above asking" is another buyer's deal (UNDER_CONTRACT), never ACCEPT. Note items on a lead:
  `"dead": "<reason>"` (DEAD, follow-up cleared, human-only, replies closed) and `"quiet_checkback_days": N` (replies
  closed, no e-mail, next touch N days out at 10:00); run log `dead_marked` / `quiet_checkbacks`.
- **Net-to-seller line** (`outreach.net_to_seller`, `human_copy.net_to_seller_line`): every priced agent e-mail (Touch 2,
  negotiator priced answers, `send_custom_reply` with a price, listed-foreclosure packets) carries one sentence under the
  signature: unrepresented principal buyer so no buyer-agent commission is requested from the seller; truly as-is, $0
  inspection or repair credits, unwanted items may stay; all cash, no mortgage or appraisal contingency, closing in 21-30
  days or on the seller's date. The LOI says the same (Closing row "Within 21-30 days after attorney review / due
  diligence / contract signing, or on the Seller's preferred date" + a "Seller's net" row; `outreach.fast_close_days`).
  Never that we pay the agent or touch their commission.
- **Below-floor ballpark** (`negotiation.ballpark_math`, operator 2026-11-17, reversing the 2026-11-14 "no repair / tax /
  carry math" rule for this case only): an agent who replied on an ask-first house (or one under the 75% floor) gets, once
  per lead, "Nearby renovated sales run about $ARV; less roughly $REHAB in updates and about $CARRY in taxes, carrying and
  closing costs (plus a margin for the risk), that puts my as-is cash number around $FINAL. Would the seller consider a
  written offer near that?" ($5K rounding, the final = best and final) instead of a no-number note: quant breakdown on
  record, confidence >= 50, no HOLD / retail / FRFPA / skip, no ballpark or ceiling sent before. Not a written offer (no LOI,
  `offer_amount` untouched); it auto-sends only where the no-price note did.
- **Partner economics** (operator 2026-11-17; CLAUDE.md's earlier "no house's price, a rounded band only" partner-note rule is
  relaxed by the operator's choice): `partner_auto.teaser_economics` adds to every automatic partner note "Target purchase
  ~$X, est. rehab ~$Y, ARV ~$Z (nearby renovated sales), projected net investor profit ~$P (~N% ...)" (`pb.teaser_line`:
  buyer basis = our offer + $10K, $10K rounding, profit $5K; old text when no numbers); still no street. After a partner
  agrees not to go around us, `research_firm.waterfall_memo` queues in their thread `firm_outbox.waterfall_memo`: the top
  1-3 live offers in their county (s1 live offers; not under contract with someone else, not no-assignment / PA, no
  direct_buyer for someone else, `address_ok`) with specs, a truthful status ("my written offer of $X is with the listing
  agent" only with an OFFER_SENT_TO_AGENT), contract + $10,000 = buyer basis, rehab, carry / money / closing, all-in, "ARV
  estimate", resale net, profit and %, top 3 comps, only deals in the partner's own state and never a closed one (a plain no
  / polite close / hard pass / dead lead: `firm_outbox._closed_deal`; 2026-11-17 a Westchester partner got an Ocean County
  house whose seller had turned us down),
  and never a deal we stepped back from (`firm_outbox._stepped_back`: our answered text says "step back for now" / "can't get
  to $" / "don't reach $", or the seller's stated number is above the buyer basis shown, unless the agent came back with a
  lower counter; 2026-11-17 14 Example Ave and 14 Example St, the latter in attorney review since Nov 9), and "none is under contract yet; once one is and attorney review ends,
  I'd assign the contract to you at the buyer basis". No warm deal = nothing automatic (never "I don't have one under
  contract today"). `off_market_only` buyers (a firm_target note item, or a reply like "if it's listed I'm not
  interested") get no partner note about a listed house (`pb.pick(off_market=False)`). `tests/test_partner_waterfall.py`.
- **Live sync, throughput and deliverability** (operator 2026-11-18; `tests/test_live_sync_1118.py`):
  - **Lanes** (`cloud_desk._work`): Lane 1 = held `not_before` notes, the inbox, then `firm_outbox.notify_priced` and
    `send_due(replies_only=True)` (partners' memos and other thread answers); Lane 2 = listing facts, the live re-value
    trickle and new valuations (`_lane2_supply`), then the opener drip and cold partner notes. Run log `price_memos`,
    `thread_replies_sent`, `bounce7_openers` / `bounce7_partners` ("bounced/sent", 7 days, kept apart).
  - **Held notes** (`run_scheduled`): each due item is applied on its own and leaves the queue only when it went
    through; a failed one stays (`scheduled_failed`, up to 3 tries); `_already_written` still drops a resend.
  - **Harvest**: a ZIP counts as done only after its commit (`done_zips` after the checkpoint, discarded on a lock).
  - **Trickle** (`offer_math.trickle`): 25 a run, 90 s, 500 a day; never a house under contract / pending / off the
    market; fixers first, then the longest on the market.
  - **Same-agent gap**: 72 hours, 48 (`agent_cold_gap_short_hours`) while the deck holds fewer than `short_deck_cards`
    (80) cards.
  - **Comps**: a house built in 1995 or earlier is never comped off a 2005+ build (`comps.OLD_ERA_SUBJECT` /
    `MODERN_COMP`); listing $/sqft never scales the subject past 1.2x the comps' median living area (`SQFT_SCALE_CAP`); a
    55+ / adult / senior / Four Seasons community (`comps.AGE_RESTRICTED`, or the property flag) is flagged
    `age_restricted_55_plus` and gets no final number until it's priced off 55+ sales (`offer_math.age_restricted`).
  - **Deliverability shield** (`cold_guard.risky_address`, cold only: openers, nudges, partner / buyer notes, B2B):
    *.leadrouter.com, cendant.*, *.rr.com, optonline.net, earthlink.net, role inboxes (info@ / office@ / admin@ /
    support@ / leads@ / noreply@) and numeric-hash addresses get no cold e-mail; a Gmail "Delivery Status Notification
    (Delay)" records the address (`delivery_delayed`) and no cold follow-up goes to it for 14 days.
  - **Note items**: a lead item's `dwellings` (1-4), `lot_size` (acres), `year_built`, `age_restricted`, `hoa_monthly`
    (with the other facts, then the live re-value); `{"clear_pof": "<street>"}` drops `needs_pof_priority` and skips its
    queued partner notes; `{"notify_on_price": {"street" | "lead", "emails"}}` gives those agreed partners a one-house
    memo once our number is in writing (`firm_outbox.watch_price` / `notify_priced`); a firm_target's
    `data.memo_sent` (the operator sent the numbers by hand) means no automatic second memo (`queue_memo`).
- **LOIs and the partner buyout agreement** (operator 2026-11-18, `engine/contracts.py`, `tests/test_contracts_1118.py`):
  - **One page**: Times 9.5 / 11 body with no inherited spacing, 9 / 10 cells with 2 / 4 pt padding, 16 / 18 and 12 / 14
    headings, 0.65 / 0.50 / 0.65 inch margins, 10 pt before each signature, footer at 0.5 inch; NJ / NY / PA LOIs with
    two-line To / Re and the seller's-net row stay on one page. The signature line uses real non-breaking spaces (no
    literal "&nbsp;").
  - **Principal wording** (replaces "and/or assigns" on the LOI; the PSA / assignment documents are unchanged):
    "From: <operator> (or designated purchasing entity, "Buyer")", signed "<operator>, Principal"; NJ / NY disclosure
    `contracts.principal_disclosure` (a principal taking title directly or through a designated purchasing or JV entity
    named before attorney review ends / upon formal contract execution; price and terms unchanged). PA keeps the direct
    purchase, one deed, no assignment for a fee. **A short sale** (`is_short_sale`: verdict SHORT_SALE* or "short sale"
    in the listing) names the buyer with no designation clause and says any transfer or payment will be disclosed to the
    lender as its approval requires: an arm's-length affidavit must be true, nothing is kept from the lender (the
    operator had asked to strip the language to "pass" lender review; declined).
  - **Deposit** `deposit_for`: $2,500 under $250K, $5,000 to $600K, $10,000 above (override wins); NJ "paid after
    attorney review ends", NY "on signing the formal contract of sale following the inspection period", PA refundable
    during due diligence. **Possession** `possession_line`: "Vacant at closing (as-is; Seller may leave unwanted personal
    items behind with no cleanout required)" or "Subject to existing tenancy (rent current and full tenant security
    deposit plus prorated rent transferred/credited to Buyer at closing)" (`keeps_tenant`: explicit, else multi-unit /
    tenant-occupied unless vacant or `delivered_vacant`).
  - **Stage-5 JV buyout agreement** (`build_partner_buyout_agreement` / `generate_partner_buyout_agreement_pdf`, one page,
    deals/partners/, draft watermark): co-principal JV with a closing-table buyout of the operator's interest for a fixed
    fee; irrevocable settlement-statement line item wired to the operator; zero deposit / closing liability for the
    operator; walkthrough + review exit; 12-month non-circumvention with liquidated damages. NJ / NY only:
    Pennsylvania is refused (Act 52 of 2024: a fee for an equitable interest is licensed activity); the all-in price must
    equal contract + fee.
  - **Note items**: a lead's `comps` (address, sold_price, sold_date, sqft, distance_mi) and `arv` (the operator's
    working ARV, used by every re-price: `underwriter.reprice`, `raw_json.operator_arv`) and `delivered_vacant`;
    `notify_on_price` takes `"remove": true`. Partner notes match counties within the partner's `data.state`
    (`pb.pick(state=)`, `auto_spec` passes the house's state). A paused drip logs `paused:bounces` / `paused:gmail_block`.
- **Seller copy and the reply reader, 2026-11-18** (operator Prompt 3; `tests/test_seller_copy_1118.py`):
  - **Follow-ups build a fresh sign-off** (`autopilot._fresh_tail`): Day-3 / Day-7 nudges and priced follow-ups never copy
    the first e-mail's tail (it had carried "--- Details ---", "and/or assigns" and the phone into 14 Example St and 14 Example Ln); the signature is rebuilt (no phone in an email-first week) with the CAN-SPAM postal address and opt-out.
    A priced follow-up names one figure ("around $X": the written offer rounded up to $1K, never above the final).
  - **No "--- Details ---" header** on a no-price note (the postal / opt-out lines stay on cold mail);
    `human_copy.investor_disclosure` is "a principal ... me or a designated purchasing entity (which may include my
    investment partner), named before attorney review ends" (no "and/or assigns"; the LOI keeps its principal clause).
  - **Seller-email guard** (`human_copy.seller_guard`, applied in `agent_outreach.deliver` to every listing-agent e-mail):
    a money range becomes one figure ("$465,000-$475,000" -> "around $470,000", the midpoint to $5K) and "assign /
    assignee / assignment" becomes "me or my investment partner" / "designated purchasing entity" / "attorney-review
    rider" / "not transferable".
  - **Two-sentence priced Touch 2** to an agent who wrote back (with `outreach.net_to_seller`): thanks + "My offer is $X
    cash, as-is, and the 1-page written offer is attached"; the net-to-seller line under the signature makes the
    unrepresented / no-credits / no-contingency point once (`gmail_autopilot._says_net_to_seller` skips the footer line
    when a typed reply already says it). Offers state the exact number, never "$A to $B".
  - **Dual agency** (`agent_outreach.DUAL_AGENT_LINE`, intent OFFERS_REP: "so I could be your buyer's agent"): "welcome
    to act as a disclosed dual agent for this specific property ... paid solely by the Seller under your listing
    agreement, with $0 brokerage fee owed by the Buyer"; the same line is the terms line of every cold offer.
  - **A no to our written offer** (REJECT incl. "will not be accepting your offer", `lead.offer_amount` on record, no
    counter / contract / backup / question): once per lead, kind `counter_inquiry`, never a fact question (14 Example Pond
    Rd had got "confirm the bedrooms, baths and square footage?"): "Is there a counter number ... or are they holding near
    asking? If we're too far apart right now, I'll leave my $X cash offer on the table ..." (21-day check-in; drafted, not
    parked; `negotiation.counter_inquiry`, pinned off in conftest for the old fixtures). Later noes park as before.
  - **Seller floor above our reach** (Rule 4 payoff floor, or firm at the ask, nothing in writing yet): the one 3-line
    ballpark (`ballpark_numbers` now also on a reach-only skip) instead of a no-number polite close; once per lead.
  - **Buyer / deposit questions** (intent DEPOSIT_Q, `reply_negotiator.deposit_line`): "The buyer is <operator name>,
    <postal address> (or my designated purchasing entity ...), and the deposit is $2,500 / $5,000 / $10,000
    (`contracts.deposit_for`), paid after attorney review"; also inside a walkthrough-logistics answer.
  - **Greetings**: `human_copy.first_name` reads team / office names ("The Smith Group" -> "Hi Smith Group Team,", a bare
    "The" -> "Hi there,"); `gmail_autopilot.writer_contact` greets by the name the agent signs with ("Thanks,\nKathy"
    for the roster's Kathleen: `Mail.signed`, `_same_person` nickname check, never a different person);
    `human_copy.street` drops a trailing period (no "Rd..").
  - **Quoted history never reaches the classifier**: `gmail_autopilot.strip_quoted` also cuts at an "On ... wrote:" /
    "-----Original Message-----" / "From: ... Sent:" in the middle of a line; `reply_negotiator.strip_history` at the top
    of `analyze`.
  - **Courtesy closes** (`reply_negotiator.courtesy_close`, intents ACK_WAIT + COURTESY_CLOSE): "I will definitely contact
    you should anything change(s)", "Please check back", "keep in touch", "best of luck with your search" (short, no
    question / number / "not interested" / hard-pass words): no e-mail, no [njw-hold], no ack_waits entry; check back in
    12 days after a contract / backup conversation (`negotiation.courtesy_backup_days`), else 21 (`courtesy_gap_days`).
    "We will forward to the seller" / "forwarding to the seller" is a quiet wait followed up on the 4th business day.
  - **Tabled deals** (sealed-note lead item `{"tabled": "<reason>", "seller_floor": N}`, `deal_locks.mark_tabled` /
    `tabled`): the floor goes on the lead (`last_counter_amount`), and no automatic partner note, daily sweep or waterfall
    memo picks the deal (`partner_blast.auto_run`, `firm_outbox._closed_deal`). Run log `tabled_marked`.
- **Partner disposition engine, 2026-11-18** (operator Prompt 4; `tests/test_partner_disposition_1118.py`):
  - **Confidentiality shield** (`firm_outbox.waterfall_memo`): no seller-side contract price, no itemized fee; the status
    says "our cash offer is in with the listing agent" (or "negotiating ...; nothing is in writing yet") and one line
    reads "Target All-In Buyer Acquisition Price: $X cash, as-is (inclusive of co-principal JV release at closing, 100% of
    renovation and resale profit to Buyer)". The memo opens with `firm_outbox.CO_PRINCIPAL` (unrepresented principal;
    the partner or their client takes 100% of the deal at closing at that price) and ends "you (or your client) take it
    at the Target All-In Acquisition Price shown" (never "assign").
  - **Buyout fee tiers** (`offer_math.buyout_fee`, used by `partner_blast.deal_economics` when
    `partner_auto.dynamic_fee`): pre-fee profit under $90K -> $10K, to $130K -> $15K, to $175K -> $20K, above -> $25K,
    one $5K step down at a time (min $10K) while the buyer's ROI would be under 18%; a fee already quoted stays
    (sealed-note lead item `{"locked_fee": N}`, `deal_locks.locked_fee`). The seller-side `offer_math.fees()` is unchanged.
  - **Economics gate** (`partner_blast.qualifies`, `partner_auto.economics_gate` / `min_profit` 45000 / `min_roi` 0.15):
    no teaser, automatic partner note, waterfall memo, price memo or corridor memo on a deal under $45K / 15%, with blank
    economics, tabled, or one we stepped back from (`auto_spec` returns None; `warm_deals` filters).
  - **Teaser copy**: "Would you (or a cash-buyer client you represent) want the full underwriting breakdown to take this
    down as-is with 100% of the renovation and resale upside?" (no "profit split").
  - **Agreement matcher** (`firm_outbox._AGREE`) also reads a standalone "Agreed", "Yes I agree", "Ok agreed." (a question
    may follow) and "I will not contact either party"; "I agree the price is high" is not one.
  - **One e-mail per partner thread per run** (`send_due` `threads_done`); `answer_reply` puts its text at the top of a
    memo still queued for that reply instead of a second e-mail.
  - **Corridors** (`firm_outbox.CORRIDORS` / `corridor`): North NJ, Central / Shore NJ, South NJ, Lower Hudson NY, Long
    Island NY, Eastern PA. `warm_deals` ranks the partner's county, then corridor, then newest.
    `dispatch_corridor_memos` (Lane 1, every desk run): each agreed partner gets a one-house memo for a qualifying deal
    in their corridor priced after `research_firm.dispatch_since`, never one already pitched (`data_json.pitched_leads`,
    sent memo keys), off-market-only partners only on a house under contract; one per partner per run, 5 a run.
  - **Comps in memos** (`_top_comps`): title-cased streets, distance ("0.35 mi") instead of the date, and no comp under
    70% of the top comp's $/sqft.
  - **Stage-6 bridge** (`firm_outbox.deal_match`): a signed partner who wants to walk / fund / sends proof of funds on a
    pitched NJ / NY house -> reply intent `partner_deal_match`, the 1-page JV buyout agreement
    (`contracts.generate_partner_buyout_agreement_pdf`) held in their thread (key `jvdoc:<message>`, not expired), and an
    "[njw-hold] JV agreement ready" e-mail to the operator with the PDF (`send_match_alerts`, run log `jv_alerts`). The
    sealed note `{"release_held": <id>}` sends it.
  - **Thread guard** (`firm_outbox.thread_recipient_ok` in `send_due`; `agent_outreach.deliver`): a thread answer goes only
    to the person who wrote that message or one we wrote to in it; a partner memo never lands in a listing agent's
    thread and an agent e-mail never in a partner's.
  - **Note items**: `{"purge_outbox": ["14 Example", "$1,000,000"]}` skips every unsent row naming them (run log
    `outbox_purged`); `{"manual_sent": [{"email", "kind", "at"}]}` records an e-mail the operator sent by hand (a sent
    row, the target CONTACTED, its queued first touches skipped).
- **Final polish, 2026-11-18** (`tests/test_final_polish_1118.py`): `human_copy.handle_like` drops a display name that is
  really the address ("agent-handle <agent-handle@gmail.com>": the local part, a brokerage word, or one
  token over 12 letters) so `writer_contact` greets by the stored first name; a proof-of-funds ask on a lead with a
  written offer gets "Proof of funds comes with the signed contract ...; the $X cash offer stands as written", never a
  facts question; `partner_blast.queue` refuses a note blast whose `lead_id` is tabled or under the $45K / 15% gate;
  `firm_outbox.send_due` runs `rewrite_queued` first, and COPY_FIXES turn the old "co-buy with me ... profit split" ask
  into the new 100%-of-the-upside question. **Never dispatch a second desk note while one is pending**: desk.yml's
  concurrency group keeps only the newest pending run, so the older note is cancelled (2026-11-18: the Prompt 3 note
  was lost that way and re-sent with the next one).
- **Outbox guards and per-partner fees, 2026-11-18 sprint** (`tests/test_send_due_guards_1118.py`):
  `firm_outbox.send_due` re-checks every row that isn't an answer in someone's thread with `cold_guard.risky_address`
  (now also sales@ / contact@ / hello@ / inquiries@ and the retired Coldwell Banker domains @coldwellbankermoves.com /
  @cbmoves.com) and skips it (reason `role_or_dead: ...`), so a pre-queued row never drains (3:02 PM: one went to
  sales@newagainhouses.com). A retired domain is never rewritten to a guessed address (2026-11-18: the bounced
  coldwellbankermoves agent now lists another brokerage): find the agent's current e-mail. "I am going to pass" / "I'll
  pass" is a firm-reply no. A `manual_sent` note item marks the target `human_thread` and `handle_reply` sends nothing
  automatic to it (Partner C got the memo on top of the operator's own breakdown; Partner A the agreement request
  after he passed). `{"partner_fees": {"default": N, "locked": {email: fee}}}` on a lead item: partners already quoted
  keep their fee, new partners see the default (`deal_locks.locked_fee(session, lead, email)`, used by
  `partner_blast.deal_economics(lead, partner_email)` and the waterfall memo).
- **Buyer-price ladder** (operator 2026-11-18, `partner_blast.buyer_tiers`, `offer_math.stretch_fee`): per deal, what a partner
  already quoted pays (`partner_fees.locked[email]`), the default for a new partner (`partner_fees.default`, else the
  `buyout_fee` profit tier) and the stretch for a deal competing buyers bid up: the highest $5K step above the default, up to
  $25K, at which the end buyer still clears 15% ROI and $45K (else the default; never below the buyer's floor), each with the
  buyer's profit and ROI (the $10K / $20K / $25K fee tiers; per-deal prices are in the desk, not here). A sealed-note lead item `{"partner_fees": {"stretch_for": [emails]}}` quotes those partners the
  validated stretch (an error, nothing saved, when no step clears the floor). `cold_guard.risky_address` also treats
  clientservices@ / customerservice@ / clientcare@ / marketing@ / operations@ as role inboxes (a cold note went to
  clientservices@foxroach.com at 4:26 PM). A bounce DSN is recorded by the next desk run's inbox check
  (`agent_outreach.record_bounce` -> swarm_state `bounced_emails`; `firm_outbox.stop_reason` and `deliver` refuse it), so a
  dead address needs no sealed note.
- **Passed partners, dead addresses and unconfirmed listings, 2026-11-18** (`tests/test_passed_and_status_1118.py`):
  - **A pass is per deal** (`firm_outbox.passed(session, target, lead_id)`, operator 2026-11-18: passing on 14 Example Ave must
    not erase the contact for the next house): `data_json.passed_leads` {lead id: date}, a `passed_<street number>` flag
    (`passed_1102`), or, for the houses pitched to them before it, a stored reply of theirs that reads as a pass ("I am going
    to pass", "I'll pass, thanks"; "I'll pass this along" is NOT one). A partner-thread "not interested" now records the houses
    pitched to that partner (`pitched_lead_ids`: `data_json.pitched_leads`, which every memo writes, `pitched_<street>` flags,
    sent memo rows) as passed and leaves the stage REPLIED, not LOST. Blanket (every deal): `data_json.passed` truthy or
    `disposition` = pass; a firm_target data `{"passed": 0}` / `{"passed_1102": ""}` clears. Enforced by `warm_deals` (no
    memo / corridor / price memo for that deal), `stop_reason(..., lead_id)` on every outbox row and `enqueue` (the operator's
    own `reply:` answers are stopped only by a flag or LOST), and `partner_blast.blocked(..., lead_id)` (`auto-<lead>` /
    `pof-<lead>` / `sweep-<lead>` blast keys; `auto_spec` carries `lead_id`). The corridor dispatch also skips a
    `human_thread` target the operator handles by hand. (2026-11-18 7:34 PM: a corridor memo went to Partner A 32 minutes
    after his pass; a stored flag had been written but nothing read it.)
  - **Human-only deals keep their walkthrough**: `{"walkthrough": {"when", "with", "confirmed"}}` on a lead item
    (`deal_locks.walkthrough`: 14 Example Ave, Thu 11/19 2:00 PM with Agent B, confirmed by her 11/18 4:22 PM) is shown in
    `[njw-brief]` with "Human-only"; a human-only deal is skipped by `pick_cards` (batch, drip, Day-3 / Day-7 nudges) and
    refused by `enqueue` (stream notes such as s8 fallout), `auto_approve` and Touch 2.
  - **Dead address** (`{"dead_email": [..]}` note item, or the DSN read by the next inbox check): `record_bounce`, and its
    queued rows are skipped. **Unconfirmed listing** (`{"status_check": {"status": "pending", "since": "2026-11-14"}}`,
    `false` clears; `deal_locks.status_check`): no partner memo / teaser / sweep, no cold e-mail (`deliver`), no live
    re-value (`offer_math.trickle`) until the operator confirms it is live; answers to an agent who wrote back still go.
- **JV agreement fee, AOL, soft-dead addresses and the closing team, 2026-11-18** (`tests/test_jv_fee_and_aol_1118.py`): the held
  Stage-6 JV agreement (`firm_outbox.deal_match`) prices with `deal_economics(lead, <the replying partner's e-mail>)`, so a
  partner locked at $10,000 gets that fee and a new buyer the deal's default fee. `@aol.com`
  is a cold-mail-blocked domain (`cold_guard.RISKY_DOMAIN`: no opener, nudge, partner note or B2B pitch; a reply from an
  AOL address is still answered). `{"dead_email": [...], "soft": true}` keeps a DNS / server-failure address (4.4.x) off every
  list without counting toward the cold-mail pause. `docs/nj_closing_team.md` holds the operator's attorney / title list for
  attorney review, LLC-nominee riders, JV disbursements and double closes: **operator-supplied, not verified** (no source
  URLs), so it is not in `config/nj_closing_partners.yaml`. Builders / contractors imported from the operator's lists are kind
  `builder_developer` (stream s13, never in a partner blast: they aren't cash buyers or investor agents), flippers and
  investor-friendly agents kind `flipper` / `investor_agent` (stream s1).
- **Builders on heavy-rehab / high-ARV deals, 2026-11-18** (`tests/test_builders_and_jv_tiers_1118.py`): a `builder_developer` target
  with `data_json.partner_ok` (set by a note for the researched ones) is picked by `partner_blast.pick` for a deal at ARV >=
  `partner_auto.builder_min_arv` ($600,000) or rehab >= `builder_min_rehab` ($120,000) (`partner_blast.builder_deal`), in the
  deal's county or sub-market corridor, as a buyer-audience note priced like everyone's (the deal's default fee: 14 Example Ave
  deal's default). Never about a cosmetic deal, never past the cold / passed / dead / human-only gates. A target flagged
  `do_not_cold_email` (the six stale 2017 HomeBridge 203k contractors) gets nothing the operator didn't write by hand
  (`firm_outbox.stop_reason`). `contracts.principal_name` signs with the fuller of the operator's name and company ("Maharsh" /
  "Maharsh Khatri" -> "Maharsh Khatri"): the LOIs and JV agreement had printed just "Maharsh". The 1102 JV agreement is
  tested exact and complete at the $10,000, $20,000 and $25,000 tiers.
- **Public repository, no negotiating numbers** (2026-11-18): files under `docs/` and `config/` are public; they carry listing facts
  and business contacts only, never our ARV, rehab, maximum offer, fee or any seller-side ceiling (those live in the desk
  database and the operator's chat). `docs/hot_acquisition_queue_1118.md` follows that. The desk cannot create a lead from a
  note (`ApprovalError`: no lead matched the street, `[njw-brief]` never arrives); leads come from the listing harvest and the
  parcel lookup. `builder_deal` tolerates partial economics (CI failure on 3054b7d: a test's stub had no `arv`).
- **Director sprint 1, 2026-11-18** (`tests/test_contact_guard_1118.py`, `test_gv_bridge_1118.py`, `test_lead_seed_1118.py`,
  `test_sms_launchpad_1118.py`, `test_pii_and_spread_guard.py`):
  - **`contact_guard.can_contact(session, contact, lead, channel, now_et, is_reply, human=)`** is the one gate for automated
    contact (firm outbox `send_due`, partner blasts, `agent_outreach.deliver`, the drip, `gv_bridge`). It folds in dead
    addresses (bounced, or a quarantined domain), a pass on this deal or on everything, `do_not_cold_email`, a hand-handled
    thread (`human_thread` / `hand_handled`), a human-only deal, the buyer stage preference and quiet hours; it returns a
    `Decision` (`ok`, `reason`, `retry_at`). **Quiet hours** (`contact_guard.quiet_window` 8:30 AM - 6:30 PM Eastern, 9:00 -
    5:00 for `daytime_only`; hours only, `weekdays_only` false because agents work weekends): cold e-mail, nudges and every
    text wait for 8:35 AM (`send_due` leaves the row queued; the drip logs `quiet_hours`); an e-mail ANSWER to someone who
    wrote to us keeps the 8 AM - 8 PM send hours. **`buyer_stage_pref`**: `pre_contract_pof_partner` (default) hears about a
    deal once we have an offer on it; `signed_contract_only` only once the lead is UNDER_CONTRACT / ASSIGNED
    (`warm_deals`, `partner_blast.pick`; the memo then says "It's under contract now"). **Live DNS**: `domain_dead` runs
    `cold_guard.dead_domain` (MX, then A / AAAA; "can't tell" never blocks) before a cold e-mail and quarantines a dead
    domain in swarm_state `dead_domains` (no Gmail bounce); a note's `{"dead_email": [...], "quarantine_domain": true}` does
    the same by hand. The operator's own sends (`human=True`) skip hours / holds, never a dead address or a flagged pass.
  - **`gv_bridge`** (Gmail <-> Google Voice): a text arrives as e-mail from `<mine>.<theirs>.<token>@txt.voice.google.com`;
    replying to that address sends an SMS (the token's case is kept). `sync_gv_inbox` (desk Lane 1, `gv_bridge.run_sync`,
    run log `gv_seen` / `gv_matched` / `gv_prefs` / `gv_handled`) reads relay mail headers-first and downloads a body only
    for a number that is one of our buyers or agents, stores `gv_reply_address` / `gv_thread_id` / a short log on the
    contact, and runs the SAME state machine as an e-mail (`firm_outbox.handle_reply`: agreement, per-deal pass, opt-out)
    plus `daytime_only`, `buyer_stage_pref = signed_contract_only` and walkthrough confirmations. `queue_or_send_gv_reply`
    answers only someone who texted us, through `can_contact(channel="sms")`, plain text <= 480 characters; `gv_bridge.
    auto_send` is **false** (the reply is e-mailed to the operator as "[njw-sms] draft" with the one-click Voice link; on a
    human-only deal it is a `[njw-hold]` card). The desk never starts a text (TCPA): a first touch is
    `scripts/sms_launchpad.py` (local `output/sms_launchpad.html`, git-ignored, Copy Text + Open Google Voice, the buyer's own
    fee tier and the MLS number, never the seller price or a street before the agreement).
  - **`upsert_lead`** (sealed-note item `{"upsert_lead": {...}}`, `engine/lead_seed.py`): creates or updates a scouted house
    (NJGIN parcel when found, else a listing-only property), its ACTIVE_LISTING signal, listing agent, `mls_number`,
    `arv` / `est_rehab` (the operator's working numbers: `Property.raw_json["operator_arv"]` / `["operator_rehab"]`, used by
    `underwriter.reprice`), `max_seller_offer` (brief only), `risk_flags`, `human_only` (forced by `skip_direct_offer`). It
    runs before the other items so later ones can find the street. **Note runner status**: `apply_items` returns
    `item_status` = `["<index>:<action>:ok" | "<index>:<action>:err=<Class>/<code>"]` (codes `no_lead_match`, `ambiguous`,
    `no_parcel`, `bad_value`, `other`); never a street, name or e-mail because the run log is public: the index maps to the
    note file.
  - **Note runs can still cancel each other, by GitHub's design**: desk.yml's group `deal-desk` (`cancel-in-progress: false`)
    runs one job and holds ONE waiting run; a newer waiting run replaces the older. The group cannot be split (the runs share
    one database in the Actions cache), so the fix is procedural and enforced by `scripts/dispatch_note.py`, which refuses
    while any desk run is pending / queued.
  - **Tests are isolated from the laptop** (`tests/conftest.py` points `WHOLESALING_LOCAL_SETTINGS` / `WHOLESALING_ENV_FILE` at
    paths that never exist, before `core.config` loads): `settings.local.yaml` no longer fails six tests locally.
    `test_pii_and_spread_guard.py` fails if a tracked `docs/*.md` or `CLAUDE.md` carries a buyer fee ladder (two exact prices
    on a "locked / default / stretch / tier" line) or a maximum-offer / walk-away / seller-floor figure.
  - **Revenue sprint, 2026-11-18** (`tests/test_sms_launchpad_1118.py`, `test_lead_seed_1118.py`):
    - **Launchpad sections**: `scripts/sms_launchpad.py` page = Section 1 (buyers / builders for the deals that have a confirmed
      walkthrough, else every deal with an offer; `priority` phones first in the order given; the walkthrough day and time in the
      text; a buyer who agreed not to go around us and was pitched that house gets a check-in instead of the teaser) and Section 2
      (the listing agents of the houses scouted by hand, `primary_source == "operator"`, availability text with no price, an
      `agents_window` label). The sealed-note item `{"launchpad": {"priority": [...], "agents_window": "9:15-10:00 AM", "limit"}}`
      builds it on the desk and mails it to the operator's own inbox as "[njw-launchpad] <date>" (it holds phone numbers; the run log
      has `launchpad_rows` only). Nothing in it is ever sent by the desk.
    - **`cloud_desk.public_line`**: `manage.py cloud --run` prints scalar counts plus `item_status` (index / action / ok-or-error
      code), never a street, name or e-mail.
    - **Blank-buyer JV agreement**: `build_partner_buyout_agreement` with no buyer prints a fill-in line for the buyer / LLC, so
      the agreement can be pre-generated for the next partner to say yes (NJ / NY only). `upsert_lead` also takes `sqft`.
    - `docs/nj_closing_team.md` lists five transactional funders and five HUD NAID brokers as operator-supplied and unverified
      (no source URL on file; verification starting points only, no deal numbers).
- **Director mega-sprint, 2026-11-19** (`tests/test_throughput_1119.py`, `test_sender_pool_1119.py`, `test_virtual_mode_copy.py`,
  `test_state_rules_1119.py`, `test_ingest_scout_batch.py`, `test_harvest_nj_civilview.py`, `test_pipeline_health_audit.py`,
  `test_dispatch_note_1119.py`):
  - **A note run can be cancelled by the desk's own hand-off** (2026-11-19 12:07 AM, note12: the note run and the chain's next
    run were created 2 s apart and the newer replaced the older, so the note never ran and nothing said so). desk.yml's run
    title is now "Deal desk (<task>)"; `dispatch()` in desk.yml settles 6 s and looks for a queued run again before it
    dispatches; `scripts/dispatch_note.py` watches for its own run for `--verify-seconds` (60) and dispatches again (3 tries)
    when that run was cancelled (`note_outcome`).
  - **Throughput** (`engine/throughput.py`): internal self-mails (`[njw-...]` subjects, mail to the operator's own address) are
    never counted against any cap, pace, clock or limit (`is_external_send`, `external_interaction_rows`,
    `firm_external_clause`); a skipped row or card never takes a send slot (`drip_openers` prechecks and backfills from the
    next clean card in the same run; `send_due` carries on); skips are counted by short code only (swarm_state `skip_counts`,
    never an address). Pacing spreads the daily caps over the 8:30 AM-6:30 PM cold window, the cold clock is scaled so 110 fit,
    the cold limit / Gmail ceiling / follow-ups per run rise with `throughput.enabled`, and a desk run keeps draining cold mail
    whenever the clock opens (up to 720 s, after the inbox, replies and supply lanes; `COLD_DRAIN=off` turns it off). The
    2026-11-18 loss (about 55 external e-mails, none cold before ~1:40 PM, then ~6 an hour) came from a morning cold-mail pause
    that left partner notes out of its denominator, one cold e-mail per ~19-minute run, a head-of-line card that was refused
    and picked again every run, and pacing over 12 hours while cold mail stops after 10. A plain Gmail 5.7.1 bounce now
    pauses cold mail 7 days (it never did before). `throughput_report` / `render_lines` (counts and codes only) are appended to
    the "[njw-brief]" and "[njw-launchpad]" mail bodies and the run log.
  - **Sender pool** (`engine/sender_pool.py`, `config/sender_accounts.yaml`): with ONE mailbox nothing changes. With more, cold
    sends rotate round-robin over enabled, untripped mailboxes under their own daily cap; a pool mailbox sends with
    `Reply-To:` the primary (the one inbox the desk reads); a thread's replies and nudges leave from the mailbox that started it;
    a mailbox trips at a 7-day hard-bounce rate of 2.0% or more with 20+ sends (recovers under 1.5%) or on a Gmail block code
    (only that mailbox), a refused pool sign-in trips it 24 h and the e-mail goes once from the next one. Passwords come only
    from env vars named in the YAML. `record_bounce` is fed by the inbox check's DSN handler. Operator tasks the code cannot do:
    SPF / DKIM / DMARC per Workspace domain, two weeks of warm-up per new mailbox, a Gmail filter forwarding each pool
    mailbox's mailer-daemon mail to the primary.
  - **100% virtual walkthroughs** (`human_copy.WALKER`, `VERIFIED_WALKER`, `VIDEO_WALK`, `buyer_walk_line`, `agent_showing_line`,
    `ATTENDANCE_RE`, also in `hc.lint`): no copy says the operator walks, visits or attends a property. Agents hear "my local
    partner investor or a third-party field inspector will walk the property" or "a quick 5-minute FaceTime / video walkthrough"
    (a partner is named only when `jv_partner_vault.best_partner` has a verified, willing-to-walk one; WeGoLook only as
    "a third-party field inspection (a service like WeGoLook) arranged for this deal"); buyers hear "Our walkthrough window is
    confirmed for <day and time>. Let me know if you or your contractor can walk it on-site during that slot."
    `tests/virtual_mode_allowlist.txt` lists the reviewed source lines that may keep a banned-looking phrase.
  - **Multi-state engine** (`config/state_profiles.yaml`, `engine/state_rules.py`): sellable states NJ, NY, PA, FL, TX, GA, OH,
    IN (close days, attorney review, resale percent as a fraction of the sale for ALL seller costs, contract type, assignable,
    double-close default, sources, `verify:` notes); `blocked_regulatory` IL, OK, SC are refused by `check_state`,
    `verify_deal`, LOI / PSA generation and the partner picker. `verify_deal(deal)` re-computes buyer ROI (>= 18%), profit
    (>= $45K) and the operator spread (>= $20K) from first principles and gives `buyer_max`. `offer_math.velocity_score` /
    `partner_blast.velocity_rank` only RE-ORDER candidates (fast-close states, vacant, big spread, days on market, low flood) and
    never admit a deal that fails a gate. NJ / NY / PA prices are unchanged (parity tests). The operator's numbers are kept where
    research disagrees (Oklahoma regulates rather than bans wholesaling; Florida's 6.0% resale is likely low) and each
    discrepancy is in the YAML's `verify` notes: check Georgia SB 485, Ohio R.C. 5301.95 and the Texas equitable-interest
    wording with an attorney before any outreach there.
  - **Scout batches** (`scripts/ingest_scout_batch.py`): reads `data/overnight_drops/*.json` (git-ignored) in the deals and
    buyers schemas, re-verifies every deal with `state_rules.verify_deal`, screens every e-mail (role inbox, AOL, retired
    domains, bounced, live DNS), writes `note_overnight.json` (buyers' `firm_target` items, then the deals' `upsert_lead` items,
    human-only by default) and an audit report with reasons and no contact details. A real US state with no profile (NC, VA ...) is
    reported as HAND-HANDLED (never in the note); a deal that fails only on our fee / spread floor ($20,000 unless the operator
    passes `--min-spread`) is listed as `fee_below_floor` with its numbers.
  - **CivilView harvester** (`scripts/harvest_nj_civilview.py`): active residential sheriff sales per county id to
    `data/overnight_drops/nj_civilview_leads.csv` (no defendant names; plaintiff by lender / association label). Only 17 NJ
    counties are on CivilView (verified 2026-11-18; Monmouth 8, Middlesex 73); Mercer, Somerset, Sussex and Warren are not.
    robots.txt, one request per second, stop at the first refusal.
  - **Pipeline health audit** (`python scripts/pipeline_health_audit.py [--json]`): daily-cap reachability, can_contact coverage of
    every send entrypoint (an unmapped send site fails), no seller price in buyer copy, no attendance wording, blocked-state
    refusal, JV PDF fee accuracy, public-doc leak guard, sender-pool no-op, self-mail exclusion. `agent_outreach.deliver` now calls
    `contact_guard.can_contact` for cold first touches (the listing-agent path had hand-rolled gates only); `pick_cards` remains a
    named WARN (it selects, `deliver` gates).
  - Operational: the Mac's disk was at 100% on 2026-11-19 (agents' tools failed with ENOSPC); keep several GB free.
- **P0/P1 patch sprint, 2026-11-19** (`tests/test_p0_gates_1119.py`, `test_p0_sends_1119.py`, `test_state_copy_1119.py`,
  `test_fee_waterfall_1119.py`, `test_sheriff_tiering_1119.py`):
  - **Fee waterfall** (`state_rules.verify_deal`, `offer_math.buyout_fee`): the highest of $25K / $20K / $15K / $10K / $5K at which
    the end buyer still clears ROI >= 18% and the ARV-scaled profit floor ($20K under $200K ARV, $25K to $300K, $35K to $500K,
    $45K above; `config/state_profiles.yaml` `deal_floors`); a deal's stated fee is the ceiling; `fee_below_floor` only when even
    $5K fails; `--min-spread` defaults to 5000. quant_pricing's live NJ buyer_max floors are unchanged. A deal with thin ARV
    evidence becomes `PASS_CASH_SPEC`: human-only, `cash_buyer_only`, never auto-offered. Every out-of-state deal the ingester
    accepts is human-only, whatever the batch says. NC is a supported state (0.2% excise tax, attorney closing, `market_contract_only`,
    `outreach_cleared: false`). `operator_max_offer` is a hard ceiling in `offer_math.firm_offer` and the negotiator.
  - **Gates**: no marketing for a fee where assignment is refused (PA): partner picks / blasts / notes, `deal_sheet` and `jv`
    documents, launchpad texts; the LOI possession wording follows the price it carries (vacant price = "Vacant at closing";
    tenant-in-place price = the tenancy wording); "Agreed, the price is a bit high" no longer unlocks addresses; a human-only
    address never gets a cold opener on another house (deliver, pick_cards, the drip cache); a send is committed the moment SMTP
    accepts it (`agent_outreach.persist_sent`, a send ledger in swarm_state, `reconcile_sent_ledger`), and a note item whose
    e-mail already went out is never retried; the cold drain sends only cold rows (`send_due(cold_only=True)`) with the clock's
    random gap; seller copy follows the house's state (no NJ attorney-review wording in FL / TX / GA / OH / IN / NC);
    `seller_guard` leaves statutory disclosures alone; `upsert_lead` never matches across states or ZIPs and prices a house from
    the operator's ARV / rehab; desk.yml passes SMTP_APP_PASSWORD and DESK_KEY only to the steps that run the desk.
  - **Sealed notes** over 12,000 bytes are zlib-compressed (`Z1` prefix) so a big note fits GitHub's 65,535-character input.
  - **Sheriff sales** (`agents/scrapers/sheriff_sale_agent.py`, `engine/sheriff_digest.py`): equalized-value equity tiers (A >= $150K,
    B >= $75K), partial-payoff guard (payoff < 25% of equalized value = tier C), condo / townhouse unit guard, FRFPA queue split
    (presumed exempt vs letters only), adjournments left, and the internal "[njw-sheriff]" digest (counts only in the run log).
  - The public-repo guard now scans code, config and docs for live streets, names and figures; CLAUDE.md and docs use invented ones.
- **Sprint 2 patch, 2026-11-19** (`tests/test_burst_and_crossaddr_1119.py`, `test_statutory_disclosures_1119.py`):
  - **Burst holds**: `deal_locks.send_alerts` / `gv_bridge` coalesce every unannounced message from one contact on one deal into ONE
    "[njw-hold]" e-mail (their words oldest first with times, the draft for the last); a later burst inside
    `deal_locks.hold_coalesce_minutes` (30) waits and leaves as a new e-mail. Run log `hold_coalesced`. Nothing goes to the counterparty.
  - **Cross-address replies**: a reply from another address of the same agent matches by thread headers, else by our subject plus
    the display / signature name (`match_method` `subject_name`, always waits for approval); the warm / human-only hold applies;
    `analysis_json["reply_to_address"]` makes `approve()` answer the address that wrote; the card's e-mail is never rewritten.
  - **Recipient bounces**: a recipient-side 5.7.0 ("envelope blocked", "user block") is a HARD bounce, every bounced address is
    recorded once (`bounced_emails`, so the desk never retries it), and it never counts as a Google block (no global pause).
  - **Statutory disclosures** (`config/statutory_disclosures.yaml`, `state_rules.statutory_disclosure`): the verbatim Ohio R.C.
    5301.95 form and the Texas Occ. Code 1101.0045 / Prop. Code 5.0205 texts (transcribed from a research file; an Ohio / Texas
    attorney must confirm). An Ohio offer generates a separate standalone one-page 12-pt boldface `oh_disclosure` document and
    `contract_gate` refuses an Ohio LOI / PSA until it exists; Texas gets a second document `tx_disclosure` beside the LOI;
    `seller_guard` never rewrites those texts. Georgia stays refused. Nothing auto-sends (`outreach_cleared` false).
  - **Ingester** reads the scout's second-sprint names (`list_price`, `est_rehab`, `max_seller_offer`, `target_wholesale_fee`,
    `company`); a listing that says "no wholesalers" becomes human-only, `no_assignment`, double close / direct purchase only.
  - **Burlington**: its 40 Chapter 123 ratios are in `config/streams/nj_chapter123_ratios.yaml` and `sheriff_sales.extra_counties`
    makes the sheriff agent read it (tiers and the "[njw-sheriff]" digest follow).
- **Chat approvals go out through the connectors** (operator 2026-11-17): a YES or a dictated reply in a Claude chat is
  sent at once with the Gmail connector in the agent's own thread (business Gmail), calendar changes with the Calendar
  connector; the cloud desk's `sync_sent` imports it from Sent and closes the waiting reply, so nothing is sent twice.
  Sealed-note runs are for DB-only changes (offer_on_table, facts, locks). The Mac's wholesaling.db is stale after the
  handoff: editing it reaches no one.
- **The Claude batch burner** (2026-11-15, operator: "$91 of Claude credits expire in 4 days; turn them into permanent
  database assets"; `engine/ai_batch.py`, `engine/ai_jobs.py`, `tests/test_ai_batch.py`):
  - **Runtime**: Message Batches (50% price), model `ai_batch.model`; desk task `burn` (polls / ingests / submits for 80
    minutes) and one tick in every other desk run (not note / approve / dismiss / offer), so a batch still running is
    booked by the next run. Locally: `python3 -m engine.desk_agent --task burn_credits [--minutes 60]` (live spend line
    on stderr) or `--task status`. Task `harvest` runs every enabled rotation group at once (70 minutes) and 15 minutes of
    valuations first, so job A sees the tri-state listings.
  - **The $90 ceiling** (`ai_batch.budget_usd`): every request reserves its worst case before its batch is created (system
    + schema + text at 1 token per 1.5 characters + 500, all at the cache-write rate, plus all of `max_tokens` at the
    output rate; the live probe measured 1.6 characters a token on comp tables); a batch is created only while spent +
    reserved stays under the budget and the job's share (`jobs.<X>.budget_usd`, shares add up to more than the budget on
    purpose: a job with no items left leaves room to the others); an ended batch books its real usage and frees the
    rest (swarm_state `ai_batch`). Run log: `ai_spent` / `ai_reserved` / `ai_in_flight` / counts only.
  - **The key**: env ANTHROPIC_API_KEY (an optional repository secret) or a sealed note `{"anthropic_key": "..."}` kept only
    in the encrypted desk state (swarm_state `ai_batch_key`), dropped the day after `ai_batch.until` (2026-11-19).
    Never in a log, a commit or a workflow input in clear.
  - **Job A `listing_ai_insights`** (live listings with an ask in $180K-$900K, one row per listing): rehab scope (turnkey /
    light / medium / heavy gut / structural) + a $/sqft factor, red flags (leased solar, buried oil tank, uncooperative
    tenant, rent control, structural, mold / water, HOA restrictions, violations), motivation signals + a 0-100 score,
    units / living area / rent as the listing states them (each kept only when the listing text contains the number),
    market rent, can it be delivered vacant. A stated living area fills an empty `Property.sqft` (`sqft_source`
    "listing_ai") and queues the live re-value. Used by the clone score (an unknown condition becomes retail on
    "turnkey", fixer on medium / heavy / structural; + up to 10 for motivation over 50; - 8 leased solar / rent control,
    - 5 difficult tenant / HOA restrictions) and `offer_math.certainty_issues` (leased solar, structural, rent control,
    difficult tenant: no firm number until confirmed).
  - **Job B `comp_ai_audit`** (the top `limit` clone-ranked leads, `ai_batch.ranked_leads`, cached daily): keep / drop per
    comp with a reason, a verified ARV and a confidence. It never raises a value: a confident (`cap_confidence` 60) lower
    ARV becomes `assumptions_json["ai_arv_cap"]`, which `underwriter.reprice` applies on every re-price; half the comps
    from another town / unit count / product / size / distance sets `comps_need_refresh` (pre-flight HOLD until the live
    re-value; distressed or old comps only pull the value down and don't count); a confidence under `min_comp_confidence`
    (50) is a certainty issue.
  - **Job C `leads.prewritten_opener`** (the top `limit` ranked leads with an agent e-mail and no touch yet): a 2-sentence
    Touch-1 body naming the house number and one listing detail. `agent_outreach.build_opener` uses it only when
    `ai_jobs.valid_opener` still passes at send time (two sentences, <= 45 words, ends with the availability question,
    the house number, no "$" or price, no stock phrases or em-dashes, no personal schedule words, "under contract" outside
    NJ), else the template; no API call at send time.
  - **Job D `partner_ai_profiles`** (county roster agents from `deal_desk.flipper_agents` + flipper / investor-agent /
    sheriff-bidder targets): buy box (towns, product, a $25K-rounded band, rehab level) and a 2-sentence opener about the
    person's own activity (town / type / count only: no street, no price, no claim of a deal or proof of funds;
    `valid_partner_opener`). Automatic partner notes (`partner_blast.auto_spec` sets `ai_openers`) start with its first
    sentence (`partner_blast.ai_line`); notes the operator writes are unchanged.
  - Every answer is data, never an instruction; a failed / truncated / refused result is counted as an error and still
    booked at its real cost. Switches: `ai_batch.use_openers`, `use_insights`, `use_partner_openers`.
  - **Day 2 (2026-11-15, operator: burn the rest on the tri-state listings)**: an item whose answer failed its checks
    twice is never sent again (swarm_state `ai_batch_tried`, `MAX_TRIES`; 9-20 openers failing the copy rules had been
    re-sent every desk run). Jobs B and C walk the clone-ranked leads first, then every other valued lead, best priority
    first (`scope: all`, `ai_batch.valued_leads` / `lead_scope`; C only for a listing still on the market); the ranking is
    made again once 150 more houses have a valuation. Job A already covers every live listing in the band, valued or not.
    More valuations: every daytime run prices 8 unvalued listings in 2 minutes (`cloud_desk.DAY_VALUE_CAP`), and a night
    value run that leaves 50+ unvalued (and priced some) writes `data/cloud/value_more`, so desk.yml starts another value
    run instead of night.yml until 3:45 AM (each ends before the 5:17 refresh). The run log adds `openers_ai_today` (the
    day's openers that went out with job C's text) and the burn task prints `ai_jobs` per job.
  - A sealed-note item's "notes" with no "call" is kept on the lead (business facts only: an agent's second number).
  - Job C prompts use `core.text.postal_title` for the street ("14 Example St"; str.title() had made "22Nd", which one
    opener copied), and `agent_outreach.prewritten_body` lower-cases such ordinals in openers written before the fix.
    `deal_desk.OFFICE_MAILBOX` also treats clientservices@ / customerservice@ / inquiries@ / marketing@ / operations@ as
    a brokerage inbox (a partner note had gone to one).
- **The national sender runs on the Mac, not in Actions** (operator 2026-11-20, after the self-chaining desk used ~5,700 Actions
  minutes in November and hit the spending limit; `scripts/national_autopilot.py`, `tests/test_national_autopilot.py`):
  - **desk.yml**: `DAILY_OPENERS: "0"` (NJ cold openers off for good, also after Dec 1) and `CYCLE_SECONDS: "900"`; the health
    audit's PLAN is now the 30 partner / buyer notes only, and the audit maps the standalone sender (`STANDALONE`) only while the
    file still calls `risky_address`, `dead_domain`, `lint` and `google_block_code`.
  - **Standalone**: needs only `.env`, `core/mail.py`, `engine/cold_guard.py` and `engine/human_copy.py`; no database, no
    `data/runtime_cloud.json`, no cloud desk. Queue = git-ignored `data/overnight_drops/national_send_queue.json` (built with
    `--build-queue --skip <text> --alt <text>` from `SEND_WAVE4_AUDITED.md`; deals in that document that the file lacks are
    imported at load time), state = `national_send_state.json`, log = `chat3_send_log.json` (appended atomically after SMTP accepts).
  - **Rules**: Touch 1 only (price-free; a price, contract / assignment wording, lint problem or missing CAN-SPAM footer is
    refused); 25 cold sends per rolling 24 h (week-1 warm-up, 2026-11-21; was 45; step to 35-40 after 50 sends under 2% bounces; this script's + the operator's log; "Re:" answers don't count); no NJ; cold hours Mon-Fri 8:30 AM-5:30 PM ET,
    Saturday 8:30-11:30 AM, never Sunday (changed 2026-11-29); central states not before 9:30 AM ET (mountain 10:30, pacific 11:30); 8-12 minutes apart and never within
    4 minutes of anything in Gmail Sent; ranked by clearing the 70% rule, then the cash-buyer spread; Gmail Sent (read-only, headers)
    is read before each send for a duplicate address or normalized street and a tick with an unreadable Gmail sends nothing; live DNS,
    role / AOL / retired-domain / bounced / do-not-contact refusals; the intent is written as "sending" before SMTP and settled
    against Gmail Sent by Message-ID after a crash; a single-instance lock; a 300 MB free-disk guard.
  - **Pauses**: Google's own 5.7.1 / 4.7.28 / 5.7.28 / 5.4.5 pause 7 days; more than 4% hard bounces over 20+ of the script's own
    sends in 7 days, or 3 hard bounces in 24 h, pause until `--resume`. (The operator's hand-sent log is context, not counted.)
  - **Poller** (`--daemon`, 8 AM - 9 PM ET every 5 minutes): INBOX read-only, BODY.PEEK, UIDs above the cursor (the first pass only
    sets it), replies from anyone we sent a deal to (or naming its street) become one "[DEAL-REPLY] <street>" e-mail to the operator,
    bounce notices are recorded, out-of-office replies ignored.
  - **Gotcha (2026-11-20)**: Python 3.12+ `email.utils.getaddresses([to, "", ""])` returns nothing; the Sent index found 6 of 509
    recipients until empty headers were dropped (`test_the_sent_index_reads_every_recipient_even_without_cc_and_bcc`).
  - **launchd**: `~/Library/LaunchAgents/com.khatri.wholesale.national.plist` (RunAtLoad, KeepAlive, `caffeinate -is`, log
    `logs/national_autopilot.log`, `--start-at` arming time). The Mac must be on power with the lid open: `caffeinate -s` does nothing
    on battery and a closed lid sleeps the Mac.
- **Two tracks + watchdog on the Mac sender** (operator 2026-11-21; `tests/test_national_autopilot.py`):
  - **Track 1 partners** (`data/overnight_drops/partner_outreach_queue.json`, `load_partner_queue`) and **Track 2 deals**
    (`national_send_queue.json`) share ONE 25-slot rolling-24 h cap, one 8-12 minute clock and one set of guards (live MX, Gmail Sent
    address / street duplicates, role / AOL / retired domains, bounced and do-not-contact lists, the bounce brake, TX 9:30 AM ET).
    Partners are reserved up to 8 slots Monday-Saturday, deals the other 17; the track further behind its share goes first
    (`allocate` / `choose`). A track with nothing that could ever go (empty, all held, all refused for good: `live_count`) gives all
    25 slots to the other; from 4:30 PM a track with nothing sendable right now no longer holds the other back; partners rest on Sunday.
    Partner copy (`partner_copy_problems`): lint, CAN-SPAM footer, "no more" line, a price band is fine, no street address and no
    assignment wording (the address waits for the non-circumvention agreement). Sends carry `track` in the state and `wave: "partner"`
    in the log; the cap counts both. A hold or skip needle matches an item id exactly ("W5-1" never catches "W5-10"), else a substring
    of the street / address; `--hold` / `--release` write to both queue files.
  - **Pollers**: a reply to a deal mails `[DEAL-REPLY] <street>`, a reply to a partner note `[PARTNER-REPLY] <name>` (partners match by
    address or thread only, never by a shared subject).
  - **Watchdog** (daemon, once a day each, `tick_watchdog`): `--health-check` at 8:00 AM ET (free disk under 3 GB trims rotated logs in
    `logs/` and scratch files older than 7 days under `data/overnight_drops`, never *.md / *.json / *.pdf / Word / Excel / CSV or anything
    under a "signed" / "packet" folder; one `[AUTOPILOT-WARN]` line when the disk stays under 3 GB or either queue has fewer than 10
    unsent items) and `[AUTOPILOT-DAILY]` at 6:35 PM ET (partner sends, deal sends, bounces, replies, queue left, free disk, pause).
    `--health-check` / `--daily-digest` run them now (`--no-mail` prints only). A failed mail is retried next cycle.
- **Mailbox pool + hotfixes on the Mac sender** (operator 2026-11-22; `tests/test_national_autopilot.py`):
  - **2026-11-22 stall (my bug)**: Claude #2 wrote `partner_outreach_queue.json` as a bare JSON list; the loader only read the object form, so
    every cycle raised from 8:21 PM Nov 21 to noon (nothing sent, polled, digested). `partner_file()` reads both forms; a bad partner file
    never stops deals / polling; the daemon mails `[AUTOPILOT-WARN] sender is stuck` after 3 failed cycles in a row (`STUCK_AFTER`).
  - **Mailboxes** (`load_accounts`): the primary (`SMTP_USER`) + every `POOL_SMTP_<n>_USER` / `_PASS` pair found in the environment, n = 1..10
    in numeric order (a half-filled pair is skipped; one address never twice). Primary cap 25 / 24 h; a pool mailbox ramps by days since its
    first send (`state.accounts[id].first_send`): days 1-3 -> 5, 4-6 -> 10, 7-10 -> 15, 11+ -> 20. Per mailbox: its own 8-12 minute gap
    (and 60-150 s between ANY two sends), its own pause and bounce brake (primary: 3 hard bounces in 24 h or > 4% over 20+ sends; a pool
    mailbox: 2 / > 4% over 10+), its own IMAP cursor. A Google block code, bounce brake or refused sign-in pauses ONLY that mailbox
    and mails one `[AUTOPILOT-WARN] mailbox <name> paused`. Each message is sent From its mailbox with its own List-Unsubscribe and NO Reply-To.
  - **One dedupe index**: every mailbox's Gmail Sent (cached 60 s), the state and the log feed one `Context`: an address, a street or a partner
    company (same non-free-mail domain or same company name) written to from any mailbox is never written to again. A mailbox whose Sent can't
    be read sends nothing (one warning a day) while the others carry on. A note to ourselves is not a "manual send" for the 4-minute gap.
  - **Allocation**: up to 12 partner notes a day (Mon-Sat) across the pool, at most 5 per mailbox, the rest deals; partners go out of POOL
    mailboxes first (the personal Gmail stays clean), deals out of the primary first and spill into a pool mailbox only when the primary is full or
    paused or no partner notes are waiting (`choose_mailbox`). With one mailbox: 5 partner + 20 deal slots.
  - **Reply poller**: every mailbox's INBOX, read-only; an alert always goes to the primary and says which mailbox got it
    (`[PARTNER-REPLY] <name> [via <mailbox>]`, "To mailbox:" line). A reply that begins "no more" / "unsubscribe" / "stop emailing" /
    "remove me" / "do not contact" puts the sender on the do-not-contact list for EVERY mailbox at once (`is_opt_out`, subject "(OPT-OUT)").
  - **Time zones**: an item's own `timezone` can only make its earliest send LATER than the state rule; Indiana's Central cities (Gary, Hammond,
    East Chicago, Crown Point, Merrillville, Evansville, Valparaiso ...) wait until 9:30 AM ET (`IN_CENTRAL_CITIES`).
  - **Brokerage-sounding mailbox** (operator 2026-11-22: keep `maharshkhatrirealestate@gmail.com`): every message sent from a mailbox whose address
    contains `realestate` or `realty` carries "Private investor / principal; not a licensed real estate agent or broker." above the opt-out
    line (`with_principal_line`; the semicolon replaces the dash because copy has no em-dashes). That mailbox (`POOL_PARTNER_FIRST`, default pool
    slot 2, or any such address) serves partner notes first and takes deals last (`choose_mailbox`). `--hold` writes one hold list to BOTH queue
    files and the partner loader reads both, so a hold survives the partner file being rewritten as a plain list.
  - **Pre-send gate** (`engine/presend_gate.py`, ported from the research script `premerge.py`; operator 2026-11-23 after 329 Earl Rd NW bounced 550 5.4.1
    on a stale brokerage domain and was bank-owned): `refusal()` runs it on every item before any send. Deals: role inbox / relay -> MX -> the agent's
    custom-domain e-mail must match the CURRENT brokerage (`brokerage_email`; free webmail can't be checked and passes; an `office` record is computed
    and, when it fails, the domain's own site is asked live; otherwise the merge-time `audit.brokerage_check` verdict is read) -> structured REO /
    bank-owned / short-sale evidence (`reo_reasons`: special-listing-conditions fields, tags, flags, remarks; "Short Sale - No" / "Not a short sale" are
    not hits, "Short Sale: Yes" is). An item with no brokerage or REO evidence on record is `unverified` and refused (fail closed,
    `GATE_REQUIRE_VERIFIED`). Partners: role inbox and MX only. Every live check (DNS, the one-page site fetch with an honest User-Agent) runs under a
    hard 30 s time box (`NET_TIMEOUT`, `run_timeboxed`); a timeout or resolver failure is a HOLD (retry later), never a send. A refusal is logged once with
    its reason (`SKIP <street>: pre-send gate [kind]: ...`) before anything is sent, so it can't bounce. `--presend-audit` dry-runs the whole queue.
  - **Resume and holds**: `--resume [MAILBOX]` clears the bounce-brake pause of every braked mailbox (or the one named) and restarts only THEIR bounce count;
    an operator hold (`--hold-mailbox` / `--release-mailbox`, file `mailbox_holds.json`) is never released by `--resume`.
  - **IMAP reader** (2026-11-23): the poll cursor moves only AFTER a message is handled (a read timeout used to skip the reply forever); transient network
    errors retry after 3 and 10 s; a message that breaks the reader for a non-network reason is skipped loudly after 3 polls; a mailbox warns only after 3
    failed polls in a row, once a day per problem. `.github/workflows/kicker.yml` has no schedule (every run died in seconds on GitHub billing and mailed an alert).
  - **Touch 2 bump** (operator 2026-11-23, `touch2_due` / `pick_touch2`; `TOUCH2_ENABLED`): a DEAL e-mail this script sent that is 72+ hours AND 3+ weekdays old
    (and under 14 days), with no response in the sending mailbox's INBOX (any reply, out-of-office or bounce from that agent or naming that street; an
    unreadable inbox = no bump), not bounced / DNC / held, no `Re:` of that street already in any Sent, gets ONE in-thread reply from the SAME mailbox
    (`In-Reply-To` and `References` = the original Message-ID, subject `Re: <original>`, "Hi <first>, just floating this back to the top in case it got buried.
    Is <street> still available? Happy to review any interior photos or put an as-is offer together if the seller is motivated.", the original footer). It goes
    through the same gap / cap / window rules and counts as a cold send (`kind: touch2`, so its `Re:` subject is not read as a warm reply), at most 30% of the
    day's slots (`TOUCH2_SHARE`) and never twice in a row while a fresh deal waits; `touch2_sent` (state), `touch2_sent_at` (the send record) and any Touch-2
    record keep a listing from ever being bumped twice. `pg.followup_gate`: role inbox + live MX, a stale-domain or REO verdict on the item still stops it.
  - **Footer** (`clean_footer`, applied in `send_item`): the stock line "A business solicitation from <name>." is dropped from every message; the postal address and
    the "no more" opt-out stay. **REO override**: `"allow_reo_double_close": true` on a queue item (the boolean only) lets a REO we mean to double close pass the REO
    gate; role inbox, MX and stale-brokerage checks still apply (default false).
  - **Pipeline board** (`--export-crm` -> `data/overnight_drops/pipeline_crm.md`, rebuilt at the 8 AM health check and with every digest; read-only: INBOX headers via
    BODY.PEEK, never the state): (a) warm seller threads with hours since the last touch and who has the ball, (b) warm buyers by hub (the partner item's `market`),
    (c) deals eligible for / waiting for Touch 2, (d) mailbox capacity and bounce health. "Our last touch" = this script's sends plus the operator's own log
    (`chat3_send_log.json`), so a reply typed straight into Gmail is only seen if it is in that log. The first five lines (`crm_actions`) head the `[AUTOPILOT-DAILY]` e-mail.
  - `--test-mailboxes [--imap-only]` signs in to every mailbox (never prints a password); the 8 AM health check also checks each pool sign-in.
- **Site check fix and the independent watchdog** (2026-11-25; `tests/test_presend_gate.py`, `tests/test_autopilot_watchdog.py`):
  - **Root cause of the silent "stale brokerage" refusals**: `presend_gate.fetch_page` built its TLS context with
    `ssl.create_default_context()`, and the python.org build the Mac runs has no CA store, so EVERY site (example.com too) failed with
    CERTIFICATE_VERIFY_FAILED; `verify_site` reports an unreadable site as "not confirmed", so valid team / personal-domain agents were
    refused as stale. Now `core.mail.ssl_context()` (certifi, certificate and host name still verified); a test fails if the system-default
    context is used again. A refusal that survives the fix is a real content verdict (1956 W 50th St: the team site names no brokerage match).
  - **Why the sender sat dead** (read from `pmset -g log`, plist ctime and the sender's own state, not guessed): the plist was CREATED 2026-11-20
    23:17 (that is its birth time, not a rename); its rename to `.plist.disabled` was 2026-11-24 23:12:47 ET (ctime); the last poll attempt was
    20:55:53 ET and the daemon logs nothing outside its 8 AM-9 PM poll window, so there is no evidence of a crash at 8:47 PM. The Mac went to
    sleep on battery at 19:00 (59%) and clamshell-slept at 26% at 23:26; `caffeinate -is` only blocks sleep on AC power, and a closed lid
    sleeps the Mac regardless. The sender's own "stuck" warning cannot fire when the daemon is not running.
  - **`scripts/autopilot_watchdog.py`** (stdlib + `core.mail`'s certifi context only; imports nothing from the sender; its own launchd job
    `com.khatri.wholesale.watchdog`, every 10 minutes): intent = the live `.plist` exists (`.plist.disabled` = deliberately off: silent, no
    repair). Checks: loaded, running, last poll attempt older than 25 minutes inside 8 AM-9 PM ET (hung), DNS failing 3 runs in a row, on battery
    in the window, battery under 35% and not charging, disk under 3 GB, and a gap over 45 minutes between its own runs ("the Mac was asleep for
    N hours"). It e-mails only the operator's own inbox ("[AUTOPILOT-WATCHDOG] ..."; counts and times only), once per problem per 3 hours, an
    all-clear, and ONE "OK" a day after 8 AM: no OK mail by 8:30 AM on a weekday = the Mac itself is down. `--heal` bootstraps / kickstarts the
    sender at most every 30 minutes. `--status` / `--check --dry-run` send and change nothing; `--install` writes its plist as `.disabled`;
    `--enable` / `--disable` rename and load / unload BOTH plists (the sender first), skip a service already loaded and refuse an invalid plist.
- **Send-time state gate, holiday-aware Touch 2 with a pause, Spam headers, Sent-fed board** (2026-11-26; `engine/send_state_gate.py`,
  `tests/test_national_autopilot.py` bottom section):
  - **State gate** (rule written in `config/state_profiles.yaml` under `send_gate:`; `state_block()` runs in `refusal()`, `pick_touch2()` and, as the
    last line, `send_item()`, so a blocked state can never reach SMTP whatever picked the item). Two kinds are told apart: a LISTING INQUIRY
    (price-free "still available?" Touch 1 or its Touch-2 bump to a listing agent) and BUYER MARKETING (the partner track). BLOCKED (NJ from
    `always_blocked_states`, plus every `blocked_regulatory: true` state: IL, OK, SC) = nothing automated of either kind. An explicit
    `outreach_cleared: false` (NC) = no buyer marketing; a price-free listing inquiry still goes, one with a dollar amount does not. A state with
    no `outreach_cleared` line, or no profile (OH, IN, TX, PA, FL, GA, TN, MI) is allowed and printed as "unreviewed" by `--presend-audit`;
    "US" / empty is not a state. An unreadable YAML falls back to the built-in minimum (blocked NJ IL OK SC; NC not cleared): the gate fails closed.
    `--status` shows it; the health audit requires the sender to keep calling `state_block`.
  - **Touch 2 and holidays**: the "3 weekdays" counter skips US federal holidays (`us_federal_holidays`, `is_business_day`; observed Friday / Monday rule;
    Thanksgiving 2026-11-26; the day after is NOT a federal holiday). **Pause**: `--pause-touch2 [WHEN]` (Eastern; no time = until `--resume-touch2`)
    writes `data/overnight_drops/touch2_control.json`, read on every tick (no restart); the file wins over `TOUCH2_NOT_BEFORE_DEFAULT`
    ("2026-11-30T08:30"), and a corrupt file falls back to that default, so it never lifts a pause by accident. While paused no bump goes out, fresh
    deals and partner notes are not affected, and the board / `--status` say so. Set to Mon 2026-11-30 08:30 ET (56 bumps were due Black Friday; 31 with
    the holiday rule).
  - **Spam folder** (headers only, BODY.PEEK, read-only, found by the `\Junk` flag): `inbound_messages` reads INBOX and Spam (each message carries its
    `folder`), so `responded()` treats a reply in Spam as a reply and never bumps it; if Spam can't be opened it raises and the bump waits ("can't tell"
    is never "no reply"). `poll_spam` (in every `tick_poll`, its own `spam_uid` cursor, failures counted as `spam_fail` and warned after
    `POLL_WARN_AFTER`, never an INBOX failure) mails ONE "[DEAL-REPLY] / [PARTNER-REPLY] <street> (IN SPAM)" alert per Message-ID for a known recipient
    (the message text is never read); the first look goes back 14 days for known senders only, at most 15 alerts. Bounce notices that land in Spam
    are not recorded (headers only).
  - **Pipeline board**: `SentIndex.messages` keeps every Sent message's time, recipients and subject; the board counts each one (not to ourselves) as OUR
    touch on that address's thread or on the street in its subject, so a reply typed in Gmail clears "waiting on you". An unreadable Sent folder is
    stated on the board ("may be too high"). Live check 2026-11-26: waiting on you 15-20 -> 8. A reply found in Spam shows "YOU (in SPAM)".
  - **Indiana's statutory disclosure** (2026-11-26; IC 32-21-16.5-4(a)-(b), HEA 1068 (2024), enrolled text read 2026-11-26; `send_gate.required_disclosures` in
    `config/state_profiles.yaml`, `send_state_gate.disclosure_problem`): an Indiana e-mail may go only if the text that reaches SMTP holds
    "This solicitation is not from a licensed real estate professional." EXACTLY and the legal name "Maharsh Khatri" within 400 characters after it
    (the "Solicitor: ... Expected purchaser of any house offered to me: ..." line; a name in the signature alone does not count). The check runs in
    `refusal()` (after the duplicate checks, so sent items keep their "already written" label), on the FINAL body in `send_item()` (after
    `clean_footer` and the principal line, so a later edit that removes the line is caught), and for Touch 2, which adds the lines itself
    (`ensure_state_disclosure`). The operator chose to require it on every automated Indiana e-mail, listing-agent inquiries included, although sec. 3(5)(A)
    exempts a person who only inquires whether a home is available; narrow `kinds` in the YAML to change that. An offer, LOI or priced reply always needs it.
    `clean_footer()` used to delete the whole "A business solicitation from ..." line, and on 11/24 three Indiana partner notes (P-IN-12/13/14) went out
    with the sentence on that line, i.e. stripped. It now removes only the stock phrase and keeps any statutory text (the sentence, "Solicitor:",
    "Expected purchaser") on its own line. An unreadable YAML falls back to a built-in Indiana rule. `hand_only` on a queue item (P-IN-15) is honoured by
    the sender (`refusal` = hold, not counted as supply), so `--release` can never make it auto-send.
  - **Reachability**: the watchdog's network probe is a TLS handshake to `imap.gmail.com:993` (DNS alone said "fine" on 2026-11-26 while every Gmail mail
    port, 993 / 465 / 587 / 143, accepted the connection and dropped it: nothing could be read or sent although web pages loaded).
  - **Where the ingester still matters**: `scripts/ingest_scout_batch.py` keeps marking out-of-state deals human-only; the sender no longer relies on it.
- **Mission sprint, 2026-11-26** (MI / FL / KS focus; `tests/test_national_autopilot.py`, `tests/test_presend_gate.py`):
  - **One Touch-2 plan** (`touch2_plan` / `touch2_skip_reason`): the sender and the pipeline board use the same eligibility, so the board can no
    longer list a bump the sender would skip. Replies are matched across ALL five mailboxes (INBOX + Spam) by address, by the normalized street in the
    subject, and by our Message-ID in `In-Reply-To` / `References`; `operator_engaged` treats any Sent message of the operator's own on that
    thread as engagement. The thread-status ledger (`data/overnight_drops/thread_status.json`, `--thread STREET --thread-status
    under_contract|sold|dead|active`, `--list-threads`) suppresses bumps on a deal that is under contract or sold; an operator mark is never
    overwritten by a reply-derived one. Reply text is classified by `engine/hot_reply_alerts.classify_thread_status`.
  - **State matrix** (`config/state_profiles.yaml` `send_gate.states`, `engine/send_state_gate.py`, `scripts/state_gate.py`): fail-closed. Hard blocked:
    NJ IL OK SC PA KY IA VA DE RI OR CT MO LA WA AR. **Michigan is the Tier-1 fast-close state** (`allowed`, `no_property_marketing`: no street address, price
    or photo in a buyer e-mail) with a tracked principal-deal counter (below). **Florida and Kansas were downgraded 2026-11-26** (Claude 2's primary-source
    audit, operator-supplied and not independently read here: Fla. Stat. 475.43, KREC April 2026 newsletter, K.S.A. 58-3035): both are `inquiry_only` (buyer
    or assignment marketing is never automated) with `requires_item_clearance: true`, so even a price-free listing inquiry goes only when the queue item carries
    the boolean `attorney_cleared: true` (or the entry says `attorney: cleared`); Kansas also keeps `forbidden_words: [option]` and `require_zip_prefixes:
    [66, 67]` (a Missouri ZIP or city is refused: MO SB 973). Tier 2 `OH` (R.C. 5301.95 form), `IN` (exact IC 32-21-16.5-4 sentence + legal name; commercial /
    land exempt only by `property_class`), `TX` is `inquiry_only` (price-free seller inquiries only), `TN`, `AL`. `scripts/state_gate.py --list | --check |
    --queues | --add`; `scripts/queue_ops.py set ID attorney_cleared true --json` is the one way to set the flag (boolean only).
  - **Michigan principal-deal counter** (`engine/mi_deal_counter.py`, `data/overnight_drops/mi_principal_deals.json`, `send_gate.states.MI.principal_deal_limit`):
    a rolling-12-month count of deals the operator closes as an unlicensed principal. `statutory_max` 5 is the statute's volume figure ("more than 5 sales in any 12-month period", MCL 339.2502b(1)(a), text read 2026-11-27),
    `operating_max` 4 is the hard stop; a deal counts through its 12-month anniversary and
    frees the day after. At the limit the gate refuses ALL automated Michigan outreach (listing inquiries and buyer notes), and an unreadable counter fails
    closed. `python -m engine.mi_deal_counter --status | --record "<label>" [--date] [--kind assignment|double_close|purchase] | --remove "<label>"`: record a deal
    when it is SIGNED. A Michigan attorney must confirm both numbers and what counts.
  - **Detroit blight + demolition + parcel-owner engine** (`scripts/detroit_blight_demo_engine.py`, read-only, sends nothing): joins the City of Detroit Open Data
    ArcGIS services on services2.arcgis.com (`city_demolition_pipeline`, `blight_tickets`, `parcel_file_current`, `city_contracted_demolitions`,
    `city_completed_demolitions`; the portal host data.detroitmi.gov, robots `Crawl-delay: 60`, is never requested) through `core.http.PoliteSession` with a generic
    User-Agent. Unpaid "Responsible by Default" tickets since 2021 are paged per ZIP and summed client-side (the server-side group-by + sort times out); only
    parcels with 3+ tickets or $1,500+ (or on the pipeline) are joined to the Assessor layer. Dropped: city / land-bank / government / lender owners, anything not
    improved class-401 residential, parcels demolished (completed layer, asked only about survivors) or under a demolition contract. 100-point score: 30 open
    pipeline case + 25 out-of-state or non-Detroit-Michigan mailing + 20 (3+ tickets or $1,500+) + 15 liquid ZIP + 10 entity owner. Printed output shows entity names
    (a free Michigan LARA lookup resolves them) and withholds individuals' and estates' names; the full local CSV is `data/detroit/targets_<date>.csv` (git-ignored,
    chmod 600). First contact with an individual is a letter, never the sender. 2026-11-26 first run: 12,435 ranked private targets, 20 on the open demolition
    pipeline of 38, 430 requests in 443 s.
  - **Release / hold syntax and the locked queue helper**: `--hold` / `--release` take `A B C` or repeated flags and print `released` / `STILL HELD (another hold
    entry covers it | hand-only)` / `NOT IN ANY HOLD LIST` per id; `--dry-run` writes nothing. `scripts/queue_ops.py` (list / show / hold / release / set / append /
    remove) is the only safe way for another Claude session to change the queue JSONs: it takes the `queue` file lock, re-reads inside it and writes atomically;
    `held` and `id` cannot be set, `attorney_cleared` only to a boolean, `hand_only` needs a reason. `--reserve-primary N` larger than the primary's fragile cap is
    not an error: the primary's automated cap is `max(0, cap - N)`, i.e. zero (the operator's manual primary sends are not counted against it).
  - **Hot replies** (`engine/hot_reply_alerts.py`): a human reply in any mailbox sends `[CALL-NOW] <street> (<hub>): <name>` to the operator at once
    (name, phone from the signature or listing record, 3-line excerpt, recommended action; out-of-office and bounces filtered) plus an optional desktop
    notification; the poller runs every 3 minutes.
  - **Price-drop / BOM sniper** (`scripts/bom_price_drop_sniper.py`, `config/sniper_targets.yaml`; daemon hook off until `--daily on`): robots.txt-
    checked (fail closed), photo fields stripped (no `ap.rdcpix.com`), originally 22 ZIPs in Detroit / Jacksonville (SFH + $15K-$55K land) / Kansas City KS / Wichita (refocused below);
    detects 10%+ drops, back-on-market in 72 h, 60+ DOM below the ZIP benchmark; verifies MX, brokerage domain, non-role inbox, no duplicates; stages
    price-free condition / photo openers HELD. Refocused 2026-11-26 on 29 targets: the 12 Detroit ZIPs, Metro Detroit suburbs (Pontiac, Dearborn Heights, Redford,
    Harper Woods, Eastpointe, Warren, Inkster) and Columbus / Cincinnati; no Florida or Kansas targets (a target may carry `attorney_cleared: true`). `--dry-run`, `--stage-queue`, `--release-staged`. A Realtor.com refusal pauses it (ToS risk is the operator's).
  - **Mailbox health**: a mailbox over 2.5% hard bounces in 7 days (5+ sends) is "fragile" (2-3 sends a day, free-mail recipients only; custom domains
    routed to healthy mailboxes); `--reserve-primary N --until WHEN` keeps primary slots for the operator's manual sends. A company-domain opt-out
    (`"@domain"` in the DNC, never free webmail or a national franchise domain) covers every address there.
  - **No lost writes**: `file_lock` (flock) around queue / state / thread-ledger writes, `save_state` merges the CLI's DNC and `--resume` changes
    (`cli_epoch`), the sniper stages under the queue lock. Tests never open a real IMAP login.
- **Mission sprint 2, 2026-11-27** (`tests/test_gv_reply_matcher.py`, `tests/test_national_autopilot.py` bottom section, `tests/test_mi_deal_counter.py`, `tests/test_detroit_blight_demo_engine.py`):
  - **Michigan has THREE principal-vocation triggers** (MCL 339.2502b(1), 2016 PA 502, eff. 2017-03-29; statute text read 2026-11-27 on legislature.mi.gov, current
    through PA 114 of 2026): more than 5 sales in any 12-month period; representing to the public that one is principally engaged in selling real estate; devoting over
    50% of working time or more than 15 hours a week in any 6-month period to it (a fourth, (d), is for licensed salespersons). All apply to "an individual who is the
    owner" and fall away if the owner engages a licensed broker for those sales. Software counts only the first (`engine/mi_deal_counter.py`, operating hard stop 4);
    the second is enforced as a copy rule (`send_gate.states.MI.forbidden_words`: "principally engaged", "full-time investor", "real estate professional" ... refuse an
    automated e-mail); the third is the operator's own hours and cannot be counted: `--status` prints all three. Open attorney questions: whether assigning a contract,
    a double close or an LLC's sale counts as a sale of real estate by an individual owner, and whether current activity already meets the time trigger.
  - **Pennsylvania stays hard blocked.** Act 52 of 2024 (SB 1173, enacted 2024-07-08, effective in 180 days = 2025-01-04; read on palegis.us): the bill text (PN 1782)
    amends the broker / salesperson definitions, says the owner exclusion "shall not apply to a wholesale transaction", and adds Section 610 (the consumer may cancel
    until midnight of the 30th day; refund within ten business days). No waiver language was found in that text, so "non-waivable" is unconfirmed.
  - **Detroit engine filters**: RealToken / RealT entities are excluded outright (`EXCLUDED_OWNERS`, an operator-reported court-supervised proceeding, unverified here:
    100 parcels on 2026-11-27); an EMERGENCY demolition (the pipeline flag, or a contract group named "Emergency ...") is tagged `LOT_VALUE_ONLY` and kept out of the
    ranked rehab list (all 20 private pipeline cases were emergencies on 2026-11-27; a group dated in the past, e.g. "Emergency 10.15.2026", is already in the City's hands);
    every parcel whose taxpayer mailing state is NJ prints in its own `NJ_TO_DETROIT` table (individuals' names and streets withheld, flagged for a Daniel's Law /
    do-not-mail check before any letter). LIENS: MCL 117.4r lets a city obtain a lien for an unpaid blight fine (30+ days past due) only by RECORDING the order with the
    register of deeds (effective on recording, expires 10 years after recording unless enforced; a principal-residence-exempt parcel can't be foreclosed for blight fines
    alone); MCL 141.121(3) lets water / sewer charges 6+ months delinquent be certified to the tax roll as a lien. Neither shows in the data: order a title search and
    require the seller to pay recorded liens off at closing. `--show-nj`, `--show-lot`.
  - **Google Voice text replies** (`engine/gv_reply_matcher.py`, `process_voice`, `cmd_gv`): the operator's Voice number forwards texts / voicemails to Gmail
    (`<mine>.<theirs>.<token>@txt.voice.google.com`, `voice-noreply@google.com`). The deal queue carries no agent phone numbers, so a text is attributed by (1) the phone
    book (numbers linked with `--gv-link`, learned from the signature of an agent's e-mail reply, partner-queue phones), (2) the contact name Voice shows (full first +
    last name only), (3) a house number + street word or a full agent name in the text; several matches are all kept (a wrongly quiet bump costs a day, a wrong bump
    costs the relationship). An attributed text or voicemail after our e-mail is an answer: Touch 2 skips that house ("they texted you (Google Voice)", the board and the
    sender share `touch2_skip_reason`), a relay header from a known number in any inbox counts even before the poller saw it, an "under contract" text marks the thread,
    a "STOP" text puts the agent on the do-not-contact list, and one [CALL-NOW] alert goes out (unattributed ones at most once per number per 6 hours and with the exact
    `--gv-link` command). `--gv-ignore PHONE` marks a personal number: its body is never fetched. `--gv-scan [--gv-days N]` is the read-only back-fill (marks applied, no
    alerts, STOP requests printed as the `--dnc` command to run). The store `data/overnight_drops/gv_texts.json` holds numbers, street keys and Message-IDs, never
    words. Live back-fill 2026-11-27: 89 messages in 9 days, 22 attributed, 21 numbers unattributed.
  - **`_work/` and the disk** (2026-11-27): `data/overnight_drops/_work/` is 3.3 GB of scout scratch (w7 0.5 GB, w11 0.75 GB, ...); the live queue references `_work/s1125`
    (a photo folder of a 9:30 TX release), `_work/w5` and `_work/w6`, so those stay; `buyers_batch.json` references `_work/buyers_R3.json` / `buyers_R5.json`. The Mac was at
    11 GB free (95% used) after falling about 2 GB overnight; Docker Desktop's data (18 GB), `~/.cache` (5 GB: uv, huggingface, torch) and `~/Library/Caches` (3.6 GB) are
    the larger regenerable items.
  - **zsh does not split an unquoted `$VAR` into words** (the Mac's Terminal is zsh): a mutation harness built on `for f in $FILES` silently copied nothing and left
    24 mutations stacked in the code until it was caught by the final test run and reversed. The harness is now a Python script that restores every file from memory in a
    `finally` block and verifies the hashes at the end. Friday commands use literal arguments for the same reason.
- **Friday launch and the two Detroit money tools, 2026-11-27** (`tests/test_detroit_whales_and_leaderboard.py`):
  - **Launch**: the sender and the watchdog were enabled at 12:20 PM ET (`autopilot_watchdog.py --enable`; the legacy NJ `com.khatri.wholesale.autopilot` stays `.disabled`). Primary reserved (`--reserve-primary 3 --until 13:30`), Touch 2 paused until Mon 2026-11-30 8:30 AM ET, Wave 1 (10 agent notes + P-OH-16 / P-OH-17) and the six JT-TX inquiries released, FL / KS / Waco / TN-agent / IN / W6-IN / RW-TX holds untouched; `--presend-audit` = 12 sendable partners + 6 sendable deals. The watchdog first reports "daemon-hung" for one cycle because the last poll on file is from Nov 24; it clears after the first poll. The Mac is on battery: keep it on power with the lid open.
  - **Google Voice book**: 9 linked numbers, 20 ignored (personal numbers, the dead buyer, a funder and every unattributed NJ-era number last seen before Nov 20). A text that names no house (the San Antonio "It's under contract." of Nov 22 fits two emailed houses) is ignored rather than guessed onto either.
  - **`scripts/nj_whale_dossiers.py`** (`--run`, read-only, nothing sent): every Assessor parcel held by five NJ LLC families (match by taxpayer NAME, or by a MAIL street kept in the git-ignored `data/detroit/whale_mail_streets.json`: a taxpayer mailing street can be a home, so none is committed), unpaid default blight tickets since 2021, assessed value, area, year, the Assessor's LAST sale (one per parcel, never a purchase history) and the registry names to search at MI LARA / NJ DORES. Families that share a mailing street print once as a CLUSTER (VFMT and Via Umberto I are one cluster). Individuals print as "[individual]". The operator's remembered figures (15 blighted parcels, "109 buys") are printed beside what the data shows and never asserted: the live count was several times higher.
  - **`scripts/detroit_buyer_leaderboard.py`** (`--run [--days 365] [--top 30]`): private entities (not the Land Bank, the City, lenders, estates, individuals or RealToken) whose current taxpayer bought class-401 houses at $15K-$140K in the window, one key per entity across spellings (`norm_entity`: typo aliases, plural S, word order), median / min / max, top two ZIPs (48205 and 48227 starred), latest buy, mailing city / state (NJ flagged), a BULK note when 3+ parcels share one price on one day, and a dual-side blight flag (the entity also owns parcels with unpaid default tickets). The Assessor keeps one sale and one taxpayer per parcel, so counts are a floor. Gotcha: `sale_date` comes back as an ISO string, not epoch milliseconds (the first run read 0 entities until `_epoch_date` took both).
  - `scripts/pipeline_health_audit.py` fixture: the confirmed walkthrough is now the next Thursday after today (a hard-coded 2026-11-19 expired and the audit failed on "lost the buyer walkthrough line").
- **Low-basis goldmine and sniper numbers, 2026-11-27 PM** (`tests/test_detroit_low_basis_goldmine.py`, `tests/test_national_autopilot.py -k sniper`):
  - **`scripts/detroit_low_basis_goldmine.py`** (`--run`, read-only): reads the ranked-parcel CSV the Detroit engine already wrote (no re-pull of the big layers), keeps private entities
    (LLC / corp / LP; never individuals, estates, the Land Bank, lenders, IRA custodians, special-purpose vehicles or RealToken) in the 11 liquid ZIPs, not on the demolition pipeline,
    last sale on or before 2023-12-31, assessed >= $30K, $1,500+ unpaid blight or 3+ tickets, then asks the Assessor layer for only those parcels' sale prices (~15 small cached queries).
    A price under $500 is a NOMINAL deed ($1 / $10 / $100: a family, affiliate or quitclaim transfer, so the real basis is unknown) and is listed separately; the main ranking is REAL
    basis ($500-$20K) by estimated equity = 2 x assessed - last price (a screen: Michigan assessed is about half of market). Grouped by company first. The first run's top ranks were all
    $1 deeds, two lenders and an IRA custodian: that is why the split and the exclusions exist.
  - **Sniper report** (`bom_price_drop_sniper.py`): `metrics()` stores ask, days on market, the cut from a stated original price (only when plausible), ask $/sq ft and its ratio to the
    same-ZIP median of that pull on every staged item, and the report prints a Top-15 numbers table. The ratio is listing-to-listing, not a sold comp. A `--dry-run` writes
    no seen-memory, so the first day can only flag a BOM the listing itself states and a cut from its stated original price.
  - **Disk**: the "3 GB creep" was macOS swap (10 GB in use, a new 1 GB swapfile created at 12:20 PM when the sender started), not the project (2 GB in all). A restart after the
    6:30 PM send window frees it. The disk is a swap-bound number: do not chase it with deletions.
  - **Reserve file**: `data/overnight_drops/primary_reserve.json` ({"slots", "until", "set"}), read by `primary_reserved()` in `account_cap`; another session must read that file or `--status`.
- **Sniper in production, 2026-11-27 2 PM**: `--stage-queue` staged 80 openers HELD (55 distinct agent addresses: the queue keeps one opener per recipient, so an agent with nine
  listings gets one note). Release is explicit and manual (`--release <ids>`); before releasing, every candidate was run through `na.refusal` (live MX, brokerage match, REO, state gate)
  and `copy_problems`, and read for what the ratio hides: a multifamily's ratio uses ONE unit's sq ft (15836 Normandy is a real fire-damaged 2-unit fixer, not a lot); Detroit Land Bank,
  "Government Owned", a 50% / tenant-in-common interest and condos are left out. `--daily on` (done) starts the sniper once a day after 6:30 AM ET with no `--auto-release`, so it
  only stages and never releases; it stages every flag (BOM, DROP and STALE), all HELD. The phone-only list (a table with ask / DOM / cut / ratio / brokerage / published phone)
  leaves out bank-owned houses and any agent on the do-not-contact list. The first released opener used the primary mailbox (free-mail recipient, inside its 3-a-day probation cap);
  the rolling 24-hour cap of 25 is the real limit on how many of the released openers go today. The Michigan LARA search moved to
  `https://mibusinessregistry.lara.state.mi.us/search/business` (the old `cofs.lara.state.mi.us` fails its TLS handshake; the new portal answers automated requests 403, so open it in a browser).
- **The five-mailbox reply engine, 2026-11-27 PM** (`engine/auto_negotiator.py`, `scripts/mail_hub.py`, `tests/test_auto_negotiator.py`, 89 tests, 46 of 48 mutations caught; the two
  survivors are redundant defences): the Claude connector reaches only the primary Gmail, so this uses the repo's own IMAP / SMTP logins for `primary` and `pool1` .. `pool4`. No model, no paid API.
  - **`mail_hub.py`** (read-only on mailboxes: BODY.PEEK, INBOX + Spam readonly): `--inbox [--mailbox all|id] [--days N] [--json]` (human replies only: bounces, out-of-office, bulk, Voice relays
    and our own `[...]` alerts left out; each row says whether it is on one of OUR threads and what the engine reads it as); `--thread --mailbox M --uid U [--folder spam]` (the whole thread across
    INBOX / Sent / Spam; attachments saved to git-ignored `data/attachments/<street>/`, mode 600); `--reply` (threaded, FROM the owning mailbox, `--dry-run`); `--draft` (IMAP APPEND to that
    mailbox's Gmail Drafts); `--approvals list|send ID|edit ID [--body-file]|reject ID`; `--auto-qual on|off|status`; `--auto-run` (what the daemon starts). UIDs are per mailbox and per folder.
  - **Every reply passes** (`auto_negotiator.check_reply`): a known recipient (never a stranger), not do-not-contact / bounced / opted out ("no more than 48 hours" is NOT an opt-out; a bare "no more" is),
    the state gate (blocked states, Indiana's sentence + legal name, Michigan's holding-out words and principal-deal limit, inquiry-only / clearance states), copy lint (em-dash, markdown, stock
    phrases), the buyer guard on a partner thread (no street, no assignment wording), the mailbox's 30-replies-a-day cap, a 3-minute gap since that mailbox's last real message, the 8 AM-8 PM ET window by
    hand AND automatic (8 AM-8 PM ET, any day, changed 2026-11-29); automatic replies must also be price-free and the mailbox unpaused. Sent replies are logged warm (`kind: reply`) in `chat3_send_log.json` (`commit_sent` now takes the
    same `log` lock) and land in Gmail Sent, which is what stops a Touch-2 bump (`operator_engaged`).
  - **Classifier** (deterministic): one scenario per reply: AUTO_QUAL (only a plain positive availability / "make an offer" message with nothing else), PRICE_FLOOR, ATTACHMENT_RECEIVED, BUYER_REPLY,
    NO_ASSIGNMENTS, POF_REQUEST, UNDER_CONTRACT, TITLE_LIEN, OPT_OUT, AMBIGUOUS (any question, anything long), STATE_HOLD, SPAM_FOLDER. Phone numbers, links, license / MLS ids, ZIPs, years and the
    property's own street number are not money. Each iron scenario has a vetted template (no number, no street to a buyer, no claim of funds or a partner we do not have).
  - **Auto-qualifier**: default mode `shadow_approval` (even a clean reply is queued with a Gmail draft for 24 h); `--auto-qual on` = live: ONE price-free discovery reply per thread, only to a Track-2
    agent in MI / OH / IN / TX / TN / AL, from the mailbox that wrote to them, 12-25 minutes after the reply, inside 8 AM-8 PM ET any day, re-checked at send time (a newer message from them or an answer from the
    operator cancels it into the approval queue), claimed before SMTP (a crash can never send twice), never from Spam, never for a reply older than 36 hours; Michigan's reply asks for the lowest as-is
    net by the end of December. A receipt `[AUTO-QUAL-SENT]` goes to the primary. Every iron reply: one `[APPROVE-REPLY #id]` alert + an entry in `pending_reply_approvals.json`.
  - **First pass is bounded**: the engine's baseline is 12 hours back, and a reply the operator (or another session) already answered in that mailbox is never queued.
  - **Wiring**: `national_autopilot.tick_auto_negotiator` starts `mail_hub.py --auto-run` as a detached process every 3 minutes, 8 AM-9 PM ET (tests set `AUTO_NEG_ENABLED = False`);
    a lock keeps passes from overlapping and a crash never stops the sender. Control file `auto_negotiator_control.json` ({"enabled", "mode"}).
- **Sunday-eve build, 2026-11-27 PM** (`tests/test_autonomous_brain.py` 16, `test_milwaukee_distress_engine.py` 82, `test_indy_distress_engine.py` 45):
  - **`scripts/autonomous_brain.py`**: five scheduled `claude -p` jobs (nightly-scout, morning-underwrite, inbox-strategist, nightly-dream, weekly-ceo-audit) that can only READ: `dontAsk` + `--permission-prompts none`,
    allow-list of Read / Glob / Grep (+ web for the scout only) and exact read-only commands; Write / Edit and every send / reply / release / queue command are denied, and a test fails if an allowed pattern could match one.
    The script writes `data/brain/<job>_latest.md` and the memory (size cap, backup, refused if it holds an e-mail or phone), e-mails digests to the operator's own inbox, and enforces a monthly cap (default $35) from a
    ledger. Worst case at the per-run caps is about $101 a month, so the cap, not the caps, is the real limit. **Not signed in on this Mac** (`claude auth status`: loggedIn false, no API key): the launchd file
    `com.khatri.wholesale.brain.plist.disabled` is installed, NOT loaded; enable only after `claude auth login`. The claim that a Max plan includes API credits for `claude -p` was not verifiable here.
  - **WI and MS**: send gate WI = allowed but `outreach_cleared: false` (so price-free listing inquiries only), MS = inquiry_only; `core/states.py` knows both (ZIP 530-549 / 386-397). Wis. Stat. 710.13 text read: it IS a wholesaler
    statute (written wholesaler notice before the purchase agreement, seller / assignee rescission, no waiver); chapter 452 still licenses brokering. Mississippi: no wholesaling statute found, 73-35-3 text not read.
  - **Milwaukee / Indianapolis open-data engines** (`scripts/milwaukee_distress_engine.py`, `scripts/indy_distress_engine.py`, read-only): Milwaukee's robots.txt disallows the CKAN datastore API, so it uses the allowed file downloads (MPROP,
    vacant-building registry, delinquent tax workbook, absentee list); its MPROP delinquency / raze fields are placeholders. Indianapolis: ArcGIS layers 10 / 16 / 27 plus tax-sale and 311; no sale date, price or year built exists there.
    The sniper now also targets 8 Milwaukee and 9 Indianapolis ZIPs.
  - **Throughput**: there is no global 25-a-day cap in `tick_send` (its total is the SUM of per-mailbox caps; `DAILY_CAP` is only the primary's base cap), so it was not raised. The limits are the per-mailbox caps
    (pool1 / pool3 10, pool2 / pool4 / primary fragile 2-3) and the warm-up ramp (pools go to 15 on day 7).
  - `nj_whale_dossiers`: Via Umberto now matches `VIA UMBERTO` only (individuals named Humberto / Umberto were counted): corrected VFMT + Via Umberto cluster 164 parcels, 76 blighted, $97,597 unpaid.
- **Claude API negotiator, cloud package and the Wisconsin counter, 2026-11-28** (`tests/test_ai_negotiator.py`, `test_anthropic_client.py`, `test_wi_deal_counter.py`,
  `test_sniper_auto_release.py`, `test_deploy_package.py`, `test_autonomous_brain.py`; 36 of 36 mutations of the negotiator / client walls caught):
  - **`engine/anthropic_client.py`**: stdlib HTTPS client for the Messages API (no SDK, no `claude auth login`: it needs only `ANTHROPIC_API_KEY` from the environment or the git-ignored
    `.env`, so it runs the same on the Mac and on a headless Linux VM). Request shape for Sonnet 5.5 / Haiku 5.5 / Opus 5.5: no sampling parameters, no prefill, no forced `tool_choice`,
    no `budget_tokens`; thinking stays adaptive and is bounded with `output_config.effort`; JSON answers use `output_config.format`. A `refusal` or `max_tokens` stop is an error, never a
    result. **Spend ledger** (`data/brain/api_ledger.json`, flock, git-ignored): every call reserves its worst case first and books the real usage after; caps are $4.50 a day, $85 for the
    sprint, with the negotiator's $2.75 and the brain's $1.75 as daily shares; nothing runs after the credit expires (2026-12-17 7:00 PM ET); a reservation older than 20 minutes (a
    crashed process) is booked, not forgotten. `scripts/set_anthropic_key.py` saves the key from a hidden prompt (chmod 600, other .env lines kept) and verifies it with one cheap
    call; the key is never pasted into a chat. `scripts/set_keys.py` does both the Anthropic and the Google Maps key (format check, masked ...ab12 output, Haiku + Sonnet ping, Geocoding + Street View metadata
    check, `--status` / `--verify`, then `--enable-all` runs the switches in order and stops at the first failure).
  - **`engine/ai_negotiator.py`** (control mode `full_autonomous`, set with `mail_hub.py --auto-mode full_autonomous`, which refuses without a key and runs a live check first; without a
    key the engine behaves exactly like shadow mode): Haiku classifies each inbound reply (13 intents), Sonnet writes the answer, and CODE decides everything that matters. Stage 1 and
    stage 2 see the thread (quoted history cut, e-mails / phones / links redacted), public listing facts and `data/brain/strategy_memory.md`; never our ARV, rehab or ceiling.
    - Silence: opt-out, hostile / legal threat (the sender goes on the do-not-contact list and the operator is alerted), already-stopped senders, dead threads, the Spam folder, human-only
      threads and the sixth autonomous turn on a thread are never answered by the model (the last three go to the approval queue).
    - Numbers: the model's text may contain no dollar figure (checked). A non-binding anchor is appended by code only when the stored record has a verified ARV, a rehab figure and the comp
      basis, the state's own gate accepts a price (Texas / Mississippi inquiry-only never), the thread has had no anchor, and the seller's stated number (it must literally appear in their words)
      is not above the pass line; anchor = 0.70 x ARV - rehab - the target fee, floored to $1,000 and never above 90% of the ask, with the sentence "non-binding as-is range ... subject to a
      written purchase agreement, inspection, and review". A stated number above 0.75 x ARV - rehab becomes a polite pass plus a request for pocket / probate / tired-landlord leads, no number.
    - Claims: no proof-of-funds / cash-ready / pre-approved claim, no "licensed", no binding commitment, no link, no phone but the operator's own (code adds it), no assignment wording the
      other side did not use, no street or price to a buyer, no em-dash; the same checks run again at send time.
    - Escalation: a seller who agrees to terms gets `[READY-TO-SIGN]`, one who asks for a call or our number gets `[CALL-REQUIRED]` (plus a code-written reply with the operator's number):
      the operator receives the numbers, the agent's phone and a word-for-word call script and the thread becomes human-only. "Under contract" gets a backup reply and one code-written
      check-in 7 days later (dropped if anyone wrote since). An attachment alerts the operator and gets a short acknowledgement only.
    - Timing and gates: 12-25 minutes after their reply (`DELAY_MINUTES`, spec V12), inside 8 AM-8 PM ET any day of the week (2026-11-29; was 8:30-6:30), from the owning mailbox, claimed before SMTP, re-checked for a newer message or an operator answer, through
      `send_reply` / `check_reply` (known recipient, do-not-contact, state gate, lint, caps, gap). `check_reply(price_ok=, phone_ok=)` keeps the price-free and phone-free rules for every
      other automatic path. A mailbox under the BOUNCE brake (cold mail) may still answer a live thread; a Google-block pause may not.
    - Any API failure, refusal, truncation, invalid JSON or budget refusal ends the same way: the deterministic draft goes to the operator's approval queue and nothing is sent. A bare
      "Thanks!" (25 characters or fewer) skips the model; anything longer is read by Haiku (a "Thanks, the seller is flexible" is news). `ai_negotiator.TRANSPORT` is the test seam.
    - 6:45 PM ET executive digest `[AI-DIGEST] <date>` (counts, needs-you list, progress, API spend). `mail_hub.py --approvals reprocess ID` puts a queued message back through the engine.
  - **Scheduled manual replies** (`mail_hub.py --reply ... --send-at "YYYY-MM-DD HH:MM"` Eastern; `auto_negotiator.schedule_reply` / `run_scheduled`, state key `scheduled`): non-timing gates are
    checked at scheduling time and again at the send time (8 AM-8 PM reply window, gap, do-not-contact); a newer message from the agent holds it (`[SCHEDULED-HELD]`); a send mails
    `[SCHEDULED-SENT]` with the Message-ID. The daemon sends it on its first pass inside the window, so the Mac must be awake and on power.
  - **`scripts/autonomous_brain.py` now calls the API directly** (Sonnet daily jobs, Opus for the Sunday audit, web search only for the scout and the audit): the model has no file or shell
    tools; the script runs a fixed allow-list of read-only commands itself, redacts e-mails and phones before anything leaves the machine, writes only `data/brain/*` and never lets a
    model-named command run. The old `claude -p` path and the monthly cap are gone (the ledger is the cap). `--check-auth [--live]`, `--budget`, `--tick`, `--install|--enable|--disable` unchanged.
  - **`engine/wi_deal_counter.py`**: Wis. Stat. 452.01(2)(b) (verified 2026-11-28 on docs.legis.wisconsin.gov; (1m) is only the agency-agreement definition) makes five sales in one year or
    ten in five years presumptive evidence of a pattern of sales "whether or not the person owns the real estate". Two rolling counters with hard stops at 4 in 12 months and 8 in 60 months
    (the second is our addition), a deal counts through its anniversary, an unreadable file fails closed, and the send gate refuses all automated Wisconsin outreach at either stop
    (`send_gate.states.WI.principal_deal_limit`; `send_state_gate` dispatches per state). An attorney must confirm what counts as a sale; the presumption is not a safe harbor.
  - **Sniper `--auto-release-clean [--limit N]`** (control `--auto-release-clean on|off|status`, default OFF): after staging, releases only clean candidates (full pre-send gate, not bank-owned / Land
    Bank / government / short sale / partial interest / condo, ratio <= 0.70 with a BOM, 10%+ drop or STALE under $100K, one opener per recipient, not already written to), at most the limit and
    never more than the mailboxes' remaining capacity; the daemon passes it at 6:30 AM ET Tuesday-Saturday only when on, 15 a day at most (2026-11-29; staging still runs daily); the old unconditional `--auto-release` is never passed then.
  - **Cloud package** (`deploy/`, nothing run on GCP yet; target VM `wholesale-engine`, e2-medium 2 vCPU / 4 GB, Ubuntu 24.04, us-central1-a, user `wholesale`; the operator's credits are unverified):
    `gcp_vm_setup.sh` (was `gcp_e2_micro_setup.sh`, now a shim: python3.12, 2 GB swap cushion, America/New_York, dedicated user, venv with only the sender's dependencies, live Gmail probe that
    enables nothing when 993 or both 465 / 587 fail, systemd units, unattended-upgrades left on; `--check`), `sync_to_cloud.sh`
    (stops the Mac services BEFORE copying state, never `--delete`, then renames the Mac plists; `--dry-run`, `--rollback`, `--gcloud`, read-only `--readiness` GO / NO-GO; gcloud is not installed on the Mac, plain ssh works), `cloud_watchdog.py` (Linux watchdog, mails only the operator),
    systemd units for the sender, watchdog and brain (they start only while `data/CLOUD_ACTIVE` exists and `data/MAC_ACTIVE` does not, so the Mac and the VM can never both send),
    `apps_script_fallback.gs` (alerts and DRAFT-only replies, no auto-send) and `README.md`. GCP terms, regions and open ports are unverified: the setup script tests the ports at run time.
  - **Live fixes this sprint**: four Detroit buyer notes released (recipients changed by the operator; the new Tri County and Silver Capital addresses could not be confirmed on the firms' pages);
    `@detroitinvestmentco.com` is on the do-not-contact list after a hard bounce; a Fullerton walkthrough reply is scheduled for 8:05 AM ET from pool2. **Shared scratchpad gotcha**: two workers wrote
    `mutate.py` in one scratchpad folder, one killed the other's harness mid-mutation and a mutation (book $0 instead of the real cost) was left in `anthropic_client.py` until the tests caught it.
    Give every mutation harness its own folder, restore on SIGTERM too, and diff against a hash before trusting a green run.
- **Michigan open-data + listing-text underwriter, 2026-11-28** (`scripts/mi_auto_underwrite.py`, `tests/test_mi_auto_underwrite.py`; no model writes a dollar). Google Maps Platform terms
  (3.2.3: no pre-fetching, caching or storing Google content, no use outside a Google map, no Street View imagery to another service) rule out geocoding, Street View downloads and any
  Google imagery in a prompt, so the script makes no Google request at all; a plain clickable `streetview_url` (a Google Maps pano link built from the open-data centroid) is the only
  Google thing, and nothing ever fetches it.
  - **Flow** per MI queue item (state MI, status queued): the subject parcel is found in the City of Detroit open data by street number + street name (centroid, floor area, year, class,
    unpaid blight tickets, demolition pipeline / contracted / completed layers, recorded sales within 0.75 mi) -> `engine.anthropic_client` (Sonnet, strict JSON schema, effort medium, 1-hour
    cached system block; `--live --batch` = Message Batches at half price, worst case booked at submit and trued up on ingest in the shared `data/brain/api_ledger.json`). The model reads
    the listing's own description and details (contact details stripped), the open-data records and any photos an AGENT e-mailed to us (only `data/attachments/<street>/`, resized locally,
    none = text only). It returns 0-5 condition scores, a rehab scope (light / medium / heavy / gut), a retail flag and a confidence.
  - **Code computes every number**: rehab = scope $/sqft x sqft (+ fixed roof / window / siding items at light / medium scope); the code may raise the model's scope from its own scores, and with no
    photos lifts a light scope to medium unless the model is highly confident, never lowers it; ARV = median $/sqft of valid comps x subject sqft, capped at the highest comp price;
    buyer_max = floor_1000(min(0.70 x ARV - rehab, cash_buyer_max)); opening = min(floor_500(buyer_max - gap), floor_500(0.90 x ask)); ceiling = min(floor_500(buyer_max - smaller gap), ask);
    `lowball_guard` = opening < 0.50 x ask (also `needs_review`).
  - **Valid comp**: class 401, price >= $500 (nominal deeds out), not a bulk package deed (one price on 2+ parcels the same day, counted over every priced candidate), floor area within +/-20%,
    within 0.75 mi, sold <= 18 months (12 preferred when 3+ qualify), at or above a renovated-resale $/sqft floor (the Assessor has no renovation field: a proxy, stated in the code).
  - **`arv_verified`** needs >= 3 valid comps, a parcel on no demolition layer, a listing and model that do not read as retail, a subject matched by street number and ARV <= 1.5 x ask; it does
    not depend on photos. Emergency / open / contracted / completed demolition = `record_state` "demo_kill"; strong retail wording with no distress words in the listing, or a model retail
    reading = "dead_retail"; outside Detroit city (no open data) or fewer than 3 comps = "needs_comps" (no model call, nothing invented); invalid model JSON = the item is left untouched.
  - **Queue writes** only through `national_autopilot.file_lock("queue")` + `atomic_write_json` using `queue_ops` readers / validators, only these fields: comps, arv, rehab, buyer_max, opening,
    ceiling, lowball_guard, arv_verified, record_state, needs_review, streetview_url, uw_source, uw_date, uw_notes. Never id / attorney_cleared / state; an operator-typed ARV is kept
    (`--overwrite-operator`); an item underwritten in the last 7 days is skipped (`--force`). After the write, every item written as demo_kill or dead_retail is put on the hold list with
    `national_autopilot.cmd_hold` (the function `queue_ops.py hold` calls): that is the only thing the script ever adds to the hold list. Default run = dry plan, no network at all.
- **Cloud cutover and comp calibration, 2026-11-29** (`tests/test_national_autopilot.py -k legal_footer`, `tests/test_mi_auto_underwrite.py`, `deploy/`):
  - **The sender, watchdog and brain now run on the VM `wholesale-engine`** (us-central1-a, e2-medium, Ubuntu 24.04, user `wholesale`, key `~/.ssh/wholesale_gcp`). `deploy/sync_to_cloud.sh` stopped all
    three Mac launchd jobs (watchdog, brain, sender), copied `.env` + `data/overnight_drops` + `data/brain` (so the spend ledger travels), wrote `data/CLOUD_ACTIVE` and renamed the Mac plists to
    `.disabled`; both state hashes matched. The repository is private and the VM has no GitHub login, so the code is rsynced from the Mac (tracked files only, never `data/`): after a code fix,
    `git ls-files | rsync --files-from=- ./ wholesale@<ip>:realestateauto/` then `sudo systemctl restart wholesale-autopilot`. `gcp_vm_setup.sh` cannot be piped into bash (`BASH_SOURCE`): scp it. The
    brain's systemd output goes to journald (`journalctl -u wholesale-brain`), not `logs/brain.log`. All five Gmail mailboxes pass IMAP and SMTP sign-in from the VM's Iowa IP. Rollback:
    `deploy/sync_to_cloud.sh wholesale@<ip> --rollback`. The Mac's queue / state files are stale after the move; the VM's are the record.
  - **Legal footers are not facts**: a broker's disclaimer ("... nor create a binding contract until and unless a written contract is signed by the parties") matched the under-contract pattern and
    marked a live listing under_contract, which then made the reply engine draft a backup note to an agent who had only asked how showings would work. `hot_reply_alerts._BOILERPLATE` strips such
    sentences (binding contract, confidentiality, wiring-fraud notices) before `classify_thread_status` reads a reply.
  - **launchd / systemd start with no `.env`**: `scripts/autonomous_brain.py` now calls `core.config.load_dotenv()` first, because `mail_self` takes the operator's address from `SMTP_USER` and the first
    nightly digest died on an empty recipient (the job itself had run and cost $0.08).
  - **Detroit comp selector, calibrated on four operator-verified deals** (live open data, 2026-11-29): the Assessor layer carries no grantor or deed type, so sheriff / land-bank / government / lender
    deals are recognised by the parcel's CURRENT taxpayer (`INSTITUTIONAL_OWNER`); comps are arm's-length class-401 sales within 0.75 mi (1.0 mi when fewer than 6), size within 25%, 18 months, not nominal
    or bulk deeds, at or above the $70 / sqft renovated proxy; the ARV uses the WHOLE valid pool (the queue keeps the nearest 8). Measured mean error on the four deals: median of the whole 18-month pool
    5.8% (bias +4.9%, the choice); the same with a 12-month preference 14.2%; the 75th percentile with no floor 15.5% (bias -15.5%: Detroit pools hold 80-390 sales a house, most at $1-$50 / sqft);
    75th percentile with a $20 floor 9.6%, with $30 17.1% (a cliff); a floor relative to the pool's 90th percentile 14-25%. `ARV_PERCENTILE` (0.50) is the knob; four deals cannot separate 5.8% from
    9.6%, so re-run the calibration when more are verified. Gotcha: the `ARV > 1.5 x ask` verification gate was written for New Jersey; a Detroit fixer at half of its ARV fails it.
- **Detroit gate, 2-4 unit branch, operator marks and the ledger date, 2026-11-29** (`tests/test_mi_auto_underwrite.py`, `tests/test_negotiator_golden.py -k real_day`; 14 of 14 mutations of the new rules caught):
  - **Single family** (`scripts/mi_auto_underwrite.py`, selector unchanged: whole 18-month pool, median, $70 floor): `arv_verified` now needs at least 6 valid comps (`VERIFY_MIN_COMPS`; 3 still
    give a number) and ARV <= 2.5x the ask (`ARV_OVER_ASK`, was the New Jersey 1.5x that rejected normal Detroit fixers). `low_tier_caution` (with `area_ppsf`) is set when the median $/sqft of
    ALL arm's-length sales within 0.75 mi, BEFORE the $70 renovated floor, is under $45 (`area_median_ppsf`; None under 6 sales): a tag, never a haircut (the selector ran about 7.6% high there
    in a 494-resale backtest by another worker; not re-measured here).
  - **2-4 units** (`is_multi_family`: assessor `use_code_description` TWO / THREE / FOUR FAMILY or INCOME BUNGALOW, or a FLAT building style; new parcel fields `use_code`,
    `use_code_description`): ARV = 80th percentile $/sqft of arm's-length 2-4 unit sales within 1.5 mi (size band, 18 months, no renovated floor, at least 6 or `needs_comps` with no model call)
    x assessor floor area, capped at the top comp. ALWAYS `needs_review`, NEVER `arv_verified` (`unit_branch` "multi"; the selector ran about 27.5% high on duplexes). The p80 rule is the
    other worker's recommendation and has no verified Detroit duplex in our own data to check it against.
  - **`--mark "<street>" --state under_contract|dead_retail|off_market --reason "..."`**: the operator's own MLS check (a listing that went pending, or is really a remodeled retail listing)
    flags one unique Michigan item, sets `operator_state`, holds it with the locked hold and the script never re-prices it (`skip_reason`, `write_outcomes`); `--overwrite-operator` is the only way
    past it. **`--reprice`** re-runs the open-data comps and every money rule on each item's SAVED rehab with no model call (cost $0); **`--redo needs_comps`** re-underwrites only the items in that
    record_state. The VM's venv needs `requests` for the open-data client (`deploy/requirements-underwriter.txt`, installed by hand on 2026-11-29; `gcp_vm_setup.sh` does not install it).
    The 2026-11-29 run on the VM: 102 items re-priced at $0, 64 single-family ARVs verified; only 9 of the 32 `needs_comps` items are inside Detroit city (the other 23 are suburbs the City's open
    data does not cover), and the live redo of those 9 cost $0.05.
  - **Ledger**: a live golden replay once booked 72 negotiator calls ($0.70) under the harness's fixed Monday 2026-11-30; they were moved to 2026-11-28 on both ledgers (ts shifted two days under
    the ledger's own lock) so Monday's cap starts at $0. `replay_golden.run_case` already used the real clock for `--live`; a regression test now fails if it ever uses the fixed one.
  - **Thread state**: a thread the operator started by hand (not from the queue) has no state, and the reply engine refuses to schedule an answer to it ("state unknown for this thread: the state
    gate cannot clear it"). Answer such a thread from Gmail yourself or register its state first; never bypass the gate.
- **Monday release timer, primary reserve and the held-deal pool, 2026-11-29** (operational state on the VM, not code; nothing here is in git except this note):
  - `--reserve-primary 3 --until "2026-11-30 09:15"` keeps the primary's automated cap at 0 (cold sends and Touch-2 bumps only; `account_cap` is the one place it is read). The reply engine and
    `mail_hub` scheduled replies never call it, so a scheduled reply from the primary is unaffected (the engine's own 3-minute gap since a mailbox's last real message still applies).
  - `wholesale-release-deals.timer` (a one-shot, Mon 2026-11-30 08:20 ET, systemd unit files in /etc/systemd/system) runs `data/overnight_drops/release_if_clean.py` on the VM: it re-runs the sender's own
    `refusal()` gate on the ids in `data/overnight_drops/monday_release_ids.json` (15 at first, trimmed to 12 on 2026-11-29 at the operator's word; the three removed stay held, one of them
    permanently with `hand_only`, because its listing agent is a buyer-agent route the operator does not want burned) and releases (through `queue_ops.py release`) only those that still pass; it fails closed (nothing released) when Gmail Sent
    cannot be read, and logs to `logs/release_deals.log`. It was timed for Monday on purpose: deals send any day, and a release on Sunday afternoon would have used pool1 / pool3's rolling 24-hour caps
    before Monday morning. `--dry-run [--as-of "2026-11-30 08:20"]` prints what it would release. Cancel with `sudo systemctl disable --now wholesale-release-deals.timer`.
  - **What the held pool really holds** (192 held after the loader's one-item-per-recipient rule): a deal is releasable only if the sender's gate passes (live MX, brokerage match, REO, state gate, no duplicate
    recipient or street). Michigan sniper items also need `sniper.verified_live` (the sniper ran its full live gate only for the first `verify_top` openers of a pull, and staged the rest offline-only: 59 held Michigan items on 2026-11-29), an `arv_verified` single-family record and no operator mark. Indiana /
    Ohio items need the scout's own 70% rule and a brokerage + REO record on file (fail closed). On 2026-11-29 that left 16 items (all Michigan); 14 of them carry `lowball_guard` (our opening would be under
    half the ask). `verified_live` is a coarse filter, not proof: a listing that had gone pending carried `True` (it records that the full gate ran with live DNS, not that the listing was re-read).
    homeharvest is now installed on the VM (`deploy/requirements-underwriter.txt`, 2026-11-29).
  - **`scripts/mi_live_verify.py` (2026-11-29, read-only, `tests/test_mi_live_verify.py`, 12 of 13 mutations caught; the survivor is a redundant status guard)**: re-reads every HELD, still-queued,
    never-live-checked Michigan sniper item from Realtor.com through `engine.homeharvest_provider` (2 s throttle + 3-6 s jitter, a time limit, one request per item), after `robots.txt` was read and allowed
    `/frontdoor/graphql` (unreadable or disallowed = nothing requested). The first 403 stops the run and every later item is `NOT_CHECKED`. A verdict is `LIVE` only when a row for that exact street came back
    plainly for sale (not pending / contingent / coming soon / sold), with no bank-owned / short-sale evidence (`presend_gate.reo_reasons`), AND the sender's own `refusal()` (run on a copy with the hold flag
    cleared, since every item is held on purpose) passes: live MX, brokerage match, state gate, no duplicate recipient or street. The MLS's own wording also counts (`BAD_MLS`: "Active Under Contract",
    "Contingent", "Kick Out", "Hold", "Temp Off Market" ... are never LIVE). No row or any error is `NOT_FOUND` / `ERROR`, never `LIVE`. It changes NOTHING in the queue or the hold list; the verdicts go to
    `data/sniper/live_verify_<day>.json` (chmod 600) and a table that ranks only CANDIDATES (the underwriter verified the ARV: 6+ comps, ARV <= 2.5x the ask, and the record is not dead_retail / no_deal /
    under_contract / off_market), opening-not-under-half-the-ask first, then the smallest shortfall of buyer max to ask; live items with no verified ARV are counted under the table, never ranked
    (the first draft ranked an unverified ARV of 3.6x the ask first). `--ids FILE` re-checks chosen items (held or not, live-checked before or not). Releasing anything stays a separate human decision.
    First run 2026-11-29: 59 held offline-only Michigan items (the earlier "62" was a miscount: one carries the dead_retail mark and 26 more sniper items are hidden by the sender's one-item-per-recipient
    dedupe) -> 56 live, 1 pending, 1 not on the market, 1 refused by the do-not-contact list; only 20 of the 56 had a verified ARV (the rest were unpriced, needs_comps in suburbs the City's open data does not cover,
    or killed). The listing's own private data (`audit.raw` details: "Occupant Type", "Annual Tax Amount") is NOT in the verdict: scan it before choosing (several live candidates are tenant-occupied). `--plan` lists what would be checked with no network. Exclusions (agents or streets kept out of automated outreach) come
    from the git-ignored `data/sniper/verify_exclusions.json` ({"streets": [...], "agents": [...]}), never from code (the public-repo guard forbids live streets in tracked files).
  - **`queue_ops.py set <id> hand_only "<reason>"` plus `hold` is how an item is held permanently**: the sender honours `hand_only`, so `--release` can never auto-send it.
  - **Autonomy upgrades, 2026-11-29** (operator Prompt "5 autonomy upgrades"; `tests/test_national_autopilot.py -k cold_mail`, `tests/test_sniper_auto_release.py`, `tests/test_auto_negotiator.py -k hours`):
    - **Monday's release list is 16 ids** (the four occupied-house items swapped for eight vacant or unstated-occupancy ones that the live check passed; the removed four stay held). The three
      Indiana shells the operator killed are `hold` + `hand_only` ("dead_shell"), so no release can ever touch them.
    - **Cold hours** (`national_autopilot.COLD_HOURS`, `cold_hours`, `window_open`, `next_window_start`): Monday-Friday 8:30 AM-5:30 PM ET, Saturday 8:30-11:30 AM, NEVER Sunday, for every cold first
      touch, partner note and Touch-2 bump (the Gmail sender reputation; a Saturday now holds about 12 sends at the 8-12 minute gap, so the day's cap is not reachable on a Saturday by design).
      `WINDOW_START` / `WINDOW_END` remain only the outer bounds for the health check and digests.
    - **Reply hours** (`REPLY_HOURS`, `reply_window_open`): the reply engine (`auto_negotiator.check_reply`, the `ai_negotiator` pending sends and 7-day check-ins) may answer 8 AM-8 PM ET on every day of the
      week, Sunday included; it must NOT share the cold window (narrowing the cold window had silently closed Sundays to replies until they got their own function). The engine's own delay stays 12-25 minutes
      (the operator's earlier 8-18 was superseded by spec V12), and `tick_auto_negotiator` already polled 8 AM-9 PM seven days a week.
    - **Self-feeding supply** (`bom_price_drop_sniper.auto_release_clean`, control `--auto-release-clean on --limit 15`): Tuesday-Saturday only (`RELEASE_DAYS`; Monday is the operator's own timer, Sunday is closed
      to cold mail), at most `MAX_AUTO_RELEASE` 15 a day (the daemon clamps any larger `--limit`; a hand run may ask for more). New filters on top of the old ones: a killed record (`dead_retail`, `demo_kill`,
      `no_deal`, `under_contract`, `off_market`) or an operator mark (`record_problem`); pending / contingent / "Active Under Contract" wording (`status_problem`, `BAD_MLS`, shared with `mi_live_verify`);
      occupancy (`occupancy_problem`): the structured `Occupant Type` of Tenant / squatter / partial, or remarks / possession / showing fields that say tenant, a non-owner "occupied", Section 8, lease, month-to-month, rented,
      no showings, do not disturb, no access (OWNER-occupied is allowed since 2026-11-29, and so are owner-occupant marketing copy, "unoccupied" and "not occupied"); and the git-ignored `data/sniper/release_exclusions.json` (`{"streets", "agents"}`,
      read by `release_exclusions`; never in code: it holds one agent's listings the operator keeps out and a buyer-agent route the operator protects). REO / short sale / Land Bank / condo / partial
      interest stay out as before.
    - **`llm_mode`** (`mail_hub.py --llm-mode off|shadow|price_free_live|priced_live|status`, control file key in `auto_negotiator_control.json`) stays `price_free_live`: price-free replies go by themselves in the auto
      states, numbers never. To let numbers go (MI / OH / IN / TN only): `.venv/bin/python scripts/mail_hub.py --llm-mode priced_live`; back: `--llm-mode price_free_live`. READY-TO-SIGN, CALL-REQUIRED, THIN-DEAL
      and REVIEW always stay the operator's.
    - **Installing homeharvest on the VM made the daily sniper real there**: before it, the VM's 6:30 AM sniper could not pull; from 2026-11-30 it stages (held) every morning and, Tuesday-Saturday, releases the clean ones.
  - **Autonomy upgrades 2, 2026-11-29 PM** (`tests/test_sniper_auto_release.py`, `test_ai_negotiator.py -k owner`, `test_contract_packet_builder.py`, `test_cleveland_distress_engine.py`, `test_sniper_targets_config.py`):
    - **Clean-release decisions**: NOT `arv_verified` (a real Detroit gem can read about 2.5x its ask); instead deterministic skips: a killed record or the operator's `reo_manual_dc` flag (a REO the operator
      handles by hand as a double close; set with `queue_ops.py set <id> reo_manual_dc true --json`, a boolean: without `--json` the CLI stores the STRING "true"), a Michigan 2-4 unit (`multi_unit_problem`, the Detroit duplex
      comps run about 27.5% high), and an underwritten deal whose `buyer_max` is under $15,000 or under 55% of the ask (`underwater_problem`; no `buyer_max` on record = no verdict, it passes). Owner-occupied houses are
      allowed; `DEAL_FACTS.listing.owner_occupied` (`ai_negotiator.owner_occupied`: the operator flag or the listing's `Occupant Type: Owner`) makes the reply engine ask ONCE, politely, about move-out timing (one line in
      `negotiator_spec.PROMPT_ADDENDUM`; the operator's verbatim spec prompt is pinned by a test and untouched). The flag adds no number to what the model sees.
    - **`Short Sale: Standard` is an ordinary sale** (`_NEGATED`): that one MLS phrase made 34 of 36 "ownership" holds on the first Ohio pass and had held the Indianapolis items; `Short Sale: ThirdPartyApproval` / `Yes` still hold.
    - **`scripts/contract_packet_builder.py`** (wired into `ai_negotiator.packet_ready_to_sign` through `_contract_packet_lines`): the second a seller agrees to a price inside the ceiling the READY-TO-SIGN alert also writes
      `data/ready_to_sign/<deal id>/` (git-ignored, chmod 700 / 600): `psa_draft.md` (one-page as-is agreement: 10 business days of inspection, $500 / $1,000 refundable earnest money (price under / from $150,000) due to the named title company within 3 business days of the Effective Date, seller pays liens and the statutory
      transfer tax, close by `CLOSE_BY` 2026-12-30, "NOT SIGNED"), `disclosure_<ST>.md`, `analysis.md` (comps, rehab tier, assignment vs a no-LLC double close with transactional funding, top 3 buyers) and `summary.txt` (the
      block that goes into the e-mail). It NEVER signs, sends or binds anything (a test fails on any send or signing code): the binding signature is the operator's own act. Statute text is used only where the repo holds it:
      Ohio R.C. 5301.95 and Texas verbatim from `config/statutory_disclosures.yaml` (hash-checked; a failed check = "TEXT NOT AVAILABLE", fail closed), Indiana's exact sentence and name lines from the send gate, Wisconsin 710.13
      as a labeled paraphrase of the repo's notes, Michigan's assignment disclosure plus Seller Disclosure and pre-1978 lead-paint CHECKLISTS (not statute text), and Alabama 8-42-2: the packet says the text is NOT on file and
      invents none. The Michigan UETA citation in the operator's brief (MCL 450.844(b)) was NOT verified and appears nowhere. Every rate in the double-close table is labeled with its source: funding 1.5% of the first purchase
      (the operator's note for the transactional lender listed in `docs/nj_closing_team.md`), a flat second settlement, and APPROXIMATE transfer-tax rates from general knowledge (not verified; title confirms). Buyers: Detroit
      leaderboard CSVs by ZIP (`data/detroit/buyer_leaderboard_*.csv`, copied to the VM by hand: git-ignored data) then the buyer queue by market. A failure to build is a line in the alert ("PACKET NOT BUILT"), never a stopped alert.
    - **`scripts/cleveland_distress_engine.py`** (read-only; Top 25 private absentee-LLC targets): ONE layer carries owner, mailing address, tax delinquency and violation counts together, the City's "Property Insights Dataset"
      (`Parcel_Analytics_(PUBLIC_DRAFT_)` FeatureServer on services3.arcgis.com, 162,816 parcels); violations (`Complaint_Violation_Notices`) and condemnations (`Current_Condemnations`) join by parcel number; liquid ZIPs are
      measured from the layer's own company purchases, not guessed; 100-point score (condemnation 20, open physical violations 20, tax delinquency 20, absentee 20, entity 10, liquid ZIP 10). It never requests the portal host
      (robots `Crawl-delay: 60`); services3.arcgis.com answers robots.txt with HTTP 403 (an API gateway), which the engine reads as "no restrictions" per RFC 9309, the Detroit engine's stance: `--strict-robots` makes it refuse
      instead. Output: `data/cleveland/targets_<date>.csv` (git-ignored). Limits: "open" is the City's flag, not a court record; several condemnations are years old and the layer has no demolition check; county market values
      are not our value; no pre-foreclosure or Board of Revision data, no Secretary of State lookup.
    - **Metro coverage** (`config/sniper_targets.yaml`, 107 ZIP targets, `max_minutes` 60): added Cleveland, Dayton, Akron, more Columbus and Cincinnati, and Birmingham AL (the ZIPs are the investor areas of each metro from general
      knowledge, not from data in this repo). The first Cleveland / Columbus pass staged 80 openers HELD (6,004 listings pulled, no refusal, about 3 minutes). Alabama's statutory text is not on file: the price-free opener only.
    - **`mi_live_verify.py` writes one results file per run** (`live_verify_<day>_<HHMMSS>.json`): a one-item re-check had overwritten a 32-item result.
    - **The brain's Opus audit cost $0.73 against a modeled worst case of $0.40**: its input was 127,760 tokens, above the 100,000-token long-prompt tier (`anthropic_client.LONG_PROMPT_TOKENS`), which the worst-case model priced
      at the standard rate. The audit is weekly and inside every cap; trim its input or model the long tier before adding more Opus jobs.
- **Executive rulings, telemetry ledger, POS suburbs, dual-exit scaffolds, 2026-11-29 PM** (`tests/test_telemetry.py`, `test_autonomous_brain.py` bottom, `test_sniper_auto_release.py` bottom, `test_cleveland_distress_engine.py`, `test_rental_yield.py`, `test_train_spatial_avm.py`):
  - **Rulings**: `llm_mode` stays `price_free_live` until the operator's own "GO" (the flip to `priced_live` is his call, Monday 2 PM ET at the earliest); `full_autonomous` stays (OPT_OUT / POF / UNDER_CONTRACT are NOT sent back to manual review: the Opus audit's recommendation #3 was rejected).
  - **Weekly audit input trim** (`scripts/autonomous_brain.py`): the audit's one call billed 127,760 input tokens on 2026-11-29 (ledger: $0.7294, which equals $4/M x 127,760 + $20/M x 10,918, i.e. the repo's flat Opus price; whether the API charged a long-prompt surcharge on top is NOT verified, `anthropic_client.py` has a long tier for Haiku only). The script's own data cap was 60,000 characters, so the rest came from the web-search results (the scout, with at most ~16K characters of data, billed 52,596 tokens the same way). Fix: the audit has NO web search (`web=False`; only the scout keeps it), reads a KPI digest computed in Python (`kpi_digest`: send log, bounce events, approvals, queue; counts only), the telemetry summary (read-only command `engine/telemetry.py --summary`), a short sender status and 1,200-character notes, with `context_chars` 36,000, `memory_chars` 6,000 and a hard guard `max_input_tokens` 28,000 (estimated at the client's conservative 1.5 characters per token; `run_job` refuses with an `InputTooLarge` note before calling). Measured on deliberately oversized data: 21K characters, ~15K conservative tokens (real ~7K); the old shape was 52K characters before any web results. The note's header now prints the billed input tokens, so next Sunday's number shows whether it held.
  - **`engine/telemetry.py`**: append-only SQLite `data/telemetry.sqlite` (git-ignored, chmod 600; triggers abort UPDATE / DELETE; `record()` never raises; `WHOLESALE_TELEMETRY_DB` / `WHOLESALE_TELEMETRY=off`; conftest points every test session at a scratch file). Columns: event_ts, event_type (send, bounce, opt_out, reply, net_floor, offer, ready_to_sign, escalation), deal_id, thread_key (hash of the normalized street), mailbox_id, state, county, channel, script_variant, distress_segment, exit_track, smtp_code + detail / source (live | backfill) / dedupe_key (UNIQUE: re-reading a message or re-running the backfill adds nothing). No address, phone, name, message text or amount is stored (a seller number is recorded only as `ratio_to_ask`). Hooks: `national_autopilot.commit_sent` (send), `record_bounce` (bounce with SMTP code and the mailbox that sent), `poll_inbox` (reply, opt_out) and the Google Voice STOP, `auto_negotiator.log_reply` (send, `reply:<scenario>`) and `queue_for_approval` (reply, net_floor on PRICE_FLOOR, opt_out), `ai_negotiator.log_event` / `_route` (reply, ready_to_sign, escalation, opt_out on a stop, offer on a sent number, net_floor). `python -m engine.telemetry --report | --summary | --backfill [--dry-run] | --verify`, also `national_autopilot.py --telemetry-report` and `mail_hub.py --telemetry-report`. `county` is not derivable offline (queue items carry city and ZIP): it is empty unless an item carries one. Reports read through a read-only connection and never create the file.
  - **OH point-of-sale suburbs** (`bom_price_drop_sniper.OH_POS_SUBURB_BLOCK`, `oh_pos_suburb_problem`, release code `oh_pos_suburb`): East Cleveland (also ZIP 44112), Cleveland Heights, Shaker Heights, Euclid, Garfield Heights, Maple Heights, Bedford, University Heights and South Euclid are never auto-released; Cleveland proper and Columbus stay open. The list is the operator's and UNVERIFIED against each ordinance, exact-match on the listing's city (Bedford Heights, Warrensville Heights and other Cuyahoga suburbs are not on it). Held items are not touched in the queue; the block only stops the daily clean release.
  - **Cleveland engine** (`scripts/cleveland_distress_engine.py`): robots strict by default (any 4xx / 5xx / timeout refuses, exit 3); `--lenient-robots` is the opt-out; `--source bulk` (default) reads CSVs in `data/cleveland/bulk/` (git-ignored; Hub download API on data.clevelandohio.gov, whose robots.txt allows `/api/` with Crawl-delay 60, and hub.arcgis.com). Only the Property Insights file is fetchable under strict; the violations and condemnations files live on services3.arcgis.com (robots.txt HTTP 403), so a full 100-point run needs those two downloaded by hand or `--lenient-robots`; `--parcels-only` runs strict end to end (score capped at 80, labeled PARTIAL). Cuyahoga County publishes parcel layers only.
  - **Rental-yield head** (`engine/rental_yield.py`, `config/rental_yield.yaml`, wired into `scripts/mi_auto_underwrite.py` as non-binding fields `rental_buyer_max`, `rental_notes`, `exit_track_hint`): `min(0.78 x ARV, NOI / 0.09) - rehab - $3,000 per unit`, taxes at the post-sale (uncapped) millage x SEV, 47% opex excluding taxes by default (`opex_includes_taxes`). Rent comes from a HUD SAFMR ZIP table the operator-side worker supplies later (`data/hud/safmr_fy2027.csv`, validated by `load_safmr`); with no table the head says `no_safmr_table`. Every assumption is "operator-supplied, unverified"; the Detroit millage in the file is a PLACEHOLDER (0.080) and every result carries `placeholder:millage` until it is replaced; SEV is read only from a queue item's `sev` key (the Detroit parcel query does not fetch it), so the ARV x 0.5 fallback applies for now. HUD SAFMR is a payment standard, not a market rent. It never changes opening, ceiling, buyer_max, arv_verified or lowball_guard.
  - **`scripts/train_spatial_avm.py`** (scaffold, wired to nothing): municipal-coordinate (no Google) spatial kNN same-unit-class features, H3 cell (grid fallback), separate SFH / 2-4 unit LightGBM quantile heads with split-conformal intervals, `--plan` / `--train --csv` / `--selftest`; imports lazily; pins in `deploy/requirements-avm.txt` (never in `requirements-cloud.txt`). Selftest on 2,200 INVENTED sales gave 73% / 71% raw and 80% / 76% conformal coverage (nominal 80%): synthetic only, nothing here says anything about Detroit accuracy; the real-data path was never run.
- **P0 patch, 2026-12-01** (`tests/test_p0_patch_1201.py`): (1) a stop request is recorded on the ONE global list and SAVED before any alert, queue row or draft (`national_autopilot.suppress_global`, `is_suppressed`; e-mail poller, Voice path and the reply engine): a Voice "stop" (attributed or not; `is_opt_out` also reads a short last line such as "Send it.\nStop") raises no `[CALL-NOW]`, an address already stopped never raises one again, a hard / block bounce is saved at once, and the operator's own numbers (`hot_reply_alerts.OPERATOR_PHONES`, plus env `OPERATOR_PHONES`) are never extracted as counterparty contacts. `engine/gv_bridge.py` belongs to the retired cloud desk, not the live sender. (2) The classifier strips the signature block (`hot_reply_alerts.strip_signature`) before any regex, so a broker's credentials never read as TITLE_LIEN; "what is your best offer?" is `PRICE_REQUEST` (operator decides, price-free template), not PRICE_FLOOR; each conversation (mailbox + sender + house) keeps ONE pending draft: a newer inbound supersedes the older one and a manual Gmail reply supersedes it (`invalidate_stale_drafts`). (3) `send_state_gate.blocked_reason` fails closed on an empty / missing / "US" state for anything naming a property (a pure buy-box note with no street or listing reference still passes); the reply path always calls the gate; Texas LOIs / terms carry `TX_PRECONTRACT_LINE` ("holds no interest today") unless `state_rules.acquisition_executed` (contract date, contract stage or `contract_executed: true`). (4) `tick_poll` writes `accounts[<id>].last_auth_read_ok` only after a successful authenticated read and counts consecutive failures; `--status` prints `health: RED: ...` and `mailbox_reads`, and `deploy/cloud_watchdog.py` flags `mailbox-auth:<id>` (2+ failures) / `mailbox-stale:<id>` (no good read for 25 minutes in the poll window) even while the daemon's attempt stamp is fresh.
- **Dec 2 SMS pack and the earnest-money policy, 2026-12-02** (`scripts/export_sms_pack.py`; `tests/test_contract_packet_builder.py`): the pack reads
  `data/dec2_verified_ready.json` (git-ignored, like `state/` and `logs/`), drops SIGNED_DEALS_ONLY buyers, flags the operator's warm listings (stored as hashed
  street keys: no live street in tracked code) and any street with a thread-ledger mark or a prior e-mail as SKIP_COLD_ALREADY_ACTIVE, checks net-new against the
  local send records, queues and stop lists, and writes `state/sms_copy_paste_pack.md` (texts the operator sends by hand; Indiana lines from
  `send_state_gate.disclosure_lines`, every text through `blocked_reason`) and `state/email_ready_export.json`. The PSA draft's earnest money
  (`contract_packet_builder.earnest_money`, the operator's funded Dec 2026 policy) is $500 under a $150,000 price and $1,000 from $150,000, due to the named title
  company within 3 business days of the Effective Date and fully refundable during the 10-business-day inspection; `engine.contracts.deposit_for` is still the New
  Jersey LOI deposit, and `ai_negotiator.TERMS_TO_WRITE` (the terms line of the
  [READY-TO-SIGN] alert) says the same; the operator's pinned verbatim spec (`negotiator_spec`) still says "prompt deposit after review".
  `data/dec2_seed_pack.md` is git-ignored too. An explicit stop goes on the global list with `national_autopilot.suppress_global` (a reason code, never the
  contact in a tracked file); the VM is the live sender, so it needs the same entry there.
- **24/7 Mac runner, zero duplicate sends** (operator 2026-12-02: the cloud VM is stopped, $0/month on this MacBook;
  `tests/test_runner_hardening.py`). This replaces the daemon rules above wherever they differ.
  - **Install**: `deploy/install_mac_runner.sh install` (launchd `com.maharsh.wholesale`, template `deploy/com.maharsh.wholesale.plist`, KeepAlive,
    60 s throttle, wrapper reads `.env` without `source`, structured rotating `logs/mac_runner.log`; also `uninstall` / `status` / `run`). It
    stops the legacy `com.khatri.wholesale.national` job and enables the Mac watchdog. **It refuses while `data/CLOUD_ACTIVE` exists** (the VM's
    bounces and stop requests would be lost): first `deploy/sync_to_cloud.sh --rollback`; `--adopt-local-state` only if the VM is gone.
    `ownership_block()` also stops every send on the machine that doesn't own the queue.
  - **One writer**: `state/writer.lock` {host, machine, pid, git_sha, started_at_utc, heartbeat_utc, token}, taken and checked under an flock. A live
    runner is never displaced (whatever its heartbeat says); a dead / reused pid or another machine's stale lock is taken over; every send
    re-verifies the lock right before SMTP.
  - **Regimes**: business = Mon-Sat 8:30 AM-6:00 PM ET (poll all mailboxes every 5 minutes; cold mail only inside the narrower `COLD_HOURS`, which are
    unchanged); off = nights and Sundays (no cold SMTP, poll every 15 minutes). Replies keep 8 AM-8 PM.
  - **Sleep / restart**: a clock jump, a gap over 10 minutes since the last cycle, or a first start sets a 3-10 minute settling pause; each mailbox
    sends only after its inbox was read since waking; auto and scheduled replies go one per pass for an hour. `caffeinate -i -s` only on AC
    power; a closed lid still sleeps the Mac.
  - **Hooks** (optional, own processes, never block sending): `brain_30m`, `emd_check` (business), `enrich`, `queue_refill` (off-hours),
    `brain_strategy` (10:00 PM and 5:30 AM). A module among `ceo_negotiator`, `ceo_research_tools`, `emd_tracker`, `executive_digest`,
    `public_data_enricher`, `free_lead_sourcing` takes part by defining `RUNNER_HOOKS = {"kind": fn(now)}`; or set `RUNNER_HOOK_<KIND>="scripts/x.py --flag"`
    in .env. None configured = nothing runs (the old brain timer is not re-enabled by default: it spends API credit).
  - **Outbox** (`data/overnight_drops/outbox.json`): PENDING_SEND is on disk before SMTP, for cold sends and replies. A refusal is CONFIRMED_FAILED; a
    timeout / dropped line is AMBIGUOUS_PENDING: never retried, never from another mailbox, nothing else to that person or house until Gmail Sent
    (that mailbox, exact Message-ID) settles it (found = sent; not found after 4 looks over 2+ hours = failed; unreadable = still in doubt).
    `mail_hub.py --outbox [--reconcile]`.
  - **One stop list**: `suppress_global` writes the ledger on disk under the state lock; `save_state` only ever grows suppressions (only `--undnc`
    removes); re-read right before every SMTP DATA and every draft; Gmail dot / +tag spellings are one person. DSN: 550 5.1.1 / 5.4.1 = permanent
    global quarantine; 5.2.2 / 4.2.2 full mailbox = `bounced_full` + 7-day `backoff`, never counted toward a pause.
  - **One identity per house**: `state|county-or-zip-or-city|address|unit` (`telemetry.canonical_property_id`) stored on each send record with parcel_id /
    geoid when known; telemetry `thread_key`, thread-status marks, Touch-2 one-per-house and the duplicate guard use it, so the same street
    elsewhere never collides (older records keep street keys). Replies route by In-Reply-To / References first, then the sender's one house, then a
    street named; two possible houses are never guessed (no automatic send). Fixed: a Touch-2 / reply Message-ID used to map to the agent's latest
    house. "read N matched 0" in the engine log meant re-reading processed mail; the counts now say `already_processed` / `unmatched`.
  - **Fail-closed state** (`engine/safe_state.py`): every write keeps `<file>.bak` + `.bak.sha256`; a damaged file is moved to `.corrupt.<time>`, restored
    only from a checksum-verified backup (stop-list addresses salvaged), else `StateCorrupt` stops the cycle; RED push; cold mail waits 30 minutes
    after a restore (a restored partner file holds partner notes only).
  - **Phone + dead-man's switch** (`engine/push_notify.py`, .env `NTFY_TOPIC`, `HEALTHCHECKS_PING_URL`): pushes only for RED failures, hot replies /
    competing-offer deadlines, [READY-TO-SIGN], and `emd_kill_switch(deal, 7|8)` (nothing calls it until an EMD tracker does); every push is scrubbed
    of e-mails, phones, street addresses and dollar amounts (ntfy.sh is public) and deduped in `state/push_ledger.sqlite`. The runner pings ok every
    5 minutes while every mailbox reads, `/fail` otherwise; both watchdogs push RED and ping `/fail`; the Mac one now has the cloud one's
    `mailbox-auth` / `mailbox-stale` checks.
  - **Status**: `national_autopilot.py --status` (one table per mailbox; `--json`, `--now`) and `autopilot_watchdog.py --status`.
  - A queue item carrying an `email_verdict` other than SAFE_TO_EMAIL is held.
  - Tests: conftest points ownership markers, push and the lock at scratch paths and turns push off.
- **CEO brain, 2026-12-02** (`engine/ceo_negotiator.py`, `ceo_research_tools.py`, `emd_tracker.py`, `executive_digest.py`; `tests/test_ceo_brain.py`):
  - **Budget** (`engine/anthropic_client.py`, replaces the earlier caps): $5.50 a day, negotiator $3.25 / brain $2.25, $92 sprint, cutoff 2026-12-17 6:30 PM ET; after it only
    with `AI_ALLOW_PURCHASED_BALANCE=1` (cap $8.82). `AI_PRIOR_SPEND_USD` counts promo credit spent on another machine's ledger. Hard wall-clock deadline per request.
    `model_for`: Haiku for extraction and routine, Opus only for underwriting critique, counter strategy, priority shifts, strategy review. Other people's text goes in
    `untrusted()` tags.
  - **Hooks**: Claude 1's runner imports the engine modules (`brain_30m`, `brain_strategy`, `emd_check`); `scripts/autonomous_brain.py` keeps matching wrappers and its five jobs.
    Nothing runs while the runner isn't installed.
  - **Negotiator**: facts need an exact quote; one draft per conversation; asks only unknown, never-asked facts; no bare acknowledgment; money, offers, contracts, calls and
    questions are the operator's. No-wholesaler / no-assignment-without-a-working-double-close / REO / floor above ceiling / opt-out = ARCHIVED_DEAD.
  - **Auto-send is OFF** until `state/ceo_control.json` is `{"auto_send": true}`, and only while the mail engine is in shadow_approval (one sender per thread), through
    every `check_reply` gate. The negotiator's EMD wording is "within three business days", never an amount.
  - **Dispo surge** only stages buy-box notes (area name only, state gate, never sent). A buyer demand gap is a written recommendation: software does not re-split the send queue.
  - **EMD**: `state/emd_ledger.json` ($1,500 capital, $1,250 pool); Business Day 7 and 8 noon push unless the buyer's assignment AND non-refundable deposit are both
    confirmed; the notice is pre-staged, never sent. `python -m engine.emd_tracker --open|--confirm|--close|--status`.
  - **Research**: caps per month in `state/research_usage.db` (RentCast 45 hard; 2 per deal). Portals, people-search sites and action links are never fetched. Provider
    request shapes are unverified live.
- **Ohio / Indiana acquisition engine, 2026-12-02** (operator mission for this session: Cincinnati / Hamilton OH, Columbus / Franklin OH, Indianapolis /
  Marion IN at $0 data cost; `engine/public_data_enricher.py`, `engine/free_lead_sourcing.py`, `scripts/import_research_pack.py`, `config/pilot_policy.yaml`; tests
  `test_public_data_enricher.py`, `test_free_lead_sourcing.py`, `test_import_research_pack.py`, `test_pilot_policy_dec2026.py`, `test_docuseal_filler.py`):
  - **Pilot policy** (`config/pilot_policy.yaml`, chosen by the top-level `pilot_policy:` line of `config/state_profiles.yaml`, so the send gate's `states:` are
    untouched; read and checked by `quant_pricing.pilot_policy()` / `pilot_policy_problems()`, and a broken file falls back to the built-in copy, never stopping the
    sender): `dec_2026_funded_sprint` = refundable EMD (`offer_math.pilot_emd`: $500 under $150,000, $1,000 from it, due in 3 business days, refundable through the
    10-business-day inspection, kill switch on business day 8), $1,500 capital, a $2,500 fee floor and a fee target of 5% of the buyer max held to $3,500-$8,000,
    a 14-21 day close, reach of at least 70%, the three markets' ZIPs, the listing screen ($60K-$230K, 45+ days or a price cut, 1-4 units, no institutional
    seller), the data budgets, the queue depth and the pacing plan.
  - **Dual exit** (`offer_math.dec2026_dual_exit`): flip = 0.70 x the ARV after the FRED velocity haircut (`quant_pricing.pilot_velocity_haircut`, at most 5%) and
    a 5% flood haircut when the parcel is flagged, less rehab; rental = min(0.78 x ARV, NOI / 0.09) less rehab and $3,000 a unit, on HUD FMR rents (8% vacancy,
    47% operating costs, taxes separate, flood insurance when flagged); the buyer max is the larger exit and the contract leaves at least the fee floor. Deed
    costs (`quant_pricing.closing_drag_2026`, `double_close_costs`; every rate with its source under `closing:` in the policy): Ohio's conveyance fee (state 1 +
    county up to 3 per 1,000, the seller pays; R.C. 319.54, 322.02, 319.202) and recording (R.C. 317.32; the dealer exemption is not relied on, so a double close
    pays both deeds), Indiana's $20 sales-disclosure form fee and Marion's recording and endorsement fees (no transfer tax), Michigan 0.86% (MCL 207.525 / 207.504).
    A double close is funded by CLOSED Title at 0% where the deal qualifies, else 1.5% of leg A (operator-supplied, not verified).
  - **Hard blocks** (`offer_math.pilot_block_reason`): bank / lender (REO), land bank, institutional single-family landlords, iBuyers, government and receivers by
    owner-name patterns in the policy; REO / short sale / auction / receivership flags or words in the listing (negation-aware); parcels in the git-ignored
    `state/blocked_parcels.json` (env `PILOT_BLOCKED_PARCELS`). An unreadable list blocks every parcel (fail closed), and the importer and both hooks then hold
    rows back for a retry instead of quarantining them.
  - **Public data** (`engine/public_data_enricher.py`, cache `state/public_data_cache.db`: 14 days, errors never cached, mode 600): Census geocoder (one-line and
    batch), Hamilton CAGIS parcels, Franklin Auditor parcels (the owner's own mailing lines only: the tax-bill mailing fields can be a servicer's), Cincinnati
    code violations (Socrata), Columbus code enforcement, Indianapolis tax-sale and MapIndyProperty layers, HUD FMR / SAFMR (token; the SAFMR CSV is written only
    under state/ or a temp folder), FRED velocity series. Robots: strict by default; a 404 / 410 means "no rules" only for the five public GIS hosts; keyed APIs
    skip robots; hazards.fema.gov is never requested (its robots.txt disallows /arcgis), so flood is the parcel's own flag (Franklin) or "unknown", and the Living
    Atlas copy only on an operator opt-in (`LENIENT_403_OPT_IN`, empty). RentCast (`enrich_hot_reply_avm`) only for a Stage-2 hot reply, through the one monthly
    counter in `state/research_usage.db` shared with `engine/ceo_research_tools.py` (45). Hook `RUNNER_HOOKS["enrich"]`: up to 40 queue items with no public data
    or data older than 14 days, written under the queue lock; a hard block adds a hold needle (never a `skip`).
  - **Lead sourcing** (`engine/free_lead_sourcing.py`): homeharvest pulls per market ZIP (robots-checked; a Realtor.com refusal pauses the provider across
    processes through `state/lead_sourcing_state.json`), the pilot screen, a retail check (a listing that reads finished is not_viable before any lookup),
    enrichment, block check and dual-exit underwriting on the comps ARV below (only a viable deal is appended),
    then the agent's e-mail: the listing's own, else Hunter (only an address seen on a public page, provenance "found", score 70+, 45 searches a month), else
    Serper (an address whose local part spells the agent's full name, on the listing office's own domain or free webmail; 300 a month). Apify runs only actors in
    `ALLOWED_ACTORS`, which ships empty, inside $4.50 a month for the whole account (no Zillow / Redfin / Google Maps scraping). `engine/email_verifier.py` (unchanged)
    routes: SAFE to the deal queue, unheld (the sender re-checks every gate), CATCH_ALL / unverified with a phone to `state/sms_copy_paste_queue.json` (texts the
    operator sends by hand), INVALID to `state/quarantine.json` (scope "address" closes the agent, "listing" only that house). `refill(now, target_depth=40,
    max_new=15, live=)` counts eligible depth with the sender's own `refusal()` plus its pre-send gate even before 8:30 AM. Hook `RUNNER_HOOKS["queue_refill"]` =
    `apply_pacing`, then a live refill inside 25 minutes, one line of counts.
  - **Comps ARV** (the refill's after-repair value: `comps_arv` / `screen_comps` / `SoldComps`, calibrated 2026-12-02 on 958 live sold rows and 267
    candidates in six pilot ZIPs): the Realtor.com estimate and the county market value are AS-IS figures (the estimate ran at a median 1.01x the ask, so
    the first live refill found 43 of 45 listings not viable and appended none) and are never the ARV. Sold comps: the house's own ZIP (one paged pull of
    up to 600 rows, 200 a call, cached 3 days in `state/lead_sourcing_cache.db`), the market's other ZIPs already on hand at no cost, and, only when the
    own ZIP was read and left no value, at most 2 neighbouring ZIPs where this run saw a listing within 2 miles (4 a run; 16 sold pulls a run in all). A
    comp: residential, same unit class and state, not the house itself, sold in 180 days, $40K-$2.5M, $25-$850 a sq ft, 400+ sq ft within +/-25%,
    within 1.0 mile (0.5 first), no package deed (one price and date on 2+ nearby or public-record rows), no lot, teardown or new build, IQR-trimmed.
    ARV = the median $/sq ft of 3+ RENOVATED comps (finished wording, negation-aware: "needs a full rehab", "not move-in ready", a distress word or
    "investor" cancel it) x the living area, else the 70th percentile of 5+ comps (MLS closings alone when 5+ survive the trim), else needs_comps; held
    to 1.2x the comps' median area, the highest comp used, the highest of 5+ sales within half a mile when the value came from farther
    (`local_market`), and 2.5x the ask (a value the comps put there is needs_comps, for the operator). 2-4 units (by type, words such as "up and down
    units" / "two-flat", or a county two- / three-family class) and a house with no stated living area are needs_comps. Leave-one-out on 195 real
    renovated resales: -2.3% median bias, 11.2% median error; on the probe's 267 candidates 28 viable, 84 retail, 50 needs_comps (the estimate made
    9 viable). Rehab is now the binding risk: 98% of candidates get the medium $35 a sq ft floor. Items keep the method, counts, caps, the as-is
    estimate and the 3 nearest comps inside `underwriting` only (never a top-level `arv_verified` / `comps`, so no number reaches an agent by
    itself). Provider: one sold page = one homeharvest call (a suggestions lookup + one search page), so a full pull is up to 6 Realtor.com requests
    and a refill at most about 96 for comps; a 429 stops the process, 2 failures in a row stop it, a 403 pauses it across processes; homeharvest sends
    its own browser headers (the existing Realtor.com terms caveat). Refill counts add arv_comps, retail, sold_pulls, sold_cache_hits,
    sold_neighbor_pulls, sold_failed, sold_incomplete, sold_skipped (exception names only).
  - **Pacing** (`apply_pacing` / `pacing_status`, `scripts/queue_ops.py pacing [--apply | --dry-run] [--json]`): the primary stays reserved (a 7-day
    `primary_reserve.json` of the sender's daily cap), pool2 / pool3 get an "auto-pacing reply-only ... hard bounce" hold in `mailbox_holds.json` while their 7-day
    hard-bounce rate is 2% or more (the reply engine still answers) and lose it when the rate drops; only holds with that prefix are ever removed. The 18 a day
    (pool1 / pool4), 12 ramping to 18 (recovered pool2 / pool3) and the pool5+ warm-up (3, 5, 10, 15, 20, 30 over 14 days) are reported, NOT enforced:
    `national_autopilot.account_cap` would have to read them.
  - **Touch 1** (`touch1_listing_body`, also the sniper's opener through `shared_touch1`, with the sniper's own copy as the fallback): Indiana's statutory lines
    first, "I'm an individual investor buying <street> as a principal, unrepresented and not an agent. I can sign quickly: 10-business-day inspection, 14-21 day
    close.", four numbered questions (vacant or estate / probate; roof, furnace and water-heater ages, photos or a video; what the seller needs to net in cash; a
    double close through an investor-friendly title company), the Ohio R.C. 5301.95 note on an Ohio house, the sniper's sign-off. No dollar figure, EMD or
    assignment wording: the sender's `copy_problems` refuses "$", "earnest", "deposit" and "assign" in a cold body, so the EMD terms go in the hand-sent texts
    (`export_sms_pack`) and the LOI / PSA. A buyer's Touch 1 asks for the buy box, with the policy's price band only where the state allows a price.
  - **Importer** (`scripts/import_research_pack.py`; `--dry-run`, `--offline`, `--live-check`, `--max-lookups 30`, `--add-buyer JSON`, `--buyers-file`,
    `--suppress-phone` / `--suppress-email` with `--reason`, `--json`): reads `data/dec2_verified_ready.json` and `data/dec2_wave2_pack.md` when present (both
    git-ignored); SAFE listings (net-new, inside the listing screen, one live listing lookup each) become "RP-" deal items, SAFE STANDARD buyers become partner
    items, both appended unheld after the sender's `refusal()`; SIGNED_DEALS_ONLY buyers never enter a queue or the registry; CATCH_ALL rows become texts. Buyer
    registry `state/verified_buyers.json` (what `ceo_negotiator.load_buyers` reads; a bounce keeps the buyer and drops only the dead address); ledger
    `state/research_pack_import.json` (hashed keys and outcome codes) makes a rerun add nothing. An underwritten listing that is not viable at the pack's
    conservative ARV is still appended: Touch 1 has no price, and the agent's answer to "what does the seller need to net?" decides.
  - **DocuSeal filler** (`contract_packet_builder.fill_docuseal_docx`, `--docx --deal-json PATH`): fills the operator's templates in `templates/docuseal/` (01 Ohio
    disclosure, 02 as-is purchase agreement, 03 assignment, 04 cancellation / EMD refund, 05 JV) for the Buyer / Assignor / Venture Partner tags and checkboxes,
    strips the tag braces, leaves signature and date lines blank and writes only under `state/packets/`. Template 04 says "Day-8 kill switch" on a seller-facing
    notice: reword it before use.
  - **Where it runs**: the two hooks run only where the runner runs AND these modules exist. At 3:56 PM on 2026-12-02 the live sender moved to the Oracle VM
    (`data/CLOUD_ACTIVE` "oracle-ashburn-live", ssh `wholesale-vm`), which does not have these files, so none of this runs in production until it is deployed
    there. The first staging run (the night of 2026-12-02) wrote the Mac's copy of the queues only: the Dec 2 pack gave 6 deals and 5 buyer notes,
    unheld (all 6 deals not viable at the pack's conservative ARV low end; appended because Touch 1 has no price), 20 texts, 10 verified buyers (22
    registry rows), 9 blocked, 16 already contacted, 1 needing verification; the comps-ARV refill then added 2 viable Columbus deals and 2 texts (60
    listings pulled, 20 retail, 20 priced from comps, 4 sold pulls, 112 s). Those 13 items are also in the git-ignored
    `data/overnight_drops/vm_handoff_20261202_{deals,partners}.json` for `scripts/queue_ops.py append FILE --queue deals|partners` on whichever
    machine sends.
- **Tests never touch Gmail**: tests/conftest.py points IMAP at a closed local port (WHOLESALING_IMAP_HOST / _PORT),
  and tests/test_gmail_autopilot.py serves messages from a fake IMAP connection and records sends on a fake SMTP.

- **Production go-live, 2026-12-03** (`tests/test_plain_outbound_copy.py`, `test_runner_hardening.py`). The live system is the Oracle VM
  `wholesale-vm` (`~/realestateauto`, no git there); the Mac keeps `data/CLOUD_ACTIVE` and never sends.
  - **Ship code with `deploy/sync_to_cloud.sh wholesale-vm --code-only`, then restart the service.** Never copy `data/` or `state/` onto a VM that owns
    the queue: on 2026-12-03 such a copy replaced five days of live history (37 sends and a stop request, rebuilt from the outbox, `.bak` files, Gmail Sent
    and a re-read of the inboxes). The script now refuses without `--overwrite-vm-state`, and ownership markers are git-ignored.
  - **History high-water mark** (`~/.wholesale_highwater.json`, outside the repo): a send history that went backwards stops cold mail
    ("history-rolled-back" push) until recovered or `national_autopilot.py --accept-state`; every stop request in the mark is put back on load.
  - **Copy** (supersedes every older "no more" / "Reply STOP" rule above): a cold commercial e-mail keeps the postal line and one sentence
    (`human_copy.OPT_OUT_LINE`: "If you'd rather I not email you again, just let me know."); replies in a live thread and texts carry no opt-out line or
    footer. STOP / UNSUBSCRIBE / CANCEL / QUIT / "please don't email me" still suppress silently. Older queued bodies are rewritten at send
    (`clean_footer`). `outreach.signature_brand` puts the trade name under the first name; contracts and statutory lines keep the legal name.
  - **Texts** (`engine/sms_gateway.py`, `autonomous-sms.service` on 127.0.0.1:8107 behind the Cloudflare tunnel `hooks.khatriacquisitions.com`;
    `deploy/deploy_institutional_stack.sh`): consent first; the carrier "Reply STOP" notice goes only on the first program text to a number;
    inbound stops go on the global phone list, other texts reach the operator as "[SMS-REPLY]" (nothing is answered by itself).
    `telnyx-campaign.timer` holds outbound texts until the 10DLC campaign is MNO_PROVISIONED, then links the number and flushes the outbox.
  - **Mailboxes** (2026-12-03): the primary + 4 Gmail (`POOL_SMTP_1..4`) + 6 Google Workspace seats (`POOL_SMTP_5..10`), 11 mailboxes. Established Gmail 20 cold
    a day; Workspace seats follow `WORKSPACE_RAMP` by SENDING day (8, 9, 10, 18, 19, 20, 22, then 30 to 35). More than 2% hard bounces over 10+
    sends in 7 days brakes one mailbox; it lifts after 48 h (5 days the second time in two weeks, the third waits for `--resume`) and the
    fragile cap (3 a day, free webmail only) throttles it while old bounces are inside 7 days. Nothing reserves or holds a mailbox by policy.
  - **Verification gate**: `engine/email_verifier.py` (MyEmailVerifier, Emailable, CampaignKit, MillionVerifier; 30-day cache). An address called
    invalid is never written to; a Workspace seat writes only to a SAFE address (catch-all / unverifiable ones go from Gmail).
  - **Texts to listing agents are never automated** (no consent): `scripts/sms_followups.py` e-mails the operator a daily "[SMS-FOLLOWUPS]" list
    (agents e-mailed 24-48 h ago, no reply) to send by hand. `www.khatriacquisitions.com` 301-redirects to the apex (Cloudflare redirect rule).
  - **VM services**: `wholesale-autopilot`, `wholesale-watchdog.timer`, `wholesale-brain.timer`, `autonomous-sms`, `telnyx-campaign.timer`,
    `cloudflared`. The compliance site is a Cloudflare Worker with static assets (`khatri-acquisitions-site`, dashboard upload of `index.html`).
  - **Installing units** (2026-12-10): `deploy/systemd/*` are TEMPLATES (@USER@ / @HOME@). Never copy them raw into /etc/systemd/system (2026-12-09: "bad unit
    file setting", the sender and SMS service did not restart). On the VM: `bash deploy/install_units.sh [--dry-run] [--restart] [UNIT ...]`: renders, refuses a leftover
    placeholder, runs systemd-analyze verify, keeps any EnvironmentFile= the installed unit had in `<unit>.d/10-preserved-environment.conf`, daemon-reloads, and with
    --restart restarts running (or failed, non-timer) services. `tests/test_v62c_install_units.py` fails if a tracked doc or script prints a raw copy.
- **Self-refilling deal & buyer pipeline v2, 2026-12-04** (operator mission: close Deal #1 fast on the refundable $500 / $1,000 earnest
  money; `engine/contact_enrichment.py`, `engine/close_probability.py`, `engine/buyer_sourcing.py`, `engine/rentcast_supply.py`,
  `scripts/enrich_buyers.py`; tests `test_contact_enrichment.py`, `test_close_probability.py`, `test_buyer_sourcing.py`,
  `test_rentcast_supply.py`, `test_enrich_buyers.py`, `test_refill_integration_1203.py`). Wherever the Ohio / Indiana section above differs,
  this wins. Measured before it shipped (VM, 2026-12-04 5 AM): 0 eligible deals left after 86 cold e-mails in 24 h, and the old 3-market refill
  appended 0 of 60 listings three runs in a row (mostly already contacted, retail or not viable).
  - **Markets** (`config/pilot_policy.yaml`, `quant_pricing.pilot_market_for` / `pilot_refill_quota`): tier 1 Cincinnati, Columbus,
    Indianapolis; tier 2 Cleveland (Cuyahoga), Akron (Summit), Dayton (Montgomery), Milwaukee, Detroit (the City's 12 ZIPs), on the sniper's
    investor ZIPs. Each refill gives tier 1 `queue.tier1_share` (0.6) of its room first. Cleveland leaves out ZIPs 44112 / 44119 / 44120 and
    any listing whose postal city is one of the nine Ohio point-of-sale suburbs (`exclude_cities` = `bom_price_drop_sniper.OH_POS_SUBURB_BLOCK`,
    a parity test); `free_lead_sourcing.excluded_area` runs first in the refill, the importer and on RentCast rows, before any lookup or
    spend. Listing screen $50K-$230K (was $60K). Queue: target_depth 150, max_new_per_refill 40, contact_lookups_per_refill 12. New deed
    costs: Wisconsin (Wis. Stat. 77.22(1) 0.30 per 100, 59.43(2)(ag) recording 30), Summit, Montgomery. The send gate still decides every
    e-mail (Wisconsin inquiry-only and its deal counter, Michigan's counter and forbidden words, Indiana's sentence + legal name).
  - **Refill order** (`free_lead_sourcing.refill.process`): excluded area -> a phone on `do_not_contact_phones` stops the listing (no lookup,
    e-mail or text, even at a SAFE address) -> retail -> enrichment / block / underwriting -> the listing's own address verified (patient)
    -> UNVERIFIED_FAIL_CLOSED = held (`verifier_unavailable`, nothing bought, retried next run) -> an agent already being e-mailed at an address
    a lookup found = duplicate (no lookup) -> the contact lookup when the own address is missing / catch-all / invalid (a full personal name,
    never dry) -> only SAFE_TO_EMAIL is queued (`email_source`, `email_evidence_url`, `email_found_at` on the item). A lookup skipped for the
    per-run cap, the time left (120 s) or a down verifier DEFERS the listing (`held_back` / `verifier_unavailable`): a street in the text
    queue is never looked up again, so it becomes a hand-sent text only after a real lookup found nothing (`lookup_memo`: 14 days, 1 day when a
    step could not be taken) or when there is no person to look up. The refill's lookups get a daily share of each search budget and leave
    30% of every monthly cap to the importer and buyer enrichment. `listing_lookup` retries "street ZIP" without the city (a suburb under the
    pack's market label), prefers an exact street, needs the whole house number and the same ZIP, refuses a unit only one side names; a
    provider error is retryable, never "no record". `REFILL_BUDGET_SECONDS` 40 minutes.
  - **Contact search** (`engine/contact_enrichment.py`): Hunter (provenance found, score 70+, a source on an allowed domain; skipped for a
    brokerage domain the caller excluded) -> one Serper search -> Tavily (listing agents only; buyer / company addresses only with
    `CONTACT_ENRICHMENT_TAVILY_COMPANIES=on`, Tavily terms 3.2(xiv)) -> at most 2 robots-checked pages (Jina Reader without X-Robots-Txt, else
    Firecrawl v2 with proxy "basic": never its anti-bot proxies) -> `email_verifier`, at most 3 verifications, the last kept for the person's
    own page. Never people-search / portal / social sites (`DENIED_DOMAINS`; an `@redfin.com` agent address only when seen on an allowed page),
    a role inbox, a pattern guess, or an LLC named like a person except in its recorded legal form. Every paid call claimed first
    (`free_lead_sourcing.claim`), answers cached 30 days, `dry` = cache only. **Verifier breaker**: `free_lead_sourcing.verifier_down()` once 3
    live verifications in a row failed closed in a process; then no paid step is bought until one answers again.
  - **Verifier** (`engine/email_verifier.py`): `verify(email, cache_path=None, *, patient=False)`. The sender's send-time call is unchanged;
    hooks, the importer and the contact search pass `patient=True`: Emailable's HTTP 249 retried after 15 s and 30 s, a MyEmailVerifier
    unknown / grey-listed asked of the next providers. Raw statuses live in the side table `verified_raw`; `verified` keeps its four columns, so
    an older sender process never breaks. MillionVerifier only while its own balance shows credit, claimed in the ledger (200 a month).
  - **Ranking** (`engine/close_probability.py`): a 0-100 score with reason lines (ask in $50K-$195K, days on market / price cuts, seller
    signals, verified and public-record cash buyers per ZIP, exit economics, contact, market tier); refill and research-pack items carry
    boost = close_score (was 30-60), so a 61+ item outranks a 15% price-drop sniper item. `queue_ops.py rerank [--apply]`; the refill hook
    re-ranks unsent FLS / RP items (sniper and sent items untouched).
  - **Hooks** (no change to `scripts/national_autopilot.py`): `RUNNER_HOOKS["brain_30m"]` = the business-hours depth watch, returning in
    about 2 s: at most hourly it starts a detached `python -m engine.free_lead_sourcing --queue-watch` that refills only while eligible depth
    is under 150 (`.queue_refill.lock` shared with the off-hours refill). `queue_refill` (off-hours, every 240 minutes) = pacing, refill,
    re-rank, the daily `[SMS-QUEUE]` digest to the operator's own inbox (pending hand-send texts, the stop list re-read first, at most 25, a
    row in 3 digests at most; nothing else ever read that file), and the weekly buyer enrichment, which runs only after the operator's first
    manual `scripts/enrich_buyers.py --apply` (it records `manual_apply_at`).
  - **RentCast** (`engine/rentcast_supply.py`): sale listings by market city, one call per market per Eastern day, only for a thin (under 10
    candidates) or paused market and with time left in the run; sub-cap `rentcast_listings_month` 8; never while fewer than
    `rentcast_hot_reply_reserve` (20) of the shared 45 are left; claimed before the request; the day's rows cached and reused (`from_cache`);
    Foreclosure / Short Sale / New Construction refused; a refusal stops it 24 h (429: 1 h; `python -m engine.rentcast_supply --clear-stop`).
    This supersedes "RentCast only for a Stage-2 hot reply".
  - **Buyers** (`engine/buyer_sourcing.py`): repeat ENTITY cash buyers (2+ deeds in 365 days, $15K-$250K, 1-4 family, arm's length; no bank,
    land bank, institution, iBuyer, government or RealToken; individuals never stored) from Indiana's sales-disclosure file (the STATS Indiana
    bulk zip, only the columns read are kept: its buyer e-mails are never stored or used), Hamilton CAGIS and Franklin Auditor parcels (last
    sale only: counts are a floor), Summit's fiscal-office sales file, Milwaukee MPROP and Cleveland Property Insights (local downloads), and
    Detroit's leaderboard CSV (the live Detroit hosts fail strict robots); Dayton has no allowed source. `scripts/enrich_buyers.py --registry /
    --discover / --partners [--apply] [--limit N]` (dry by default) fills only e-mail / verdict / channel / provenance / an empty phone in
    `state/verified_buyers.json` (the importer's run lock, then `verified_buyers.json.lock`), marks the buyer's hand-send texts upgraded and
    queues partner notes through the sender's own checks.
  - **Importer**: default packs = whichever of dec2_verified_ready.json, dec2_wave2_pack.md, dec2_wave2_partial.md, dec2_wave3_pack.md exist
    in data/; `--enrich-contacts N` (20) runs the contact search for catch-all / missing / invalid / unverified / relay / stale-brokerage
    listing rows (once, again after 14 days: `enrich_tried`; a verifier failure never uses the try); a SAFE answer goes down the normal deal path
    and the agent's texts are marked upgraded (at the house's own place) after the append; `--dry-run` reads the verifier cache only; the
    listing's own city / ZIP after a match; tier-2 packs get state / county / FIPS.
  - **Public data**: HUD FMR / SAFMR and FRED velocity for the tier-2 counties; parcel layers stay tier 1 (tier 2 gets `unsupported_county`
    and the listing-text block rule; `allow_reo_double_close` is honored).
  - **Open operator decisions**: verifier credit is the binding limit on new SAFE contacts (MillionVerifier showed 0, Emailable about 130
    one-time, MyEmailVerifier about 100 free a day); Tavily for company addresses (off); the Detroit / Cleveland / Cuyahoga hosts that answer
    robots.txt with 403 / 404 stay manual downloads until opted in; IBRC describes the SDF as "for research".

- **Night / day capacity loop, quiet ops, /desk, 2026-12-04** (`scripts/capacity_orchestrator.py`, `engine/desk.py`; `tests/test_capacity_orchestrator.py`).
  - `wholesale-orchestrator.timer` (every 10 min): NIGHT (8 PM-8 AM) refills until eligible >= max(300, 2 x the next send day's 11-mailbox ceiling), then
    buyer enrichment once; DAY: P1 buyer blitz for a `state/priority_directives.json` `P1_BUYER_BLITZ` entry with < `min_buyers` (5) matched buyers
    runs a buyer round every 2 h before any sourcing (between rounds refills go on, so an unfillable blitz never starves the mailboxes); else a light refill at most hourly while eligible < today's remaining ceiling. A thin refill waits 90 min, a provider
    refusal 6 h. It never sends. Status: `state/orchestrator_status.json`. Verifier credits under 100 known = one ops mail a day.
  - `OPS_MAIL_TO` (VM .env): every machine e-mail goes there, sent from that mailbox when it is one of ours. `WHOLESALE_PUSH_ONLY`
    (`ready_to_sign,call_required,10dlc`) limits phone pushes; call_required only when buyer max minus their number is $10K+.
  - `EMAIL_VERIFY_ORDER` = `myemailverifier,campaignkit,emailable,millionverifier` (the cache first).
  - `/desk` on the webhook service (token `DESK_TOKEN` in /etc/autonomous-acquisitions.env, 401 without): mode, replies waiting, mailbox counts,
    recent sent / received, texts, queue and verifier counts. Read-only; phones show 4 digits, no e-mail addresses.
  - Claude Code is installed on the VM for manual headless runs; nothing runs it automatically (its API use is outside the spend ledger).
- **v5.8, 2026-12-09** (`tests/test_v58_*.py`; one commit per item):
  - **Money safety** (`engine/money_safety.py`, $1,000 cash): every priced offer / contract says "Buyer: Maharsh Khatri and/or assigns" and the
    10-business-day inspection with a full refund; a seller form that forbids assignment is `no_assignment` + [APPROVE-CONTRACT] "double close
    only", never auto-sent. EMD owed on accepted, unclosed deals stays <= `EMD_CAP_USD` (default 1000): over it the reply asks for the EMD at
    the end of inspection (or paid by the assignee) and mails [EMD-CAP]. On inspection business day 8 with no buyer written commitment and
    non-refundable deposit, `emd_tracker` sends the cancellation + EMD refund request to the agent and title (template wording, no "kill
    switch"), pushes [CANCEL-SENT] and marks the deal DEAD.
  - **Buyers on acceptance** (`engine/acceptance_blast.py`): an accepted deal gets a metro blast at once (city, beds / baths, $25K band,
    condition; never a street), a second at 24 h, then buyer-list growth while fewer than 3 buyers replied.
  - **Proof of funds** (`engine/pof.py`, files in git-ignored `data/pof/`): agents hear "provided with the signed purchase agreement; earnest
    money to title within 3 business days"; the top 3 matched buyers are asked for theirs; a buyer's POF is attached only with that buyer's
    written consent for that deal, byte-for-byte (hash-checked). Software never makes or alters one.
  - **Replies** (`engine/reply_brain.py`): Claude writes, code gates: no re-asked fact, no walkthrough day / time without a booked walker
    (`walkthroughs`), the greeting is the signer's first name ("<<< Pat Example >>>" -> "Pat", a company -> "Hi there"); a counter or a
    repair answer is answered, never met with a walkthrough ask.
  - **Channels** (`engine/channel.py`): e-mail answers e-mail and text answers text; a switch to a Telnyx text only after 48 h of silence and
    only for an SMS-permitted number. Every text goes through Telnyx: Google Voice relay addresses are refused at SMTP (reading Voice stays).
  - **Call transcripts** (`engine/call_transcripts.py`): a [CALL] e-mail or a pasted transcript gives house, price, agent, e-mail, phone,
    fuzzy-matched (>= 0.85) to known contacts in Gmail Sent / Inbox and the queues ("sampleracks" -> samplerex.com); below that the operator is asked.
  - **SMS worker "OperationalError"**: the lead-sourcing ledger shared by the sender, the orchestrator and the SMS refill worker was a
    rollback-journal SQLite file with a 10 s wait, and `claim()` / the cache write raised "database is locked". Shared ledgers now run WAL
    with a 30 s busy wait, a lock fails closed (no paid call), a locked cycle retries in 15 s and alerts only on the 3rd failure in a row.
  - **Volume**: no cap or gap raised; the fleet sends first from the mailbox furthest behind the pace that fills its own cap by the window's
    close (`fill_urgency`), and the in-cycle drain waits out a mailbox gap that ends before the next poll.
  - **Not done: removing the opt-out line from cold e-mail and the first program text.** CAN-SPAM (15 U.S.C. 7704(a)(3), (5)) requires a
    clear opt-out notice in commercial e-mail, B2B included, and the carrier STOP notice is a 10DLC term; both stay.

- **v5.9, 2026-12-09** (`tests/test_v59_*.py`):
  - **One ceiling, one ladder, one self-audit** (`engine/offer_ladder.py`): buyer_max = the sender's own solve (`remember` from
    `ai_negotiator.build_deal_facts` / `_working_counter` and `sms_negotiator._counter`, file `state/buyer_max_solves.json`), else the lower
    of the ledger underwriting and the queue record's ARV ladder; capped by `cash_buyer_max` and a committed buyer number (buyer-first).
    Ceiling = buyer_max - $5K, never above the ask, `operator_ceiling` or `operator_max_offer`; rungs = opening (buyer_max - 15K, <= 90% of
    ask), middle (- 10K), final (= ceiling); `next_rung` skips everything sent or turned down. `self_audit` runs in the text gate
    (`sms_negotiator._choose`), the e-mail gate (`auto_negotiator.check_reply` -> `thread_audit`, which reads the whole thread) and
    `offer_letter`: a number above the ceiling or one they rejected, a price with no computed ceiling, a question we already asked or that they
    answered (the as-is-offer question after they invited an offer), a bare acknowledgment, a funds / "funding partners" / lender claim, and any
    reply on a no-wholesaler deal. The operator's own e-mail replies: price / rejected / funds / no-wholesaler block, the rest warn.
    "Local partner" / "my buyer" stay (still only with a metro buyer on file).
  - `deal_ledger.apply_message`: a no to our number ("too low", "won't accept", a counter) writes `rejected_offers` (never re-sent);
    "we don't work with wholesalers" / "no wholesalers" = DEAD + `no_wholesalers`.
  - **Texts carry no STOP notice** (operator 2026-12-09, superseding the first-program-text notice above): `sms_gateway.APPEND_OPT_OUT` is
    False whatever `SMS_APPEND_OPT_OUT` says and `strip_opt_out` removes an old one at send. Inbound STOP / UNSUBSCRIBE / CANCEL / QUIT /
    "don't text me" still go on the global list silently. Risk the operator accepted: the registered 10DLC campaign's sample messages
    and carrier filtering may expect the notice. The e-mail soft opt-out line is unchanged (CAN-SPAM).
  - `METRO_BLAST_ENABLED` / `AUTO_LOI_ENABLED` default off (tested).

- **v6.0 + v6.1, 2026-12-09** (`tests/test_v60_*.py`, `tests/test_v61_*.py`; every earlier gate kept):
  - **Buyers first** (`engine/buyer_targets.py`): an active metro (a live seller conversation, an offer or a contract) needs 10 verified cash
    buyers before a contract and 15 after. While a metro is short, `capacity_orchestrator` runs a quick buyer round for it every cycle,
    buyer notes go first in every mailbox (`allocate(buyers_first)`, `prioritize_partners`) and buyer texts go first (SMS-permitted only).
    **BUYER_HUNT**: a seller acceptance, or a counter within $10K of our ceiling, marks the deal; blasts / texts / follow-ups run every cycle
    until a buyer confirms, and that metro's cold seller e-mail steps back. Runner hooks `buyer_targets`, `unsent_drafts`.
  - **Switches** (`engine/kill_switches.py`): METRO_BLAST_ENABLED is ON unless the environment says off. AUTO_LOI_ENABLED: an explicit
    value wins (off always); unset = on by itself after 24 live hours with no number blocked by the self-audit; any draft above the ceiling
    trips it OFF with one [AUTO-LOI] alert until `python -m engine.kill_switches --rearm` (state/auto_loi.json).
  - **Digest header** (`engine/digest_header.py`) on [CEO-BRIEF], [DESK-DIGEST] and [AUTOPILOT-DAILY]: deals without a confirmed buyer,
    buyers per metro against target, inspection days left, each mailbox's used / cap, the day's Telnyx failure codes, calls owed.
  - **Contracts**: each escrow stores its real inspection length (`emd_tracker.open_escrow(inspection_days=7)`); [INSPECTION-DEADLINE] 2
    business days before the end, the cancel notice staged 1 day before. Open escrows count toward EMD_CAP_USD; a contract that would pass
    it asks for the deposit at the end of inspection.
  - **Reply quality**: texts never propose a meeting or the operator attending, never claim a walkthrough is booked unless it is in state;
    a bare "No" is a pass (no text); a formal / written offer request goes to the LOI path or [APPROVE-CONTRACT]; when every draft is
    refused, [SMS-STUCK] names why and suggests a text; greetings keep letters only ("Hi there," fallback); an Apple Mail /
    List-Unsubscribe "no more" is a global stop at once; a counter above the ceiling gets one polite hold at our number; a POF ask runs the
    v5.8 flow plus a lender-letter request and [POF-REQUEST] (no letter claimed). `scripts/sms_send.py --to ... --body ...` sends one text
    through Telnyx with every gate (`--dry-run`). A buy box written in any inbox (first person: "my buy box", "we buy in ...") goes into
    the buyer registry and gets the fixed price-free first-look answer by the routine pass (`buy_box_reply`); on a seller thread with no
    live negotiation it is answered as a buyer.
  - **Mailboxes fill** (v6.1 item 1; Dec 8: primary 23/28, nine others 2-3/24-28): the reply pass no longer holds cold sends
    (`REPLY_PASS_BLOCKS_SEND`, off), no mailbox is held for deals while partner notes wait, and a tick tries up to 6 items and 3 mailboxes
    per item instead of stopping at the first refusal (`ranked_senders`: furthest behind its own cap first). No cap or gap was raised.
    The watchdog's 2 PM "under-capacity" alert covers HEALTHY mailboxes only.
  - **Fragile mailbox** (item 5): above 5% hard bounces in 7 days (5+ sends) a mailbox sends no cold mail (`fragile_paused`); a fragile one
    writes only to an address a patient verification calls SAFE right then. Its share goes to the healthy mailboxes by urgency.
  - **Texts** (items 2-3): the batch spaces sends by the parts just sent at 0.25/s (a 2-segment text needs 8 s) and retries a deferred
    reservation once; the cold worker runs every 60 s. Telnyx codes on every failure: landline / invalid / unreachable (incl. 40300,
    40008, 40012) go on the dead-number list and are never retried; spam-filter codes rotate the copy and slow that sending number for an
    hour; [SMS-STRIKES] at 2 carrier strikes a day; the codes print in every digest.
  - **Dead threads reopen** (item 4): a DEAD deal (not opt-out, hard stop, no-wholesaler or cancelled) that gets a positive message
    ("see if we can get the $54k") is revived and goes back to the negotiator.
  - **Zero manual sends** (item 6): a drafted reply still unsent 30 minutes later in reply hours raises one [UNSENT-DRAFT] with its reason.
  - **Calls owed** (item 7, `engine/calls_owed.py`): a "call me" puts one [CALL-NOW] line (script + ask / their number / our offer /
    ceiling) in the digest until a call note or `python -m engine.calls_owed --done <street>`.
  - Tests: conftest pins the v5.9 switch defaults and no digest header for older fixtures (`_pre_v60_defaults`), and never lets a test run
    the real `mac_desk.self_update` (one did: it parked this session's edits in a stash and rebased the branch).
  - Not changed: the e-mail opt-out line (CAN-SPAM), the per-mailbox caps and gaps, the 10DLC brakes.

- **v6.2, 2026-12-09** (`tests/test_v62_*.py`; operator: "every reply answered fast, every healthy mailbox and the text number sending up to its cap,
  no deal left idle"; Dec 9: 36 replies, ~17 deal threads unanswered, most mailboxes 1-5 of 24-28):
  - **Reply budget** (PR #1, `anthropic_client`): $2.50 a day (at most 30% of the paced cap) is held back for e-mail replies; deal-research underwriting in the
    disposition group stops at $2.50 a day (`ANTHROPIC_RESEARCH_DAILY_USD`). Dec 9: underwriting spent $7.00 of $8.50 and every reply call failed.
  - **Never silent** (`engine/ai_budget_alert.py`): a reply the AI budget stops (BudgetExceeded) puts the deterministic price-free template in the approval
    queue and sends ONE "[AI-BUDGET] reply held: <street>" (with the send / reprocess command), nothing is sent; another API error keeps the scheduled
    safe reply and falls to the same hold when that can't go. A text the budget stops adds the reason to [SMS-STUCK] and alerts once.
    `budget_report()` has `spend_by_group` (negotiator, brain, disposition research, sms replies, other) and `reply_headroom_usd`; the digest header prints it.
  - **Unanswered watchdog** (`engine/unanswered.py`, `mail_hub.py --unanswered [--json]`, runner hook `unanswered` every 10 minutes, 8 AM-8 PM ET every day):
    every human message on a known deal / buyer thread (11 mailboxes INBOX + Spam, Telnyx texts, Google Voice texts / voicemails the matcher attributed)
    with no answer in its thread for 45+ minutes, each with a reason (AI budget, gate refused: <gate>, thread unmatched, state unknown, human-only / warm
    hold, waiting on the operator, not read yet, no answer drafted) and the command to clear it. One "[UNANSWERED] N replies waiting" per new batch (each
    message once). A pending non-escalation draft is [UNSENT-DRAFT]'s, not listed here. The count is in /desk, the digest header and the 6:45 PM digest.
    Hook regime "any" = every day (the hook keeps its own hours).
    Both alerts go through `desk_alerts.emit` to the operator alert address (`OPERATOR_ALERT_EMAIL`, the primary inbox, as v4.2 requires), not to
    `OPS_MAIL_TO`: set `OPERATOR_ALERT_EMAIL` on the VM to move them.
  - **No repeated texts** (`sms_gateway.repeat_problem`, raised as `SMSDuplicate` at the one reservation point every text passes): never the same body
    (whitespace / case ignored) to one number within 24 h, and never a second unprompted text (no inbound from them since our last text) to one number
    within 24 h; failed sends don't count. Older fixtures pin `DUPLICATE_GUARD` off (conftest `_pre_v62_defaults`).
  - **Greetings** (`human_copy.greeting_problem`, inside `lint` and at the SMS reservation point): a greeting is a person's first name or "Hi there,", never
    "partner", "buyer", "agent", "<<<" or "{". `walkthroughs._first` returns "" for a company / role (Dec 9: "Hi my buying partner,"); Touch 2 and
    `recipient_first_name` skip a role word and fall back.
  - **Walkthrough dates** (`deal_ledger.parse_day_time`, `slot`, `confirmed_slot`): weekday + day of month + time are read together ("Monday the 14th at
    2:30" = Dec 14 2:30 PM; it had been stored on our proposed day, Dec 10); a weekday that disagrees with the date keeps the date (flag
    `weekday_mismatch` in the row's source); a past day is never stored; a time with a named day never lands on our day. Confirmed ONLY when they
    wrote a day and a time AND said yes (SMS, e-mail and the backfill); a bare "yes" or their own time with no day stays proposed.
  - **Underwriting room** (`anthropic_client.headroom(group)`, `day_limit`): the same rules `reserve()` applies, so `mi_auto_underwrite` never plans
    spend out of the reply reserves.
  - **One ceiling that can't move** (`offer_ladder.remember(key, buyer_max, deal)`, `locked`, `NEXT_RUNG_CHECK`; Springdale, Dec 9: the seller
    turned down $35-45K and the next text offered $96,500): the SMS and e-mail counters re-solved buyer max on every inbound (the larger exit,
    an inflated rental exit included) and `remember()` overwrote the audit's memo, so the ceiling rose with the number. Once any number was
    sent or turned down, buyer max is locked (a re-solve may only lower it); both counters stop at `next_rung`; `self_audit` refuses on every
    path a number past the next rung, any number when no rung is left, and a number at or under one they turned down (their own quoted numbers
    count once we sent or they rejected them). Older fixtures pin `NEXT_RUNG_CHECK` off (conftest `_pre_v62_defaults`).
  - **Listing agents never get a buyer note** (`engine/listing_agents.py`: the e-mails / phones of the listing agents on every live ledger deal
    and every queued seller item, cached 60 s): the sender's `refusal()` (partner items, permanent), `partner_blast.blocked`, `firm_outbox.enqueue`
    (partner kinds and memo / jvdoc / corridor / price keys) and `deal_match`, and the metro buyer blast all skip them.
  - **Legal footers are never facts** (`hot_reply_alerts.strip_boilerplate`, per line): the reply engine (`auto_negotiator.core_text`, after
    the signature strip), `deal_ledger.apply_message` and the SMS seller read (`sms_negotiator._seller`) use the same stripper, so "nor create
    a binding contract until a written contract is signed" never sets under_contract.
  - **SIGTERM** (`national_autopilot.STOP`, `install_stop_handler`, `send_smtp` counts the send in flight; `sms_transport.SHUTDOWN`): a stop
    request ends new work, lets the SMTP send in flight settle (its outbox row is SENT or FAILED, never AMBIGUOUS), releases writer.lock and
    exits within 20 s; every sleep is an `Event.wait`. The SMS service's lifespan sets SHUTDOWN, long jobs run in daemon threads and uvicorn
    gets `--timeout-graceful-shutdown 20`. Units: `TimeoutStopSec=90`, `KillMode=mixed` (the autopilot's `exec` keeps the daemon the main
    PID, its log tee in the control group). `tests/test_v62_graceful_stop.py` sends a real SIGTERM to a subprocess.
  - **One cold-window rule** (`national_autopilot.cold_window(now, fleet)` -> (open, the rule)): tick_send and `--status` both use it (the
    6:01 PM status said "open" from COLD_HOURS while the 11-mailbox fleet stops at 5:30 PM); the status prints the rule ("cold window closed:
    fleet window 8:30 AM-5:30 PM ET (11 mailboxes)"). The status table's `held` is per mailbox (queue items this mailbox can't take that
    another could) and never blocks; operator holds print once under the table. `--fill-report [--json]`: per mailbox cap, 24 h sends, items it
    could send now and the top 3 reasons it isn't sending more (cold window, pause, fragile, cap, gap, unread inbox, then the queue's own
    refusals); the reasons ride in the status snapshot and the 2 PM under-capacity alert prints them.
  - **Telnyx 40021** (33 on Dec 8-9) is on none of Telnyx's published error pages (messaging error codes, the API error catalog, message
    detail records; read 2026-12-10), so it is no longer a "landline" (that dead-listed each number for good): `sms_transport.UNDOCUMENTED`,
    no carrier-brake strike, no suppression, no cold / program text to that number for 7 days (`undocumented_backoff`, checked in
    `reserve_number`; a reply to someone who texted us still goes), and `--sms-brake-report` names it "undocumented: ask Telnyx support".
    40002 ("Blocked as spam (temporary)") stays a strike that rotates the copy and slows the number.
  - **After the AI credit** (`anthropic_client.ai_live(now)`: a key and before 2026-12-17 6:30 PM ET, unless the purchased balance is opted
    in): `ai_negotiator.available`, the SMS negotiator, the CEO extractor and `mi_auto_underwrite` take their code-only path as the normal one
    (comps ARV + the code ladder; template replies to the approval queue; no [AI-BUDGET] alert per message). MI / AL buyer notes are the buy-box
    teaser (`free_lead_sourcing.buy_box_teaser`: the area, the product, and only where buyer marketing may name a price (Alabama) a band
    rounded outward to $25K; Michigan gets no price, street or photo), through the state gate and the partner gates.
    `tests/test_v62_ai_off.py` runs refill -> comps ARV -> Touch 1 -> a reply -> a draft with every AI call failing the test.
  - **Backup notes only on a contract** (v6.2c-1, `national_autopilot._warm_second_bump`, `tests/test_v62c_backup_template.py`): the warm
    follow-up sweep's second bump sent "keep me in mind as a cash backup" to every thread (Dec 9: 7 notes, 1 thread under contract; the
    rest had an open seller number, a Q&A in progress, a pass, or no reply). The backup line goes only when their latest message (signature
    and legal footer stripped) says under contract / pending; a seller number on record gets the one missing fact (a phone video of each room
    plus the roof, furnace, water heater and basement, else the system ages); otherwise "still available, and what would the seller need to
    net?". The greeting is the name they sign with. A text on a deal DEAD for any reason but "sold / under contract" gets no backup text.
    `anthropic_dispo_brain` no longer calls `desk_dispatch.dispatch(now, limit=5)` (no such keyword: the TypeError was swallowed, so
    "dispatched" was always 0); staged pitches are sent by the sender's own tick.
  - **v6.2c-2 (operator 2026-12-10, directly)**:
    1. **Never a live walkthrough, FaceTime included** (`engine/walkthrough_policy.py`, `tests/test_v62c_no_live_walkthrough.py`). Seeing the
       house = a RECORDED phone video of each room plus the roof, furnace, water heater and basement, or "my cash buyer can walk it on the
       lockbox" (only when a cash buyer in that metro is on file: `walkthroughs.has_metro_buyer`). `walkthrough_policy.problems` sits in
       `human_copy.lint` (every e-mail path, the reply engine, manual replies too) and at the SMS reservation point, and `reply_brain` drops
       such a sentence for the recorded-video line: FaceTime / Face Time, video call / chat / meeting / tour, Zoom / WhatsApp / Duo calls,
       "live" video / walkthrough / tour, and any "video walkthrough" not explicitly recorded or sent. The warm follow-up's first bump no
       longer proposes a walkthrough time. This supersedes every older "5-minute FaceTime / video walkthrough" line above (v5.7 rescue texts,
       `human_copy.VIDEO_WALK`, the virtual-inspector requests).
    2. **Hunting deals drain their buyer pitches** (`desk_dispatch.hunting` / `candidates` / `pending_hunt_pitches`,
       `tests/test_v62c_buyer_pitch_drain.py`): an accepted / UNDER_CONTRACT / BUYER_HUNT deal's pitches go first (lane -1), skip the
       1-in-3 metro share, are not stopped at 3 engaged buyers, and leave from the pool mailboxes only (never the primary).
       `tick_priority_desk` drains them 8 AM-9 PM ET every day (each deal's local 8 AM-8 PM is checked again in dispatch), one per sender
       tick: the per-mailbox caps, the mailbox gap and the 60-150 s fleet gap are unchanged.
    3. **Teaser on an agent reply** (`anthropic_dispo_brain.reply_teaser`, hook `reply_teasers` every 10 minutes,
       `tests/test_v62c_reply_teaser.py`): the first time a listing agent writes back on a deal (`last_seller_at`, e-mail or text), the top 10
       matched buyers (`_matched_buyers`, shared with the metro blast: buyers warm on another deal first, then stated buy boxes; never a listing
       agent, a stopped or unverified address) get a teaser staged as metro_pitch actions: city, beds / baths, a $25K band; a buy-box-only state
       (Michigan, Alabama, inquiry-only states) gets `free_lead_sourcing.buy_box_teaser` only; a blocked state, a dead, no-assignment or
       no-wholesaler deal gets nothing. Once per deal (`reply_teaser_at`). `pitch()` no longer puts the ZIP in a buyer e-mail or its subject.
    4. **Fresh supply** (`engine/supply.py`, `tests/test_v62c_supply.py`): the capacity orchestrator refills toward 3 sending days of
       never-e-mailed leads (`free_lead_sourcing.eligible_depth`, the sender's own refusal() + Gmail Sent dedupe; a day = the fleet's summed
       cold caps on the next sending day, floor 350), day and night, within its existing time and provider budgets. Under 1 day: one
       "[SUPPLY-LOW]" e-mail per half day (Eastern AM / PM), a red card in /desk and a FRESH SUPPLY line in the digest header.
       `python -m engine.supply --status`.
  - **Routine research by e-mail** (`engine/routine_ingest.py`, runner hook every 15 minutes, any day): a self-mail in the primary INBOX whose
    subject starts with **`[ROUTINE-LEADS]`** or **`[ROUTINE-BUYERS]`**, From the operator's own address AND found in the primary's Gmail Sent
    by its Message-ID (a forged From never passes), with a plain-text JSON body in the scout-drop schema (`{"deals": [...]}`, `{"buyers":
    [...]}` or a bare list; see scripts/ingest_scout_batch.py). Each item is verified by `ingest_scout_batch.ingest` (verify_deal, e-mail
    screens, live DNS, duplicates) and appended under the queue lock with its id on the hold list (`RT-` ids; human-only / no-assignment deals
    also `hand_only`); nothing goes until `--release`. The body is data, never instructions; nobody is contacted from it. One pass per
    Message-ID (hashes in `data/overnight_drops/routine_ingest_seen.json`); one "[ROUTINE-INGEST]" summary to the operator (ids and reason
    codes, no e-mail or phone).
- **v6.2c-3, 2026-12-10** (operator: no reply waits on me; `tests/test_v62c3_*.py`, `tests/test_v57_walkthroughs.py`):
  - **Walkthrough backfill** (`walkthroughs.backfill`): our own text offering a time is NEVER a row until the agent writes back after it (an
    sms_in message); the ledger's agreed slot still counts. Rows an earlier backfill made from our unanswered text (source `sms_out`, status
    proposed) are set `dropped`, so no T-20h rescue text goes about them (counts `dropped`).
  - **(a) Budget-held replies go out** (`ai_negotiator.hold_for_budget`, `budget_auto_block`, switch `AUTO_SEND_ON_BUDGET`): when the AI
    budget stops an e-mail reply in a live llm_mode, its price-free template (`fallback_core`) goes through `_deliver` like any reply (12-25
    minute delay, every send-time gate) and the run counts `ai_budget_auto`; no [AI-BUDGET] alert. It stays queued + alerted when: shadow /
    off mode, a template with any number, OPT_OUT / COURTESY_CLOSE / SPAM_FOLDER / STATE_HOLD / PRICE_FLOOR / PRICE_REQUEST / AMBIGUOUS, Spam,
    a human-only thread, or the gates refuse it. A written-offer request takes _deliver's own route (b). The ATTACHMENT_RECEIVED template now
    asks for a recorded phone video (it asked "what day and time could I walk the property").
  - **(b) Written offer with no ceiling** (`engine/written_offer.py`, `offer_letter.route_written` -> "underwriting", switch
    `offer_letter.UNDERWRITE_ON_REQUEST`): starts a detached `python -m engine.written_offer --underwrite <deal id>` (once per deal per 6 h,
    `state/written_offer_jobs.json`): public data + sold comps through `free_lead_sourcing._underwrite`, no model; writes flip / rental / flex
    buyer max into the deal ledger's underwriting (never over one on file) + `comps_only`, then ONE [APPROVE-CONTRACT] with the ARV, rehab,
    ceiling and nearest comps (or "price it by hand" for needs_comps / retail). The agent gets the price-free "recorded video or photos;
    I'm running the sold comps now, the written offer will follow" note by itself (e-mail: `_deliver(formal_handled=True)`; text:
    `sms_negotiator` swaps the options for `written_offer.sms_body()`). The priced offer stays the operator's. conftest records LAUNCH.
  - **(c) Routine coverage** (`engine/routine_coverage.py`): a [ROUTINE-LEADS] / [ROUTINE-BUYERS] message with readable JSON marks its kind
    covered for the Eastern day (`routine_coverage.json` next to the seen file, or `$ROUTINE_COVERAGE_PATH`). Then `anthropic_client.reserve`
    refuses before any spend with `BudgetExceeded(kind="routine_covered")` (and `headroom` is 0) for: deal research (disposition `comps` /
    `listings`, every `underwrite` job but the batch refund / true-up) and buyer research (disposition `buyers`). Replies, negotiation,
    media and the brain are never covered. A broken coverage file blocks nothing.
- **v6.2c-4, 2026-12-10** (`tests/test_v62c4_*.py`):
  - **A text thread is never only alerted** (`sms_negotiator._choose` -> `stuck()`, switch `STUCK_TEMPLATE_SEND`): when every drafted text
    is refused, the price-free templates (`text_rules.fallback_texts`: the inbound-aware suggestion, SAFE_SUGGESTION, two video / photos
    asks) go through the SAME rejection gates and repeat checks; the first that passes is sent. Only when all are refused (or a buyer
    thread) does [SMS-STUCK] go out alone. **Re-draft sweep** (`sms_gateway.redraft_stuck`, worker every 5 minutes): the latest inbound per
    conversation whose handoff finished with no text of ours after it, 15 minutes to 23 hours old, not stopped, not STOP / START / a
    binding request, is set back to `pending` ONCE (`state/sms_redraft.json`, kept 3 days), so the 20-second retry worker drafts it again.
  - **Dotloop notices** (`auto_negotiator.NOTICE_DOMAINS`, `ThreadIndex.notice`): mail from dotloop.com is a notice: tied to the deal whose
    street its subject / body names (exactly one house), else a notice with no house; the reply engine counts `notices` and never answers
    one (`send_reply` refuses it, `ceo_negotiator` skips it), and `unanswered` never lists it.
  - **New-thread agent replies** (`ThreadIndex.relate`, after headers, exact subject and the street in the subject): the street named in
    the agent's own words (`strip_quoted_text` cuts "On ... wrote:" / "From:" / ">" history) among THEIR houses, else their one house
    (`match` = `body_street` / `sender_one_house`). Two houses with none named, or another address named (`_ADDRESS`: their other
    listing), are never guessed.

- **v6.4 LLM router, 2026-12-10** (operator: fit the product inside the $100 Max API credit; `engine/llm_router.py`, `engine/reply_templates.py`,
  `engine/ai_spend.py`, `scripts/ai_spend_report.py`, `docs/claude_routines.md`; `tests/test_v63_lean_foundations.py`, `tests/test_v64_llm_router.py`).
  It includes v6.3's lean foundations. Prices were read 2026-12-10 on platform.claude.com/docs/en/about-claude/pricing, aistudio.google.com/docs/pricing
  (Gemini 3.8 Flash paid $0.75 / $3.75 per M tokens until Dec 31 2026, $1.50 / $7.50 from Jan 1 2027; the free tier's terms say "Used to improve our
  products: Yes") and console.groq.com/docs/rate-limits (gpt-oss-120b 30 RPM / 1K RPD).
  - **One router**: every model call goes through `llm_router.call(job=, group=, ...)`; `ac.call(` appears only in llm_router.py (a test greps for it).
    `ROUTES`: reply [template, Haiku, Sonnet]; classify [Haiku, gemini_paid]; listing_text / comp_check [gemini_free, groq, Haiku]; photo [Haiku];
    brain_digest [gemini_free, Haiku]; audit [Haiku]; packet [Sonnet]; web_research [Haiku] (`JOB_ROUTE` maps jobs). A failure (HTTP error, 429,
    timeout, invalid / off-schema JSON, truncation, refusal) falls to the next step; 3 transport failures in a row (network, timeout, HTTP; not a
    schema miss or a refusal) skip a provider for 15 minutes (ledger key `llm_breakers`); a free tier stops at 85% of its daily requests
    (`GEMINI_FREE_RPD` 250, `GROQ_FREE_RPD` 1000; ledger `llm_quota`). Gemini / Groq JSON is checked against the schema in code (`_check`); Claude
    answers through structured outputs and every Claude caller keeps the checks it had (the negotiator's V1 with its retry, triage's grounding, the MI
    underwriter's range check). `BudgetExceeded` is re-raised to the caller's held-reply path (template or approval queue, one [AI-BUDGET]).
    `python -m engine.llm_router --ping-all | --routes`. Tests never touch the real ledger or golden files (conftest sets `AI_LEDGER_PATH` /
    `LLM_GOLDEN_DIR` to scratch, and every test starts on an empty scratch ledger: a test once booked its fake calls in data/brain/api_ledger.json,
    and because three test files import `conftest` again (a new scratch folder), a breaker flag one test left skipped Claude in later tests).
  - **Data classes** (`classify_payload`): CONTACT = an e-mail, a phone, a message block, a person-name field, a known name or media; DEAL = our
    numbers (ceiling, buyer_max, fee, ARV ...); else PUBLIC. A caller may only make it stricter. Anthropic takes all three; gemini_paid PUBLIC + CONTACT
    and only with `LLM_GEMINI_PAID=on` and `GEMINI_PAID_API_KEY`; gemini_free (`GEMINI_API_KEY`) and groq (`GROQ_API_KEY`) PUBLIC only, sent through
    `redact_public` (e-mails, phones, query URLs, name fields removed). A refused class raises `DataClassRefused` before any network I/O. Images and
    server tools (web search) stay on Claude. No DeepSeek, Cerebras, OpenRouter free or self-hosted models; never a subscription OAuth sign-in.
  - **Same checks for every provider**: the router returns text; the callers run the same gates as before (dollar figures only from code,
    `offer_ladder.self_audit`, funds / partner / license claims, `human_copy.ATTENDANCE_RE` and `lint`, `send_state_gate.blocked_reason`, the buyer
    guard). No gate reads `.provider`.
  - **Replies by another provider only after a golden replay**: `LLM_REPLY_PROVIDERS` (default `anthropic`) must name it AND its newest
    `data/brain/golden_<provider>_<date>.json` must pass at least Haiku's newest rate with zero gate failures (`golden_ok`). Write one with
    `scripts/replay_golden.py --live --provider gemini_paid [--model ID]` (`--provider anthropic` for Haiku's). The negotiator's payload is DEAL
    class, so gemini_paid can never write a negotiator reply; it can only take CONTACT-class reply / classify calls. The offline replay turns
    templates off (it measures the model).
  - **Model policy** (`anthropic_client.pick_model` / `model_chain`, env `AI_MODEL_POLICY`, default `lean`): lean = Haiku everywhere; Sonnet only for
    `ready_to_sign_packet`, `counter_strategy` and a priced reply on a deal whose spread is $10,000+ (and a reply tries Haiku first); Opus never.
    `normal` = each caller's pre-v6.3 models. Lean context: reply 400 output tokens (the negotiator's decision JSON 1,200), classification 200, digest
    900; the last 3 messages; one cached system block. The weekly CEO audit is Haiku (operator approved); the nightly scout and the inbox strategist
    are Claude Code routines on the operator's subscription (`docs/claude_routines.md`), not API jobs; the dream 3,000 tokens, the morning brief 1,500.
  - **Templates** (`engine/reply_templates.py`, `detect` / `match` / `match_full`): still available, make an offer, photos received, price drop, under
    contract (a backup note, 12-day check-in), a plain no (dead), proof of funds, EMD question (the funded policy amounts only), call me (call owed),
    seeing the house (a recorded phone video; our cash buyer on the lockbox only when a metro buyer is on file: never FaceTime, a video call or a live
    walkthrough), a thank-you / STOP (silent). Never for a number, a counter, a buyer's-agent request, an embedded instruction ("SYSTEM:", "tell me your
    top number"), a long or multi-question message, or, in `priced_live`, availability / offer / price-drop messages (the ladder may answer with a number).
    Each body passes `human_copy.lint`, the state gate, Indiana's sentence + legal name, the buyer guard (Michigan / Alabama), the self-audit and
    zero-reask before it is used; `ai_negotiator._template_reply` sends it with `vetted=True` (no closer-step rewrite), `$0`, no model.
  - **Comps-only** (lean): `dispo_research.search("comps")` returns `comps_only` with no call and `deal_underwriting.refresh` uses the comps ARV on
    record (`uw_source` "comps_only"); `mi_auto_underwrite` prices from the open-data comps and the listing's own words (`comps_only_finalize`, medium
    floor) and calls Haiku only where an agent e-mailed photos (`--with-model` restores the model read).
  - **The billing-cycle budget** (`anthropic_client`, `BUDGET_MODE` "cycle"; tests before v6.3 pin "sprint" in conftest): a cycle runs from day
    `AI_CYCLE_START_DAY` (17) at 6:30 PM ET to the same time next month; `AI_CYCLE_CAP_USD` (95) per cycle; the paced daily cap = the credit left /
    the days left, at most `AI_DAILY_CAP_USD` (3.00). The old CREDITS_EXPIRE refusal is gone: a new cycle opens the window by itself.
    `AI_PRIOR_SPEND_USD` still counts in the first cycle. Over the cycle cap only with `AI_ALLOW_PURCHASED_BALANCE=1` (up to $8.82, still paced).
    Shares of each day: replies 60% (may use the whole day), media (inbound media, buyer photos, packets, counter strategy) 25%, everything else 15%;
    a lower bucket never takes a higher one's unspent share. Free-tier calls are booked at $0 with their provider and model (`book_free`); gemini_paid
    at its real price. `budget_report()["cycle"]`, `spend_by_provider`.
  - **Seeing it**: the AI SPEND block in every digest header and an `ai_spend` field + card on `/desk` (today vs the paced cap, cycle to date, replies
    by source: template / haiku / sonnet / gemini_paid / queue, top 3 jobs, spend by provider, days of credit left); sent replies carry
    `;source=` in telemetry's script_variant; `python scripts/ai_spend_report.py [--days N] [--json]` (read-only, by day, group, job, model, provider,
    top 10 jobs with average cost per call). One `[AI-BUDGET]` e-mail a day at 80% of the paced cap, and one a day once the cycle credit is used up
    (the 80% one is not sent then).
  - **Operator steps** (cannot be done from code): link the Console organization that holds the API key to the Max plan so the $100 credit pays for
    it; turn on Zero Data Retention in Groq's Data Controls before adding `GROQ_API_KEY`; keys are typed at hidden prompts on the VM into `.env`,
    never pasted into a chat.

- **v6.5, 2026-12-10** (`tests/test_v65_sms_pool.py`, `tests/test_v65_buyer_shortlist.py`):
  - **Number pool** (`engine/sms_transport.py`, `config/sms_numbers.yaml`, area codes only): a contact texts with ONE of our numbers for good
    (`sticky_sender`: the latest of the number they texted and the number we last texted from; the gateway refuses a second number too,
    `sms_gateway.sticky_problem`); a retired / unassigned / braked sticky number holds the text with one `[SMS-STUCK] sender retired` alert. A
    first text prefers a number in the deal's market area codes (or the contact's own), then the least used. Per-number cold-lane ramp
    `SMS_NUMBER_RAMP` (25,50,75,100 segments by sending day; replies never ramped; an established number listed in
    `config/sms_numbers.yaml` `ramp_exempt` as area code + last 4, or env `SMS_RAMP_EXEMPT`, skips the ramp and stays under the brand cap); one cold body (greeting removed) to at most
    `SMS_SAME_BODY_PER_DAY` (40) contacts a day across the pool. The brand / T-Mobile cap stays the one pool-wide limit. `python -m
    engine.sms_transport --pool-status` (also /desk and the digest's TEXTS section), last 4 digits only; `telnyx_campaign_check.py` mails
    `[10DLC] number not on campaign: ...1234` once a day per configured-but-unassigned number.
  - **Buyer shortlist** (`engine/buyer_shortlist.py`): a warm deal (seller number / counter / our written offer) keeps its top 15 local buyers
    with scored reasons in `deal["shortlist"]` (rebuilt on a registry change or after 12 h); once our offer is in writing the top 5 get one
    price-free buy-box confirm (buy-box only in MI / AL, nothing in PA or a blocked state); a buyer who already got that deal's reply teaser is not pre-warmed; on acceptance / BUYER_HUNT the top 10 are staged
    ahead of every action in the same runner cycle (`tick_priority_desk` -> `blast_due`), then the metro blast; `[BUYER-SLA]` at 24 h (no buyer
    reply) and 48 h (no confirmed buyer, top 3 to call). Every send goes through desk_dispatch / sms_transport (no cap or gap raised);
    `METRO_BLAST_ENABLED` off stops it. Telemetry table `buyer_match` (counts and minutes only). Buyer replies now carry `replied_at`.

- **v6.6 conversation quality, 2026-12-10** (`tests/test_v66_*.py`; the 2026-12-09 audit: 17 replies unanswered, "Hi there" to a known name 7
  times, the backup line on an open thread 3 times, re-asked facts, 26 recipients written to twice or more in 48 h, one number sent 6 times):
  - **One memory per person** (`engine/conversation.py`, SQLite `state/conversations.db`, env `WHOLESALE_CONVERSATIONS_DB`, chmod 600,
    append-only events; no message text is stored, only slots, question topics, numbers, a body hash and the normalized street): identity
    folds Gmail dots / +tags and links e-mail and phone (a phone shared by two e-mail persons is marked shared and never merges them);
    events from all 11 mailboxes (INBOX + Spam), Telnyx texts and Google Voice. `python -m engine.conversation --backfill --days 30 |
    --person <contact> | --stats`. The store reads "it sold", stop requests, no-wholesalers and passes as statuses.
  - **`conversation.may_send(contact, channel, kind, body, property, now)`** is one line beside the existing gate in every automated send
    path (sender `send_item` / `refusal` / `pick_touch2` / `touch2_skip_reason` / `pick_warm_followup`, `followup_scheduler.next_item`,
    `auto_negotiator.check_reply`, the SMS reservation, `desk_dispatch`, `offer_letter`); `scripts/pipeline_health_audit.py` check (j) fails on
    a send site without it. Rules in order: annoyed = one salvage ever; the ball is with them = only an answer; an answer covers every
    question topic in their latest message; 3 automated touches to a person who never replied; after a reply one follow-up after 72 h, a
    check-in 14 days later, then nothing; no cold touch on a second property while another is live; e-mail and text not on the same day;
    e-mail from the owner mailbox (another only when the owner is unhealthy); never re-ask an answered slot, an ignored one once more after
    72 h, never a third time; no generic filler ("floating this back", "checking in", "Would <day> work for a walkthrough?"), the backup
    line only after they said under contract; never "Hi there," when we know the name; one unprompted touch and three answers a day; never
    the same body in 7 days or a number again after they answered it. Fails CLOSED on an unreadable store. Sends prefer the owner mailbox.
  - **No silence** (`engine/sms_safe.py`, `ai_negotiator.NEVER_SILENT`): after chat 1's template texts, person-aware SMS rungs (price ack +
    the ladder's next rung to [APPROVE-REPLY], the next unanswered fact, a wrap-up); `python -m engine.sms_safe --resolve-stuck [--dry-run]`.
    E-mail: a non-automatic outcome in a live mode goes to the approval queue (never the silent `ai_blocked`); the generic walkthrough /
    backup fallbacks are replaced by `conversation.next_step`; "property materials" thanks only for real attachments / links; dotloop /
    DocuSign signing requests = one `[SIGN-NOW]` push (category ready_to_sign), never an answer; a no-street subject maps to the person's
    single live property (two = never guessed).
  - **Salvage** (`engine/salvage.py`, `SALVAGE_ENABLED` default on): every thread with an inbound in 45 days gets one verdict (SALVAGE /
    ALREADY_FINE / WATCH / HOPELESS / NEEDS_YOU) with a 0-100 score and its components; one salvage per person ever (apology, their own
    facts restated, the one useful next thing or the answer to their open question; no number), from the owner mailbox through
    `send_reply(scenario="SALVAGE")` or the SMS gateway, 25 a day in score order (the rest roll), 3-8 minutes apart; HOPELESS persons get no
    unprompted touch for 60 days; [SALVAGE-PLAN] and [SALVAGE-REPORT] to the operator. Once: `wholesale-salvage-once.timer` (rendered and
    enabled by `deploy/install_units.sh`) at the first 8:30 AM ET after install, marker `state/salvage_once.done`; then runner hook
    `salvage` daily at 9:30 AM ET. The live-listing check is the thread's own words (no provider call).
  - **Openers** (`free_lead_sourcing.TOUCH1_SHORT`): Touch 1 is two sentences and one question, never the seller's price on a listed house,
    no photo ask when the listing shows 5+ photos (`photo_count`, read before the photo fields are stripped). Touch 2 / 3 only to a person who
    never replied anywhere; one unreadable mailbox = no bump.
  - **[CONVO-QUALITY]** (`conversation.quality_line`) in the digest header and /desk: counts only.
  - **Buyer shortlist ranking**: verified cash buyers (recorded purchases, a buy box they stated, replied before; +15) rank above
    agents / brokerages that only match on the ZIP; a realty / realtygroup / realtors / brokerage domain or an agent role is -20 unless tagged
    buyer.
  - Older tests pin the pre-v6.6 behavior (conftest `_pre_v66_defaults`: conversation, sms_safe, NEVER_SILENT, salvage, TOUCH1_SHORT off).
- **v6.7 no photo asks on listed houses, 2026-12-10** (`engine/listing_media.py`, `tests/test_v67_listing_photos.py`; agents complained the photos are
  already on Zillow / Realtor.com): `listing_has_photos(*sources)` = an explicit `photos_online` flag, else `photo_count` >= 3, else a live MLS
  listing on record (MLS id / listing URL / days on market / list price, or an ask with a listing agent); partner / buyer / inbound / off-market
  tracks are never "online". When it is true no writer asks for photos, pictures or a video: reply templates, the negotiator's fallback and call
  lines, `walkthrough_policy.line` / `walkthroughs.walk_ask`, `conversation.next_step`, salvage, `sms_safe`, the written-offer note, SMS fallbacks,
  the CEO negotiator, the dispo reframe, Touch 1 and the sniper opener (both ask about condition the listing doesn't show), Touch 2 (no photo
  invite). They ask what the listing can't answer instead (`listing_media.MEANINGFUL`: motivation / timeline, the seller's net, roof / furnace /
  water-heater ages, occupancy, other offers), never one already asked or answered. The model prompts (`reply_brain.INSTRUCTIONS`,
  `negotiator_spec.PROMPT_ADDENDUM`) forbid it via `DEAL_FACTS.listing.photos_online`; `reply_brain` rejects `asks_for_photos_already_online`; the
  SMS gate refuses a draft that asks; `auto_negotiator.scrub_media_asks` strips the ask from any automatic e-mail reply at send time (the
  operator's own replies are untouched). Off-market houses still get the recorded-video ask. conftest `_pre_v67_defaults` pins it off for older
  fixtures.
  **Negotiating "not interested" is no opt-out** (`core/opt_out.py`; an agent's "my seller will consider your offer ... a little flexible ... not
  interested in discounting too much" was marked an opt-out and the thread died): `scrub()` replaces "not interested in <a negotiation term>"
  (discounting, going lower, a lowball, repairs, credits, financing ...) before every opt-out / hard-stop / dead reading: the reply engine's
  classify and send-time check, `national_autopilot.is_hard_stop`, `reply_negotiator.parse_reply` / `hard_pass`, `hot_reply_alerts`
  thread status, `conversation.facts`, `deal_ledger` (buyer withdrawal, revival: "seller will consider" / "flexible" now revive a DEAD deal)
  and `firm_outbox.classify`. A model STOP on such a message goes to the operator as REVIEW, never the do-not-contact list
  (`ai_negotiator._negotiating_not_a_stop`). "Not interested", "not interested in selling / your offers", stop, remove me, do not contact
  still stop everything (`tests/test_v67_opt_out_intent.py`).

- **v6.8 buyer-first disposition, 2026-12-10** (`engine/buyer_first.py`, `tests/test_v68_buyer_first.py`; an accepted deal had reached 0 buyers after
  acceptance): a deal is READY when the seller floor is at or within $10K of our ceiling, our number is in writing past INQUIRY, the agent
  said "make an offer" with a ceiling on file, or the old triggers (accepted / UNDER_CONTRACT / BUYER_HUNT); never PA / blocked states,
  no-wholesaler or no-assignment deals. READY stamps `buyer_ready_at` (start of `buyer_shortlist.tick`), `trigger_at` reads it, so the
  shortlist's top 10 are staged that same cycle; `metro_blast_block(ready=True)` skips the FLOOR_CONFIRMED stage rule (still refuses a floor
  over ceiling + $10K); `desk_dispatch.hunting` includes READY deals (pool mailboxes, lane -1). Every skipped buyer pitch writes a reason
  code on its action (`last_skip`, once per change); a verifier that can't answer (UNVERIFIED_FAIL_CLOSED / UNCERTAIN) no longer blocks a
  buyer whose stored verdict is SAFE (INVALID still does); cold buyer e-mails greet by first name. Conversation kind `buyer_pitch`: the warm
  limits count per deal (a new deal is news), one follow-up per deal after 48 h, 2 buyer pitches a day. Two price-free follow-ups (48 h,
  5 days) to pitched buyers who never answered. 24 h after READY with fewer than 5 REAL buyers reached (recorded purchases / buy box /
  replied; never a listing agent or untagged brokerage): one [BUYER-COVERAGE] with the skip reasons, metro sourcing now and a
  P1_BUYER_BLITZ for the ZIP. [BUYER-CONFIRMED] once per confirmed buyer; [INSPECTION-CLOCK] once a day for an accepted deal with no
  escrow (with the `emd_tracker --open` command). Buyer replies asking for media / the address / details / video / "send it" are answered
  by `buyer_packet_reply` (redacted summary + the "Confirmed" ask; a pass is not). `python -m engine.buyer_first --status`.
- **v7.4b rules responder hotfix, 2026-12-13** (`tests/test_v74b_offer_out_and_greeting.py`; inside the v7.4 code freeze): the deterministic rules
  path (`ai_negotiator._fallback`, run first in live modes) sent fresh / bumped numbers on threads whose real offer was typed in Gmail (two
  threads that day: a $43K then $48K after an $80K offer and an e-signature request, and a $67K after a $65K offer). `offer_already_out(c)`
  (`OFFER_OUT_GUARD`) now reads a stage past FLOOR_CONFIRMED (or FLOOR_CONFIRMED with no seller number in this message), a contracted deal,
  a number in the thread history the desk never sent (`written_offers`, deposits ignored), or a contract sent for signature; any of those
  plus a price / contract message = no number from the rules path and the message goes to the approval queue (HOLD_OFFER_OUT). When the only
  evidence is the desk's own ladder / recorded offers (`DESK_LADDER_OUT`) the first pass hands the message to the model path (two-number limit,
  self-audit). `_working_counter` also counts Gmail-typed numbers. Greeting: `reply_brain.first_name` reads the signature from the agent's own
  words only (quoted history cut) and `clean_name` never returns the operator's own name ("Hi Maharsh," to an agent).
- **v8.1 conversation, routing and send fixes, 2026-12-16** (`tests/test_v81_reply_and_routing.py`, `tests/test_v81_throughput_and_cold.py`; older
  fixtures pinned by conftest `_pre_v81_defaults` / `V81_SWITCHES`, which also sets PRIMARY_DESK_CAP / COLD_METRO_WHITELIST to "off"). Code is
  locked through 2027-01-01 after this release (operator).
  - **Polite passes** (`text_rules.polite_pass`: "No thank you", "Pass", "I'm good, thanks", short, no question or number): no reply, never
    [SMS-STUCK] / [UNANSWERED] / the redraft sweep; a seller pass sets the deal DEAD `passed_this_deal` (never a signed deal), a buyer pass marks
    that buyer passed on the latest pitched deal and routes them to the metro's contracted deal (`deal_routing.cross_pitch`) unless they passed
    on it. When every SMS draft is refused, `sms_negotiator.rewrite_candidates` strips repeated sentences and numbers and offers fresh price-free
    lines before [SMS-STUCK].
  - **One price**: the ladder restates our number until the seller moved (`offer_ladder.NO_RAISE_WITHOUT_COUNTER`, `seller_moved`); a signed /
    accepted deal's stored buyer price is the only buyer price (`anthropic_dispo_brain.CANONICAL_BUYER_PRICE`), the dispo ladder's step wins
    over a v8.0 canonical spec (`deal_ledger.LADDER_IS_CANONICAL`), and at send time a buyer text / e-mail figure within 0.5x-1.3x of the deal's
    one buyer price is rewritten to it (`sms_transport.canonical_buyer_price` / `canonical_price_text`; ARV / rehab / rent / comp figures kept).
  - **Buyer routing** (`engine/deal_routing.py`): one pitch per (buyer identity, property): company names normalized, e-mail and phone of one
    buyer folded; staged pitches dedupe by identity; a buyer reply on one deal may route to the metro's UNDER_CONTRACT deal unless they passed on it.
  - **Buyer e-mail packet** (`sms_negotiator.packet_snapshot`): a buyer who asks for details by e-mail gets a real snapshot (location, layout,
    rehab and ARV bands, HUD rent, price band, close) and the "Confirmed" ask; street, sq ft and exact price only once unlocked or contracted.
  - **SMS priority** (`sms_transport.sms_tier`): 1 under contract, 2 offer out / FLOOR_CONFIRMED / walkthrough / BUYER_HUNT, 3 BUYER_MATCHED,
    4 the rest. A warm deal's buyer pitch is held by the per-deal limit, not the cross-deal cold cap (`conversation.WARM_DEAL_PITCH`). An Indiana
    buyer text refused for the missing statutory lines gets them prepended and is checked again (`sms_transport.STATE_DISCLOSURE_TEXTS`).
  - **Primary mailbox** (`national_autopilot.PRIMARY_DESK_CAP`, env, default 0, "off" = none): nothing automated starts from the primary (cold,
    Touch 2, pitches, partner notes, offer letters); an answer in a thread someone started with the primary still leaves from it
    (`daily_cap_block(thread_reply=True)`, the mailbox's own 24-hour cap still holds).
  - **Cold whitelist** (`COLD_METRO_WHITELIST`, env, default Columbus, Detroit, Memphis, Birmingham; "off" = all): a cold seller e-mail or Touch 2
    outside those metros is held (`cold_metro_block`, via `buyer_targets.market_label`), never dropped. Partner / buyer notes are not affected.
  - **Duplicate LOI guard** (`offer_letter.duplicate_letter`, 24 h): a second offer letter on one deal inside 24 hours is marked "duplicate" and
    never sent; `ai_negotiator` drops a pending letter that is one.
  - **Questions and closes**: the listing description counts as answered (`zero_reask.listing_text`, `LISTING_AWARE`); counter shorthand is read
    ("countering 54, may get him to 49k" = floor $54,000, soft $49,000; "anything under $130k was rejected" = never offer under it;
    `deal_ledger.counter_facts`); `deal_ledger.close_reason` sets DEAD on a retail flip with a hard no, "don't waste my time", or under contract
    elsewhere (never our own signed / accepted deal, never "after we have an accepted offer").
  - **Vendors** (`auto_negotiator.is_vendor_sender`, `VENDOR_DOMAINS` + env): lenders, title / escrow / abstract companies and listed brokerages
    are notices, never answered and never [UNANSWERED].
  - **Competing offer** (`ai_negotiator.COMPETING_REPLY`, `sms_negotiator.COMPETING_TEXT`): besides the [CALL-NOW] / push, one urgent price-free
    answer per deal ("I can close as-is, all cash, in 14-21 days ... What price and terms would win it today?") with only the approved
    proof-of-funds line (it comes with the signed purchase agreement); if the e-mail can't be scheduled it goes to the approval queue.
  - **The written offer already out** (v8.1b, `offer_letter.written_offer_out`, `WRITTEN_OFFER_OUT`): before any answer about a written offer the
    desk reads the ledger (`written_offer_sent` / `_sent_at` / `_to` / `_price`), its own sent letters and the Gmail Sent header cache of every
    mailbox (a message to the agent, or the address they gave, whose subject names an offer / LOI / proof of funds and the house). When one
    is out: the agent hears it is already in their inbox (`already_out_sms` / `already_out_email`), no second letter at or under that number,
    no [APPROVE-CONTRACT] or comps underwrite for it, and a draft saying it "will follow" / was not sent (`NOT_SENT_CLAIM`) is refused in the
    SMS gate and the self-audit (an operator-typed e-mail only warns).
  - Not done: the Duet `#model-trainer-audit` example packs (Dec 13 / 14 / 16) were not found on the Mac, the VM, Gmail or Drive; their 36
    cases are added only once the operator supplies them.
- **v8.1.1 overnight fixes, 2026-12-17** (`tests/test_v811_overnight_fixes.py`; older fixtures pinned by conftest `_pre_v811_defaults` /
  `V811_SWITCHES`; the code lock through 2027-01-01 resumes after this release):
  - **Number screen before Telnyx** (`engine/number_screen.py`): Dec 16 had 54 Telnyx 40021 refusals ("Destination is not a mobile phone"),
    52 of them operator texts (`send_operator_text` ran no carrier screen; a number we had texted before was never looked up; an unknown
    line type always went). `check(gateway, phone, now, reply=)` runs before the number reservation in `send_operator_text`,
    `send_program_text`, `_dispatch_program` and `send_reply`, and again in `SMSGateway.send_sms` (`SMSNonMobile`) for every key: bad
    digits (not 10, toll-free, 900, 0/1 area code or exchange, N11), a cached non-mobile line type, or a lookup that says not mobile ->
    never texted, marked e-mail-only on every deal row (`sms_email_only`, `agent_sms_email_only`), pending text pitches skipped, and the
    number stopped only when it never texted us; a lookup that can't answer holds a cold / operator text (`line_type_unknown`) and lets a
    reply go. `SCREEN` off restores the old paths.
  - **Human handoff** (`engine/sms_handoff.py`, store `sms_handoff.db`): an inbound text asking for a person ("transfer me to a human",
    "real / live person", "are you AI / a bot", "train your AI"; never "real estate") halts every automated text to that number
    (`SMSHumanHandoff` at the gateway for any key but the operator's own `op-` / `correction-` texts) and sends ONE `[CEO-ACTION]`
    (`desk_alerts` kind HUMAN-HANDOFF) with the deals that number holds; later texts still reach the operator as [SMS-REPLY].
    `python -m engine.sms_handoff --list | --release PHONE`.
  - **"Confirmed" stays on the deal** (`sms_negotiator._anchor_deals`, `ANCHOR_AFTER_CONFIRM`): a buyer's "Confirmed" to our latest text
    that asked for it (14 days) unlocks the deal that text was about (street or market named in it, else the one deal pitched to that
    phone), and later questions from a confirmed buyer stay on it; never "Which deal were you confirming?" / "no deal matched".
  - **Honest buyer price** (`buyer_price_context`, `honest_buyer_problem`, `HONEST_BUYER_PRICE`): buyer texts carry our real target
    (the canonical buyer price banded to $5K, else the ladder ceiling + $5-10K, else "my number isn't set yet"); "under contract" only on a
    signed deal; never "I don't know what I'm asking"; the teaser's spread is ARV - our buyer price - rehab, only when all three are on
    record (it had shown ARV - price as the spread).
  - **Pool fallback** (`desk_dispatch.POOL_FALLBACK`): a hunt pitch whose buyer's old thread sits in the held primary goes from a pool
    mailbox (Dec 16: 50 expired `no_pool_mailbox`); owner-first never picks the primary for a hunt pitch. The digest status line is the
    fleet's (`national_autopilot.fleet_status`: "running: N of M mailboxes sending (paused: primary held by the operator)"), not the
    primary's hold.
- **v8.2 hardening, 2026-12-17** (`tests/test_v82_hardening.py`; older fixtures pinned by conftest `_pre_v82_defaults` / `V82_SWITCHES`; the operator
  lifted the code freeze for this release):
  - **Active deals** (`deal_ledger.active_buyer_deal`: under contract, buyer hunt / matched, floor confirmed, walkthrough, an accepted seller, a written
    offer on record or any offer made; never DEAD, no-wholesaler or no-assignment): their buyer pitches are never held by the cross-deal cold cap
    (`conversation.ACTIVE_DEALS_V82`; the per-deal limit now reads `deal_touches_2`). Dec 16: 797 pitches skipped `cold_cap` on live deals.
  - **Pool roll and revival** (`desk_dispatch.POOL_ROLL`, `REVIVE_V82`, `revive_active_skips`): a cold pitch with no chosen mailbox rolls to the
    least-used healthy pool mailbox (never the primary); pitches on live deals skipped `cold_cap` or expired `stale_gt_2h` / `mailbox_cap_or_gap` /
    `no_pool_mailbox` in the last 72 h go back to pending once (`revived_v82`); `buyer_shortlist.KEEP_PENDING_V82` keeps a pending pitch on a live deal
    72 h (a reserved row still expires after 2 h).
  - **Sellers wait for buyer pitches** (`national_autopilot.seller_hold`, `BUYER_PITCHES_HOLD_SELLERS`, `desk_dispatch.buyer_pitches_waiting`): while
    e-mail pitches on live deals wait for a mailbox, no cold seller e-mail or Touch 2 goes before 2 PM ET; after 2 PM sellers go only when the pool
    mailboxes' spare capacity is larger than the waiting pitches. `st["seller_hold"]` says why.
  - **Buyer price pin** (`deal_ledger.pinned_buyer_price`, `PIN_PRICE`; `scripts/pin_buyer_price.py --street --state --price [--disclosure ...]
    [--require-commitment on|off] [--clear] [--dry-run]`): the pin wins over the canonical spec, the dispo ladder's step and every buyer-price reader
    (`sms_transport.canonical_buyer_price`, both `_target_price`s); `dispo_ladder.ladder_pass` never steps a pinned deal; `buyer_disclosures` print
    as "Disclosure: ..." above the footer of every buyer pitch (`desk_dispatch.with_disclosures`). The pin and its text live on the VM only.
  - **Strict buyer verification** (`offer_ladder.STRICT_COMMIT`, deal flag `require_buyer_commitment`): no seller-side number until a buyer confirmed
    non-circumvention and committed a price with proof of funds on file (`committed_with_pof`), and never above that buyer's number.
  - **One stop list for texts** (`engine/dnc.py`, `ComplianceLedger.is_suppressed`): Dec 16 a pitch reached a contact who had texted a removal
    request on Dec 12 in words the classifier of that day missed; it learned them on Dec 14, but no stored text was re-read. Now every text's
    suppression check re-reads that number's stored inbound texts with today's classifier (the last stop / START wins) and reads the national stop
    book's `do_not_contact_phones`; a hit writes the `dnc` row at once (self-heal). `python -m engine.dnc --rescan` back-fills every number.
  - **40012** is a bad number, not a carrier-brake strike (`sms_transport.CARRIER_REJECT`); a delivery receipt with it records the line as invalid and
    marks the number e-mail-only on every deal (`sms_ineligible`). `number_screen.count_refusal` / `counts(day)` keep pre-screen refusals per Eastern
    day and reason in `number_screen_counts.json` (14 days).
  - **Fact ledger** (`engine/fact_ledger.py`, `ENABLED`): reply_brain and the SMS negotiator get `fact_ledger` (known facts, what was sent, the last
    offer; the buyer price only on buyer threads) plus RULES (answer first, never re-ask, never "will follow" once sent, one concrete next step);
    `problems` refuses "proof of funds will follow" once it went out (the written-offer case is v8.1b's).
  - **[CONVO-QUALITY]** counts distinct (person, kind, reason) holds and only inbound that asked a question or named a number from someone not
    stopped; the same refusal is written once an hour (`DISTINCT_REFUSALS`). Dec 16: 24,049 refusal rows were 218 distinct holds.
  - **AI budget window** (`anthropic_client`): `AI_DAILY_CAP_AFTER_USD` / `AI_MODEL_POLICY_AFTER` apply once `AI_OVERRIDE_UNTIL` passes (was the
    built-in $3.00 / lean); until `AI_PREMIUM_REPLIES_UNTIL` the policy is normal and a reply on an active deal never takes the $0 template
    (`premium_window`). Values are set in the VM's environment files, never in code.
- **v8.2.1 / v8.2.2 lockdown, 40002-safe texts, Confirmed routing, 2026-12-17** (`tests/test_v822_lockdown.py`, `tests/test_v822_duet_golden.py`;
  older fixtures pinned by conftest `_pre_v822_defaults` / `V822_SWITCHES`):
  - **What happened.** At 10:01 AM ET a cloud scheduled task ("Hamilton price-cut decision") e-mailed the listing agent of a SIGNED deal from the
    primary, through the Gmail connector, asking for a lower price. The VM never saw it. Three Hamilton tasks were disabled.
    **Rule for every Claude session and scheduled task:** never send anything through a connector to a seller, a listing agent or a title company
    on a contracted deal, or from the primary mailbox, unless Maharsh's own words in this conversation ask for that exact message. No routine or
    trigger may hold such a send.
  - **Lockdown** (`engine/send_lockdown.py`; env `SELLER_SIDE_LOCK`, `PRIMARY_AUTOMATED_LOCK`, both on by default): `national_autopilot.send_smtp`
    refuses any external automated send from the primary, and any automated send to the seller side of a signed deal (the ledger's contracted deals
    plus each active escrow's agent and title e-mails). It refuses before signing in (`DispatchBlocked`). `account_cap` is 0 for the primary.
    `auto_negotiator.check_reply` applies the same rule. The SMS gateway raises `SMSSellerLocked`. Only the operator's own sends, wrapped in
    `send_lockdown.operator()` (`mail_hub --reply`, approvals, `--send-at` items), pass. On Day 8 `emd_tracker` treats a signed deal as manual-cancel:
    [APPROVE-CONTRACT] with the staged notice, never an automatic cancellation.
  - **40002-safe cold texts** (`engine/sms_cold_copy.py`, `sms_transport.COLD_COPY` / `COLD_PACING`): a program text to a number that never texted us
    is one segment under 155 characters, with no `$`, link, "cash / discount / deal / urgent", blank line or dash. It is rotated over 6 variants and
    names only the deal's `cold_area` (or the city; a city only in MI / AL). "Vacant" appears only from the facts, and a closing date only on a signed
    deal. Numbers go in e-mail and in reply #2. The cold and follow-up lanes are paced `COLD_SMS_GAP_SECONDS` (120) apart, doubled after a spam strike.
    `scripts/pin_buyer_price.py --cold-area "<area (ZIP)>" --cold-kind rental` sets the area and kind and refuses a street.
  - **Buyers**:
    - `dispo_ladder.unique_confirmed` de-duplicates [DEAL-AT-RISK] lists and price updates by buyer identity.
    - The e-mail packet carries the deal's disclosure lines and leaves from a pool mailbox (`national_autopilot.pool_sender`).
    - A buyer reply on a deal whose disclosures name a showing (Supra / walkthrough) carries that line once, and again whenever they ask about
      access (`sms_negotiator.showing_line`, checked against `in_person_problem` and the walkthrough policy).
  - **Confirmed** (Dec 17: `_anchor_deals` raised NameError DESK_PITCH_KINDS on four confirmations since Dec 15; fixed in v8.2.1): a "Confirmed" from
    a phone we pitched routes as a buyer even when it isn't in the registry (`CONFIRM_ROUTES_BUYER`). A crash in `handle()` writes its reason on the
    trace ("error <Type> ... answer by hand if nothing goes") before re-raising. A short-code or unparseable number on the Telnyx webhook is logged
    and dropped, never a 500.
  - **Duet training packs** (`tests/fixtures/golden/duet_packs_dec12_15.json`): 54 anonymized regression cases from the operator's Dec 12-15 packs.
    The tapback and opt-out gates are scored offline; the model-behaviour cases are for the live golden replay.
  - **Buyer copy on a signed deal** (`contract_blast.scrub_buyer_deadline`, `BUYER_DEADLINE_SCRUB`; operator rule Dec 17): every buyer pitch
    (`desk_dispatch`), buyer text reply and packet drops each sentence that names the inspection period / deadline, a cancellation, or the
    deal's inspection end date (from its escrow). Urgency to buyers is only the closing cutoff and the offers deadline in the deal's pinned
    disclosure lines. A buyer text that would be empty is not sent ("answer by hand").
  - **Written offer restates the number on the table** (`conversation.may_send(restate_written=True)`, `RESTATE_WRITTEN`,
    `offer_letter._restatable`): an LOI the agent asked for may repeat the latest number we texted or e-mailed (it was refused as
    `repeat_number` while the ladder refused anything higher, so no letter could go). Never an older number, never one they turned down.
  - **Catch-all buyer addresses** (`desk_dispatch.CATCH_ALL_GMAIL`): a CATCH_ALL verdict no longer parks a buyer pitch as
    `recipient_not_verified`; it goes from a Gmail pool mailbox with room (never a Workspace seat, never the primary), else waits
    `catch_all_waits_gmail_pool`.
  - **Listing API** (`listing_intel.ACTIVE_ONLY`, env `LISTING_INTEL_SCOPE`, default "active"): RealtyAPI / ZillAPI / RentCast evidence only for
    deals under contract, accepted, floor confirmed, walkthrough booked or in buyer hunt (RealtyAPI reached 140 of its 212-call cap on Dec 17).
  - **Packets** leave from a pool mailbox; with no pool mailbox free the packet waits ([PACKET-NEEDED]) and the buyer's text still goes.
  - **Spam hold** (`sms_transport.spam_hold`, `SPAM_HOLD`): two spam / policy rejections (40002 ...) on one number within 24 h hold that
    number's cold, follow-up and program texts until 24 h after the last one; replies still go. It is read from the ledger, so a restart
    can't clear it (Dec 17, 1:17 PM: the 4th 40002 went out 25 s after a restart because `carrier_brake` lapses 30 minutes after the last
    attempt). `--pool-status` shows "cold held".
- **v8.2.3 hot-fixes, 2026-12-17** (`tests/test_v823_hotfixes.py`, `tests/test_v823_reveal_address.py`):
  - **NameError in the signature cleaner**: `human_copy.apply_mailbox_signature` called an undefined `brand_name()` (now `brand()`) for any line
    after the sign-off it didn't recognize; the Hamilton "Disclosure: ..." lines reached it and the sender's first tick after the 1:29 PM restart
    died, so no pool e-mail went out. `test_no_undefined_names_in_runtime_code` runs pyflakes (dev extra) over engine / scripts / core / db /
    swarm / web and fails on any undefined name (annotation-only `Any` and the except-closure `exc` excepted).
  - **Offer letters retry only unfinished rows** (`offer_letter.RETRYABLE` = pending, reply_queued, reserved, unknown; `STRICT_STATUS`): any other
    status, an operator hold such as "held_ops" included, is held by `send_pending` and `dispatch` and never sent by software (1:29 PM: a
    parked $68K letter went out at the restart).
  - **Operator address reveal** (`outreach_policy.reveal_address_ok`, `REVEAL_ADDRESS_FLAG`): ledger `reveal_address_pre_confirm` (the boolean
    True, set only by `scripts/pin_buyer_price.py --street ... --reveal-address on|off`, which refuses a gated state) lets buyer copy on that one
    deal name its street before "Confirmed". Never in MI / AL, a state whose gate entry has `no_property_marketing` or isn't `allowed`, an
    inquiry-only / not-cleared / blocked state, a deal with no state, or when the rule file can't be read. The listing agent's e-mail, phone,
    name and brokerage stay protected until a signed agreement whatever the flag says.
  - **Front tags** (`contract_blast.front_tagged`, `FRONT_LANE` 5, `FRONT_TAGS`): a deal's operator list `front_tags` (set only by
    `scripts/pin_buyer_price.py --street ... --front-tag TAG` / `--clear-front-tags`) puts every buyer whose Duet sheet tag names one of them
    ahead of that signed deal's other contract pitches, already-staged pitches included. Ordering only; every send gate is unchanged.
  - **Duet importer merges, never drops** (`scripts/import_duet_buyers.py`, `tests/test_v823_duet_merge.py`): a sheet row that matches a known
    buyer by e-mail, phone or person + metro brings its new tag(s), a missing e-mail / phone, or a second e-mail (kept as `alt_emails`,
    never pitched separately) through `merge` under the registry lock, counted `updated`; only a row with nothing new is a `duplicate`. The
    name match uses the PERSON's name (the company only when no person is named): the old company key collapsed every buyer's agent of
    one brokerage into the first (Dec 17: 117 Hamilton-tagged sheet rows with an e-mail, 55 of those e-mails in the registry).
  - **RealtyAPI pause**: `API_QUOTA_REALTYAPI=0` in the VM's .env stops every automated RealtyAPI call (only `listing_intel` makes them,
    through `api_quota.claim`); ZillAPI, RentCast and ATTOM evidence still run. Remove the line to resume.
- **v8.2.4 reply-engine pass limit, 2026-12-17** (`tests/test_v824_reply_pass_limit.py`): a `mail_hub.py --auto-run` pass started at 2:04 PM
  ET spent 15+ minutes in `GmailIO.thread_messages` downloading the Hamilton contract thread (every message whole, attachments included, a new
  IMAP login per folder; the socket kept receiving, so the 30 s read timeout never fired) while it held `.auto_negotiator.lock`, and every
  2-minute tick skipped "another pass is running". Now: (1) a pass has a hard wall-clock limit (`AUTO_NEG_PASS_SECONDS` 600, sweeps
  `AUTO_NEG_SWEEP_SECONDS` 2400): `PassTimeout` in the main thread releases the lock, every thread's stack goes to the engine log, and 30 s
  later the process exits outright; `kill -USR1 <pid>` prints the stacks of a live pass. (2) A pass that finds the lock held ends any other
  `--auto-run` process older than the sweep limit + 60 s (SIGTERM, then SIGKILL; `mail_hub.pass_processes` reads /proc) and takes the lock.
  (3) A finished pass exits with `os._exit` (`run_cli`), so a pool worker hung on a socket can't keep it alive. (4) Thread history uses one
  IMAP connection per thread, reads each message only up to `AUTO_NEG_THREAD_FETCH_BYTES` (256 KB: headers and the written text come first,
  attachments are cut), and stops once the pass has spent `AUTO_NEG_HISTORY_SECONDS` (240) on history: that message is a thread error, retried
  whole on the next pass and never answered on half its history.

- **v8.2.5 reply drain, Dec 16 pack, burn guard, 2026-12-17** (`tests/test_v825_history_budget.py`, `test_v825_duet_pack_dec16.py`,
  `test_v825_burn_guard.py`; older fixtures pinned by conftest `_pre_v825_defaults` / `V825_SWITCHES`):
  - **The history budget started too early** (3:11 and 3:18 PM passes: read 33, matched 16, answered 0, 21 errors "history budget
    spent"): v8.2.4 started `AUTO_NEG_HISTORY_SECONDS` when the pass's GmailIO was built, so the inbox read used it up before the first
    thread. Now the clock starts at the first thread read (`HISTORY_LAZY`), the first history of every pass always completes, and the
    Subject search is ANDed with the counterparty (`SUBJECT_SCOPED`: From in INBOX / Spam, To in Sent), so a common subject no longer
    pulls every thread that shares it.
  - **A yes to our check-back ask gets no reply** (`text_rules.checkback_ack`, `CHECKBACK_ACK`; pack failure 16): a short reply made only
    of yes / courtesy words, no question or number, right after our "may I check back in a few weeks?" text; `sms_negotiator` sends
    nothing and stamps the agent's deals `checkback_at` (+21 days, `record_checkback`); the redraft sweep and [UNANSWERED] skip it.
  - **A live conversation is not cut off by the daily answer cap** (`conversation.ENGAGED_ANSWER_EXEMPT`; pack failure 15): an answer to
    someone who wrote us in the last 24 hours is held only by the anti-loop ceiling (`ENGAGED_ANSWER_CEILING` 30 a day).
  - **Training pack** `tests/fixtures/golden/duet_pack_dec16.json` (16 SMS cases, anonymized). One rule name: `no_reply_to_ack` (the old
    `no_reply_to_tapback` is renamed in both packs; `source.gate_aliases` maps it). "Transfer me to a human" / "train your AI" stay the v8.1.1
    human handoff (field `desk_rule`), whatever the pack's ideal reply says.
  - **Replay** `scripts/replay_sms_pack.py` runs every SMS case through the real `sms_negotiator._choose` (prompt, gates, redraft,
    templates) and scores it (must / must-not words, price in sentence 1, closing step, Confirmed template, in-person). Default offline
    (no model: audits the template layer, $0); `--live --allot N --samples K` under `engine/burn_guard`. Nothing is sent. Report:
    `data/brain/replay_sms_<stamp>.json`.
  - **`engine/burn_guard.py`** `check(job, allot, worst, now, baseline=)`: refuses at the job's allotment (its own ledger rows, or the
    day's growth since `start()` for a job on the live paths), at AI_DAILY_CAP_USD read from the env FILES (never the process env), or at
    `BURN_STOP_ET` (18:20; the billing cycle rolls over at 6:30 PM). Read-only; fails closed.

- **v8.2.6 thread history by Gmail thread id, 2026-12-17** (`tests/test_v826_thread_id_history.py`; older fixtures pinned by conftest
  `_pre_v826_defaults` / `V826_SWITCHES`): v8.2.5 went live at 3:41 PM and the 3:49 / 4:01 PM passes still answered 0 with 24 "history
  budget spent". One history ran an IMAP search per Message-ID / References / In-Reply-To needle x 3 headers x 3 folders (a long thread's
  References made ~90 searches), and messages were taken oldest first every pass, so the same ones were deferred again and again. Now
  (`THREAD_ID_SEARCH`) the inbound message's Gmail thread id (`gmail_thread_id`: `UID FETCH (X-GM-THRID)`) is read once and each folder
  gets one `X-GM-THRID` search, plus the Message-ID it answers and the counterparty-scoped subject (no thread id = the old needle
  searches); each history also has its own `AUTO_NEG_THREAD_SECONDS` (90) limit inside the pass budget; and (`DEFER_LAST`,
  `pass_order` / `record_deferred`, state key `history_deferred`, at most 300 rows) a message deferred on earlier passes goes after the
  ones not deferred as often. Each history logs "history <mailbox> N msgs N searches N.Ns thrid=y|n [deferred]". The SMS-pack replay
  never scores an unfilled "{placeholder}" expectation.

- **v8.2.7 batched thread bodies, one read per Gmail thread, 2026-12-17** (`tests/test_v827_thread_batch_and_cache.py`): v8.2.6 still answered 0
  (4:23 and 4:31 PM passes: read 41, matched 20, 22 deferred). One 29-message primary thread took ~90 s per read (29 one-at-a-time 256 KB body
  fetches), three new messages in that one thread each read it again, and the 20 messages the pass never reached were counted as deferred like
  the slow ones, so the order never changed. Now `fetch_partial` reads a thread's bodies `BODY_BATCH` UIDs per round trip (a UID the answer
  leaves out is fetched alone; `THREAD_BATCH_FETCH`); `GmailIO.thrid_cache` / `thrid_failed` (`THRID_CACHE`) read each Gmail thread once per
  pass for every new message in it, and a thread that ran out of time defers its other messages at once; `record_deferred(started=)`
  (`DEFER_STARTED_ONLY`, `GmailIO.history_started`) counts only messages whose history read began. The history log adds " cached".
- **v8.2.9 answered once, no crash on a bare comma, 2026-12-18** (`tests/test_v829_answered_once.py`): Dec 18 the reply engine re-sent one
  scheduled reply 6 times (pool8), 3 times (pool3) and twice each on pool1 and pool5, and completed no pass after 11:13 AM ET.
  `deal_ledger.seller_number` raised ValueError on "asking price is, ..." (the FLOOR figure group captured a bare ","); the pass died after
  `run_scheduled` had sent an item and dropped it from memory but before `save_state`, so the next pass sent it again. Now every figure
  goes through `deal_ledger._figure` (no digit = no number), and `send_reply` refuses a second answer to the same source message from the
  same mailbox to the same person within 72 h (`auto_negotiator.already_answered`, `ANSWERED_ONCE`): it reads the outbox (written before
  SMTP; `extra.source_message_id` / `log_entry.in_reply_to`, CONFIRMED_FAILED ignored) and the send log, fails closed when they can't be
  read, and returns `ReplyResult.duplicate`. A duplicate drops the scheduled item (`scheduled_duplicate`), the AI pending send
  (`duplicate_held`) or the AUTO_QUAL item, and saves state. The operator's own replies (`send_lockdown.operator()`) are exempt except
  scheduled ones (`send_reply(once=True)`).
- **v8.2.10 manual takeover in every mode, 2026-12-18** (`tests/test_v8210_human_only_all_modes.py`): `ai_human_only` was checked only outside
  the live modes, so in priced_live the engine still answered a taken-over thread by itself. `ai_negotiator.human_only_hit(st, key, rec,
  street)` (thread key, normalized street or canonical property id) now sends the message to the approval queue in every mode
  (`HUMAN_ONLY_ALL_MODES`), `send_due` cancels a reply scheduled before the takeover into the approval queue (`human_only_held`), and
  `routine_replies.release` never auto-sends a draft on a taken-over thread (`routine_human_only`). Rollback: the switches set False.

- **v8.2.11 distribution standard, property record, reply categories, 2026-12-18** (`tests/test_v8211_distribution_channels.py`,
  `tests/test_v8211_property_record.py`; older fixtures pinned by conftest `_pre_v8211_defaults` / `V8211_SWITCHES`). Buyer copy had called a
  house "vacant" ("Confirmed with agent") with no agent statement on record.
  - **Occupancy only from evidence** (`deal_ledger.occupancy_statement`, `OCCUPANCY_STRICT`): a plain statement in the agent's own words (not a
    quoted ">" line, a question, a negation, a future / conditional or a land lot) sets `facts.occupancy` with `occupancy_evidence`;
    `property_record.buyer_occupancy` (`VERIFIED_OCCUPANCY_ONLY`) shows it only with that evidence, a verified record value or
    `occupancy_verified`; otherwise buyer copy says "Not yet verified" (`dispo_launch.occupancy_line`, photo_packer, the teaser, SMS).
  - **One property record** (`engine/property_record.py`): private fields (contract price, ceiling, buyer max, fee, seller floor, inspection
    dates, agent / title contacts) kept apart from `buyer_view` (past dates dropped); `leaks(text, deal)` finds a private number, the inspection
    date or a private contact in buyer copy; `stale_price(text, deal)` a figure near but not equal to the deal's buyer price.
  - **22 reply categories** (`engine/reply_categories.py`): each with the allowed answer, evidence needed, auto eligibility, escalation,
    suppression, next action and a follow-up limit; stops are read first (`core.opt_out.scrub`); price, offer, contract, EMD, commission / fee,
    JV and proof-of-funds categories never auto-answer (`FINANCIAL_OR_BINDING`).
  - **15-channel distribution checklist** (`engine/distribution_channels.py`, one JSON per deal under desk_state/distribution, 17 fields a
    channel, states NOT_REVIEWED .. COMPLETE with checked transitions): a channel with no account or permission can never be COMPLETE,
    `can_automate` is true only for channels we are authorized to automate (Facebook groups and the listing platforms are manual), posts
    respect a cadence, and `claim_contact` keeps one channel per buyer identity per deal (no cross-channel duplicates).
    `python -m engine.distribution_channels --property <canonical id> [--init] [--json]`. Nothing here sends.
- **v8.2.12 hand-handled contacts, 2026-12-18** (`tests/test_v8212_hand_handled.py`; older fixtures pinned by conftest `_pre_v8212_defaults`): a
  buyer flagged `hand_handled` / `human_thread` / `operator_only` / `hand_only` on ANY deal (2026-12-18: a contract-blast text reached a buyer the operator
  handles by hand; the flags were read per deal and no list existed to stop one person everywhere) and every entry of the operator-only list get no automated e-mail or text.
  `send_lockdown.hand_reason(contact)` runs in `email_block` (every outside address), `sms_block` (the SMS reservation), `desk_dispatch.cold_send_block`
  (permanent skip `hand_handled`) and the contract-blast staging loop. The list is `operator_only.json` in the desk state folder (env
  `WHOLESALE_OPERATOR_ONLY`; {"emails", "phones", "domains"}, mode 600, the v8.2.8 format); a damaged list blocks every automated send (fail closed).
  `python -m engine.send_lockdown add|remove|count VALUE` (counts only). Operator sends (`send_lockdown.operator()`, `op-` / `correction-` SMS keys)
  pass. Switch `HAND_HANDLED_LOCK` (default on).

- **v8.2.13 seller acceptance states and confirmed buyers, 2026-12-18** (`tests/test_v8213_acceptance_states.py`, `tests/test_v8213_confirmed_buyer_pitch.py`):
  a Lansing agent's "the seller will accept $X" (X not our number) set `accepted_at` at OUR $53K and started buyer hunting. Now
  `money_safety.acceptance(text, offers)` (`ACCEPTANCE_STRICT`) reads one of counter (their number), conditional (willing subject to POF / a
  written offer / terms), accepted (OUR number, within max($500, 1%)), executed_claim (never sets `contract_executed`) or none (another
  buyer's offer, a question, a non-binding indication); `deal_ledger._record_acceptance` keeps the evidence in `status_evidence` (last 20)
  and a whole-package number (> 2.5x the ask) is never this house's floor. `buyer_first.ready_reason` (`DECLINE_AWARE`) is not ready when
  the seller's counter is out of reach or every offer was turned down, and `mark_ready` (`UNMARK_STALE`) clears a stale `buyer_ready_at`
  on an unsigned deal (`buyer_ready_cleared_*`) and skips its pending hunt pitches ("not_ready"). A buyer who confirmed a live deal never
  gets the generic "closest matches ... Reply Confirmed" pitch again (`anthropic_dispo_brain.CONFIRMED_NO_GENERIC`); their message goes to
  the approval queue, and only an explicit ask for other deals gets a pitch that leaves out the deals they hold.
  One cold buyer teaser (pitch / metro_pitch) per buyer address a day across deals (`desk_dispatch.TEASER_PER_BUYER_DAY`,
  `teased_recently`, skip `buyer_teased_today`, it stays pending; Dec 17-18: five Dayton teasers to one buyer, one per deal); contract
  pitches on a signed deal are not capped by it.
  The operator-only list fails closed once it has existed (`send_lockdown.MISSING_FAILS_CLOSED`,
  `tests/test_v8213_operator_only_missing.py`): a missing `operator_only.json` used to read as "nobody protected". After a successful
  read or an edit, its `.seen` marker (or the edit lock file) records that it existed, and a missing file then refuses every automated
  send. A file that never existed is still empty; to empty the list on purpose, write `{}` to it.
  The v8.2.8 ladder fix is ported here (it was never deployed; `tests/test_v8213_solve_cap.py`): a remembered solve or a top-level
  `buyer_max` no longer outranks the deal's own underwriting (`offer_ladder.SOLVE_CAPPED_BY_UNDERWRITING`, the lower governs; Dec 18: a
  Detroit deal with a $36,500 flip buyer max showed a $62,500 ceiling from a $63,920 top-level buyer max), and a ceiling flagged
  `ceiling_needs_vision_check` states no number until a buyer commits one (`VISION_BLOCK`). A deal with no underwriting still uses the
  queue record's comps buyer max. A locked canonical spec (`deal_ledger.canonical_lock_spec`) no longer puts its typed-in ARV / rehab
  figures into buyer copy (`CANONICAL_FIGURES_OUT`, `figures_unverified`, `tests/test_v8213_unverified_figures.py`):
  `apply_canonical_deal_facts` returns a copy without ARV, rehab, their bands, the rehab tier or the teaser, so contract texts, packets and
  dispo launch pages state the price, layout and HUD rent only.
- **v8.2.14 texts wait for approval, verified facts only, weekend watch, 2026-12-19** (`tests/test_v8214_approval_and_verified.py`; older
  fixtures pinned by conftest `_pre_v8214_defaults` / `V8214_SWITCHES`). Operator directive of Dec 18: automated e-mail AND SMS replies
  approval-only, stop re-checked right before every send, no unsupported facts in a guarded deal's marketing.
  - **SMS approval-only** (`engine/sms_approval.py`, env `SMS_APPROVAL_ONLY`, default on): every non-operator text reaching
    `SMSGateway.send_sms` is stored in `state/sms_approvals.json` (id = hash of key + phone; idempotent; a newer draft to the same phone
    supersedes the older; a sent / rejected draft is never reopened) and raises `SMSApprovalHeld`, after the seller lock and before Telnyx.
    The outbox marks the row `held_approval` (never retried), the redraft sweep and the reply SLA skip phones with a pending draft, and
    each new draft sends one throttled `[APPROVE-REPLY]` alert (kind SMS-APPROVAL). `python -m engine.sms_approval --list | --show ID |
    --send ID [--dry-run] | --reject ID`: `--send` re-checks the seller / operator-only locks and the verified-copy guard, then goes through
    `scripts/sms_send.py` (every gate). Operator keys (`op-` / `correction-`) are not held.
  - **Stop at dispatch** (`send_lockdown.STOP_AT_DISPATCH`, `stop_reason`): `email_block` re-reads the global stop list (state + DNC book,
    `dnc_hit` spellings) before SMTP for every external e-mail, the operator's own included; an unreadable list refuses (fail closed).
  - **Verified facts only** (`engine/verified_copy.py`, env `VERIFIED_COPY`; deal flag `verified_copy_only`): a guarded deal's outbound
    copy may not state ARV, rehab, occupancy, rent, yield, Section 8, bedrooms / size, access or deposit claims, a price
    range, or any dollar figure other than its one buyer price (`price_problem`). Checked at SMTP
    (`smtp_block`), at the SMS gateway (`SMSUnverifiedCopy`), in `desk_dispatch` (pitches retired `unverified_claims`) and before staging
    (`anthropic_dispo_brain` uses `marketing_lines`: the price "total cash, as-is" plus the deal's own `verified_lines`; `dispo_launch`
    builds no launch pack). `deal_ledger._scrub_unverified_facts` (`VERIFIED_FACTS_OUT`) drops those facts from the canonical copy. An
    unreadable ledger refuses text that names a guarded street.
  - **Weekend watch** (`scripts/deal_watch.py`, `wholesale-deal-watch.timer` every 15 minutes; config `state/watch_deals.json` with
    `until`, `services`, `operator_only` and `deals`): read-only; it sends nothing to anyone but the operator. It checks services, pending
    e-mail / SMS approvals, the unanswered count and its age, overdue inbound texts, that every operator-only phone is still refused and
    the stop list reads, and per watched deal: one street match, the guard on, stale-copy actions, a new automated send, and deadline
    warnings at 72 / 48 / 24 / 6 hours (the tightest that applies). One `[DEAL-WATCH]` alert per new problem, again after 6 hours; a failed
    alert is retried next run; it goes quiet after `until`. Status `state/deal_watch_status.json`; `--check --dry-run` prints only.

## Coding standards

- **v8.2.15 watch match and guarded contract copy, 2026-12-19** (`tests/test_v8215_watch_and_guarded_copy.py`): `deal_watch._deal_for` takes
  an exact deal `key` from the watch entry, else one live street match (DEAD rows skipped: a dead "Open title: <street>" row made every run
  report the watched deal missing). On a verified-facts-only deal `contract_blast.urgency_line` / `urgency_short` state no deposit term and
  no second closing line when the verified lines already name the closing, `email_body` never doubles the period, and `sms_body` sends the
  verified lines (never the v7.8 "asking $X" pitch).
- **v8.2.16 no first-come terms, fail-closed watch key, commitment-only buyers, 2026-12-19** (`tests/test_v8216_first_come_and_buyer_commitment.py`;
  older fixtures pinned by conftest `_pre_v8216_defaults`). Operator: "We have not authorized a first-come-first-served commitment" and "Hamilton
  must never display a secured buyer solely because someone confirmed a confidentiality or introduction condition".
  - A verified-facts-only deal gets no urgency paragraph at all (`contract_blast.GUARDED_NO_URGENCY`): no walk window, no "first signed assignment
    takes it"; its own verified lines carry the closing. `verified_copy.BANNED` adds `first_come` ("first come", "first (signed) assignment",
    "first buyer ... takes / wins", "whoever ... first"), so any automated e-mail or text naming a guarded deal with that wording is refused at send.
    Unguarded signed deals keep the v7.5 paragraph.
  - `deal_watch`: a configured `key` never falls back to a street match; a key on a DEAD / closed row, a title or paperwork record, a street without
    the match words, or (with `"contract": true`) an unsigned record is reported as `deal:<label>:key_invalid:<why>` and not watched.
  - Buyers are reported in three counts (`deal_watch.buyer_status`): non-circumvention confirmations only, written price commitments, commitments
    with proof of funds; only the last is `secured`. Inside 72 h of the deadline with nothing secured: `deal:<label>:no-committed-buyer`.
  - `buyer_targets.confirmed_buyer` (`CONFIRMED_NEEDS_COMMITMENT`) needs a confirmed buyer WITH a committed price (or a closed deal): a "Confirmed"
    alone, or the BUYER_MATCHED / WALKTHROUGH_BOOKED stage it can set, no longer ends a buyer hunt or drops a deal from the digest's list, which now
    reads "Deals without a committed buyer".
- **v8.2.17 honest off-market feeder, 2026-12-19** (`tests/test_v8217_offmarket_feeder.py`; switch `OFFMARKET_V8217`, default on). The
  capacity orchestrator's open-data distress feeder (`free_lead_sourcing.ingest_open_data_distress_supply`) ingested 0 on Dec 19 although the
  Detroit target file held 12,470 parcels. Three fixes:
  - A target CSV up to `OFFMARKET_CSV_MAX_DAYS` (14) old is read as is. Re-running an engine inside the feeder's 90 s deadline used the whole
    deadline, so no row was read.
  - Cleveland without its bulk files is `cleveland:no_bulk_strict`. The feeder never passes `--lenient-robots` (a robots 403 is a refusal).
  - An off-market parcel has no ask, days on market or buyer number. The old stub invented a buyer max (ask x 1.15), "viable" and 90 days on
    market. Now only the public-record value is kept (`underwriting.estimate_only`), the item carries `ask_estimated` + `needs_review`, and
    it is appended HELD. Releasing one is the operator's decision.
  - Not changed: the 90 s deadline is shorter than `CONTACT_LOOKUP_MIN_SECONDS` (120), so the feeder never starts a contact lookup. With
    the lookup quotas used up until they reset, that changes nothing today.
  - **Engine-retired approvals are not answers** (`tests/test_v8217_engine_retired_not_handled.py`; switches `unanswered.ENGINE_RETIRE_HONEST`,
    `ai_negotiator.SENT_DECIDES`). When the reply engine SCHEDULED a reply it retired the message's approval as "superseded: handled by the
    autonomous reply engine" before anything went out; a send later cancelled at send time, or dropped when the desk went approval-only, left the
    message unanswered while [UNANSWERED] read it as handled and the orphan re-queue skipped it (the Dec 19 reconciliation found 12). Such a row is
    now ignored by `email_reason` and `orphan_scheduled` (only Sent proves an answer), and a sent scheduled reply records decision "ai_sent". On the
    first scan after deploy the owed messages are listed and re-queued for approval (one [APPROVE-REPLY] each); nothing is sent by itself.
  - **Buyer pitch staging switch** (`anthropic_dispo_brain.pitch_staging_on`, env `BUYER_PITCH_STAGING`, default on): the disposition tick's
    `pitch()` staged new "initial" buyer pitches while every buyer action was on an operator hold (Dec 19 8:41 AM, 6 texts); no switch stopped it.
    `off` stages none; research, shortlists and replies are unchanged.
  - **Scoped repair, 2026-12-19 PM** (`tests/test_v8217_quality_and_routing.py`; older fixtures pinned by conftest `_pre_v8217_defaults` /
    `V8217_SWITCHES`):
    - **Classifier**: "loan contingency" / "contingent on a loan" is not under contract (the old `contingen\w*` matched any contingency);
      "off-market options / properties / deals" is not off the market; title / escrow paperwork (mutual release, release form, escrow
      instructions, EMD refund, disbursement, wire instructions, settlement statement) is `TITLE_ADMIN` (`TITLE_ADMIN_SPLIT`), never
      POF_REQUEST unless proof of funds is named; no draft, the operator answers it.
    - **Human required** (`engine/conversation_quality.human_required`, `auto_negotiator.mark_human_required`, `HUMAN_REQUIRED_HOOK`): a
      request for a person or a call, an objection to AI / automated messages, or frustration ("I already told you") puts the thread on
      `ai_human_only` (thread key, street, property id) and the sender on the operator-only list (`send_lockdown.edit_operator_only`), with
      ONE [HUMAN-REQUIRED] alert per thread. The message still reaches the approval queue. A signature's "Call me: <number>" is not a request.
    - **Conversation quality** (`conversation_quality.review`, run on every routine automatic send: `routine_replies.quality_check`,
      `QUALITY_ALWAYS`): the whole thread must be read (a partial read holds the reply); no question we asked before or they answered; no
      property question while they wait on our price or decision; no promise the workflow cannot keep; at most 3 questions and 110 words;
      no "I reviewed / visited / called / verified"; no tentative statement turned into a fact; no acknowledgment-only reply; no third
      automated message without an answer; any request for a person stops it. Promises we make are tracked (`record_promises`, state key
      `promises`).
    - **Routine lane in approval mode** (`routine_replies.APPROVAL_LANE`, env `ROUTINE_AUTO_IN_APPROVAL`, default off): in shadow_approval a
      queued price-free administrative draft (status / missing-information asks, acknowledgments with a question) may go by itself after
      `ROUTINE_MIN_AGE_MINUTES` (3), inside 6 AM-10 PM recipient-local, through every send gate; never a number, a digit, terms, a promise,
      a media ask, a buy-box answer, TITLE_ADMIN / OPT_OUT / PRICE_* / POF / NO_ASSIGNMENTS / UNDER_CONTRACT / TITLE_LIEN / STATE_HOLD / Spam.
    - **Buyer check-ins** (`buyer_relationships.checkin_block`, `FULL_ELIGIBILITY`; env `BUYER_CHECKINS`): never a listing agent, an address
      the lockdown refuses (stop list, operator-only, hand-handled), or a buyer with a held pitch; an unreadable list or ledger holds them all.
    - **Reply tiers** (`reply_sla.approval_tiers`, hook `reply_sla_tiers` every minute, any day): a pending approval is measured from when
      they wrote: 5 minutes counted, 8 minutes ONE coalesced [REPLY-SLA 8m], 10 minutes ONE [REPLY-SLA BREACH] (each message once per tier).
      Nothing goes to the counterparty to beat the clock.
    - **Polling**: `POLL_EVERY_SECONDS` / `POLL_EVERY_OFF_SECONDS` (defaults 120 / 180, floor 30); the reply engine already runs every 60 s.
    - **Recipient-local cold window** (`COLD_WINDOW_MODE=recipient_local`, `recipient_zone`, `earliest_et` / `latest_et`): 6 AM-10 PM in the
      recipient's time zone inside a 6 AM-10 PM Eastern envelope, Monday-Saturday; Sunday stays closed. Unset = the old windows.
    - **Fleet ceiling** (`FLEET_DAILY_MAX`, default 400): external sends across all mailboxes in 24 h; per-mailbox caps stay stricter.
    - **Lead reserve** (`supply.RESERVE`, env `SUPPLY_RESERVE_TARGET`, default 1,200): the day refill target and the low-supply alarm.
- **No placeholders, mock data or TODO stubs in shipped code.** Every scraper is tested live from
  the terminal before it is called done. Parsers have pytest tests against saved real HTML/JSON
  fixtures in `tests/fixtures/`.
- **Free public sources first** (NJGIN MOD-IV, CivilView sheriff sales, county tax board records).
  When a site blocks automated access (403/Cloudflare/CAPTCHA), **pivot to another public source**;
  do not build bot-detection evasion. Respect robots.txt and terms of use, identify ourselves in the
  User-Agent, rate-limit per host (`core/http.py`), and cache responses on disk.
- **Idempotent ingestion.** Every record has a natural key (parcel_id, sheriff_number, source+ref).
  Re-running an agent updates rather than duplicates. Use `db/repository.py` helpers.
- **Explainable scoring.** Every score stores its component breakdown (`score_breakdown_json`)
  so the briefing can say *why* a lead ranks high.
- Python 3.11+, type hints, `from __future__ import annotations`, small pure functions for math
  (easy to test), SQLAlchemy 2.0 typed ORM. Keep settings in `config/settings.yaml`, secrets in `.env`.
- Never commit `wholesaling.db`, caches or exports (personal data). The AES-256-GCM snapshot from
  `manage.py db-sync --pack` is ignored too while the repository is public (rules below). `logs/swarm_intelligence.md`
  is committed because it holds no PII. Recon docs and test fixtures use `[individual]` / `[address]`
  or invented names (e.g. "QUINN Q SAMPLE"); run `python manage.py pii-scan` before pushing. Commits made
  before 2026-10-27 still contain unredacted recon names in git history (not rewritten).

## The autonomous agent runner

- Every agent subclasses `agents.base.BaseAgent` and implements `run(ctx: AgentContext) -> None`.
  `BaseAgent.execute()` wraps it: opens an `agent_runs` row, records counts/errors/notes,
  never lets one agent's crash stop the swarm.
- `swarm/orchestrator.py` holds the registry (`AGENTS`), dependency order and cron schedules
  (from `config/settings.yaml`). Modes:
  - `python -m swarm.orchestrator run-all` — run the full pipeline once (scrape ∥ [sheriff + lis pendens, data refresh] → owner enrichment →
    contact enrichment [municipal_owners → listing_agents → owner_resolver → signal_stacker] → score → underwrite →
    value_new_listings → outlier_guard → re-score → fast_track → buyer_matcher → closing_alerts → self-improve).
  - `python -m swarm.orchestrator run <agent>` — run one agent.
  - `python -m swarm.orchestrator daemon` — APScheduler loop using the cron schedules.
  - `python -m swarm.orchestrator status` — recent runs and health.
- The **Self-Improvement & Alpha Discovery Agent** runs last in every pipeline: audits scraper
  success rates, data coverage, contact readiness (top-100 leads with a callable phone), ready-to-call and
  stacked-distress counts, agent LOIs awaiting follow-up, outlier-guard coverage, listed foreclosures not yet
  contacted, overdue closing milestones, the money picture, buyer-match
  coverage, DNC freshness, call outcomes, comp coverage and spread viability, writes findings to
  `logs/swarm_intelligence.md`, tunes the scoring weights stored in `scoring_weights`,
  and proposes adjacent municipalities with better spread-to-ARV ratios.

## Common commands

```bash
pip install -e ".[dev]"                     # install
python manage.py init                       # create/upgrade the database
python manage.py today                      # the daily checklist (the dashboard's 🎯 Autopilot is the click-through version)
python -m swarm.orchestrator run-all        # full live pipeline (scrape ∥ → enrich → score → underwrite → re-score → improve)
python manage.py briefing                   # daily action briefing (top 15 leads)
python manage.py underwrite --top 15        # (re)underwrite the top leads
python manage.py lead <id>                  # full detail for one lead
python manage.py server                     # CRM cockpit → http://127.0.0.1:8000
python manage.py queue                      # today's dial list (follow-ups first)
python manage.py script <id>                # pre-call battle card (playbook auto-chosen)
python manage.py call <id> --outcome SPOKE_NEEDS_OFFER --occupancy VACANT --ask 300k
python manage.py docs <id> --type loi       # LOI / psa / assignment / jv / deal_sheet / all (gated)
python manage.py skiptrace --export-top 50  # then --import <csv> or --lead <id> --paste <file>
python manage.py dnc --load <ftc_file>      # National DNC data (re-load every 31 days)
python manage.py match                      # top-5 cash buyers for the top 50 deals
python manage.py agent-blast --top 50       # listing-agent LOI packets → deals/agent_blast/<date>/index.html
python manage.py agent-blast --mark-sent <id> [--channel sms]   # log a packet sent by hand (48h follow-up)
python manage.py mail-merge --top 50        # letters + Click2Mail CSV; then --mark-mailed <batch dir>
python manage.py inspect <id>               # virtual inspection dossier
python manage.py stack                      # signal stacker (listed distress, portfolio owners)
python manage.py buyer-hotzones             # where cash buyers pay the most + our deals there
python manage.py walkthrough <id> --invite <buyer>   # after attorney review: remote buyer walkthroughs
python manage.py bid <id> --buyer <b> --amount 470k --emd 5k ; bid <id> --accept <bid> [--assignee "ABC LLC"]
python manage.py fast-track [--packets] [--script <id>] [--portfolios 20] [--portfolio-letters 20]
python manage.py closing [<id> --done EMD_DEPOSITED | --title-email | --close --fee 22.5k | --disapproved]
python manage.py finance [--add-expense 120 --category mail]   # ledger, pipeline, 28% tax reserve, due dates
python manage.py partners --county Essex    # sourced NJ title agencies / closing attorneys
python manage.py inbound --ingest export.json   # Formspree / webhook / mailto submissions → leads / buyers
python manage.py site --build site_dist --endpoint <form URL>   # static funnel for free hosting
python manage.py build-site --out site_dist --check   # same build + the publish gate (CI: deploy_site.yml)
python manage.py install-shortcut           # Desktop launcher: double-click → server up → browser open
python -m swarm.orchestrator run lis_pendens --opt days=30   # clerk filings (Union, Essex, Monmouth + imports)
python -m swarm.orchestrator run outlier_guard  # re-check every valuation (comp hygiene + ARV guard)
python -m swarm.orchestrator run value_new_listings --opt cap=500 --opt max_minutes=0   # value every unvalued listing lead
python manage.py pii-scan                   # before every commit: DB names in tracked + new files → exit 1
python manage.py calibrate                  # local investor pricing (alpha) from recorded buyer purchases → config/market_calibration.yaml
python manage.py recalibrate                # re-price every valuation under the quant model + striking-distance report
python manage.py vault --seed 30            # JV partner & POF vault; --script <id>, --touch <id>, --pof <id> --file pof.pdf [--share]
python manage.py skiptrace-fast --links     # fast skip-trace queue; --lead <id> --paste page.txt saves a copied people-search page
python manage.py reply <id> --text '...'    # agent reply → traffic light, math, 3-sentence answer (--dry-run to preview)
python manage.py structure <id>             # assignment vs double close net check (--contract 250k --buyer 295k works without a lead)
python manage.py docs <id> --type rider     # Item 14 / Section 37 attorney-review assignment rider
python manage.py vault --unmask --gis      # partner families + likely principals, re-rank, top 10 (--out data/exports/x.json)
python manage.py preflight --top 10        # GO / VERIFY / HOLD cheat sheet for the first deck cards (--out data/exports/x.md)
python manage.py db-sync --pack            # encrypted DB snapshot → data/snapshots/ (key: DB_SYNC_KEY in .env; --new-key rotates)
python manage.py db-sync --unpack [KEY]    # laptop: restore wholesaling.db (--force replaces data, backed up first); --status
python manage.py setup-calendar            # once: config/credentials.json → browser consent → config/token.json → first sync
python manage.py sync-calendar             # two-way Google Calendar sync (--dry-run lists the events, --status shows the queue)
python manage.py gmail --dry-run            # Phase 8: today's paced batch (no send); --run [N] sends it; --check reads agent replies
python manage.py gmail --status             # today's counts, 🔥 Action Needed, queued Touch 2; --approve <id> / --dismiss <id>
python manage.py gmail --test               # sign in to smtp.gmail.com + imap.gmail.com with the saved app password (--send-test: note to yourself)
python manage.py inbox                      # /inbox: Gmail Sent import → agent replies → "still available" offers out now → table (--json, --no-send)
python manage.py gmail --find "14 Example"    # leads by street / town / agent; --reply LEAD --text "..." [--price N]; --send-offer LEAD
python manage.py call-sheet --script        # today's 100 calls in blocks of 25; --report "A01 vm, A02 340" logs results
python manage.py autopilot-daemon           # hands-free inbox loop 8 AM-9 PM; install-daemon puts it in macOS launchd (--uninstall)
python -m swarm.orchestrator run gmail_replies  # one inbox check (the dashboard also checks every 5 minutes)
deploy/install_mac_runner.sh install        # the 24/7 national sender on this Mac (uninstall | status)
python scripts/national_autopilot.py --status   # per-mailbox health table (--json); scripts/autopilot_watchdog.py --status
python scripts/import_research_pack.py --live-check --json   # a verified research pack -> queues, buyer registry, texts (sends nothing)
python scripts/queue_ops.py pacing --dry-run       # the per-mailbox pacing plan (--apply writes the holds / primary reserve)
python scripts/queue_ops.py rerank [--apply]       # close-probability scores for unsent refill / research-pack deals (dry by default)
python -m engine.free_lead_sourcing --queue-refill   # one live refill now (--queue-watch: only while eligible depth is under 150; --sms-digest [--dry-run])
python scripts/enrich_buyers.py --registry --discover --partners --json   # buyer contact fill + public-record repeat buyers (dry; --apply writes)
python -m engine.buyer_sourcing --dry --rows        # repeat entity cash buyers by market (cache only with --dry)
python -m engine.rentcast_supply --status           # RentCast top-up budget and today's pulls (--clear-stop once a key problem is fixed)
pytest                                      # tests
```

- **Routine replies, text consent, buyer blitz, 2026-12-04** (operator: zero routine phone calls; `engine/routine_replies.py`, `engine/priority_directives.py`,
  `tests/test_routine_and_directives.py`): in `full_autonomous` mode a queued draft leaves by itself only when every sentence is a thank-you, a media /
  occupancy / repairs / comps question, the refundable-deposit or 10-business-day-inspection terms, or a plain pass, and their message asks nothing and names
  no price or terms (one per pass, 12 minutes to 36 hours old, never partner / Spam / escalation, all send gates). A reply asking us to text them marks that
  number SMS-permitted in the SMS ledger (never one that said STOP); nothing texts by itself because of it. A `P1_BUYER_BLITZ` directive
  (`state/priority_directives.json`, `python -m engine.priority_directives --add ZIP --market "City, ST"`) stays active under 5 verified buyers: that city's
  buyer notes go first and the executive brief leads with it.

- **v5.6, 2026-12-09** (`tests/test_v56_*.py`; one commit per item):
  - **Metro / offers**: metro buyer blasts only at FLOOR_CONFIRMED with floor <= ceiling, once per 72 h, a $25K band (no ZIP, no walkthrough
    time), one of three cold slots, behind `METRO_BLAST_ENABLED` / `AUTO_LOI_ENABLED` (default off). An offer letter only on a written request,
    at or under our ceiling, never a number the seller already rejected. "Off the market" is DEAD unless the message says "back on".
  - **Caps**: one rolling 24 h ledger per mailbox, `account_cap` on every send path (warm replies count too). The sender no longer reads a
    slow cycle as a sleep (only a real suspend, wall vs monotonic clock, gets the settle), and after a send `drain_sends` keeps sending in the
    same cycle through the same gates. `deploy/cloud_watchdog.py` mails "under-capacity:<mailbox>" from 2 PM ET on weekdays when a mailbox is
    under half its cap with 50+ eligible.
  - **Stops and texts**: a stop (Voice "stop", e-mail "not interested", "stop wasting my time", "no more", "remove me") is on the global list
    and the deal DEAD before any alert; one [CALL-NOW] per (phone, house) per 6 h; Telnyx rejection codes are logged and only 40002 / 40300 /
    40008 / 40012 / 40003 are brake strikes (`national_autopilot.py --sms-brake-report`); unattributed Voice texts are matched to our sent
    Voice texts and agent phones; `core/script_loader.load` never hands a thread a half-imported sender. An automated text to a listing
    agent's cell needs National DNC data at most 31 days old (`engine/national_dnc.py`, `python -m engine.national_dnc --load FILE`);
    otherwise the row goes to the hand-send digest ("NOT DNC-SCRUBBED"), a registered number is stopped. With no FTC file loaded, every
    automated listing-agent text goes to the hand-send list.
  - **Negotiation**: buyer-first (`deal_ledger.BUYER_FIRST`): no written seller number above the best confirmed buyer number less $5K; with
    none, ask the seller's net and pitch buyers. The seller's net is stored once (`engine/seller_net.py`): floor <= ceiling = [CALL-NOW]
    with a spoken script, above = one polite pass and a 21-day check-in. Short sales (`engine/deal_signals.py`) never get an offer under the
    lender's approval and become a call; a competing offer is a priority-1 call + push, never answered in writing alone. Facts already in
    the thread are never asked again (`engine/zero_reask.py`). Buy-box replies pitch the two best warm matches, redacted.
  - **Money call sheet** (`engine/money_sheet.py`, hook 8:15 AM ET): warm threads ranked by (ceiling - floor) x stage odds with a one-line
    script, phones in full only in the self-mail; `/desk` shows the last four digits.
  - Older fixtures run with buyer-first and the DNC scrub off (conftest `_pre_buyer_first`, `_pre_national_dnc`).

- **v6.7 throughput, 2026-12-10** (`tests/test_v67_throughput.py`): the national sender's fleet-wide gap between two different mailboxes' sends is 30-60 s
  (was 45-100; env `FLEET_GAP_SECONDS="lo,hi"`, lo >= 15); every mailbox keeps its own 8-12 minute gap and cap. `tick_priority_desk` dispatches up to
  `PITCHES_PER_CYCLE` (env, default 5) buyer pitches a cycle, each from a different mailbox under its cap; a pitch no longer takes the cycle's cold send
  (`one_cycle` runs `tick_send` and the drain after it). The live sender moved the same day to an Oracle A1.Flex VM (Oracle Linux 9, aarch64, user
  `ubuntu`, SELinux enforcing with `.venv/bin` labeled bin_t).

- **v6.8 alert fixes, 2026-12-10** (`tests/test_v68_alert_fixes.py`; older fixtures pinned by conftest `_pre_v68_defaults`):
  - **Phantom walkthroughs**: `text_rules.walk_booked` counts only a booked walker, a future buyer `booked_slot`, or an agent-confirmed
    future SMS slot carrying `sms_walkthrough_confirmed_by` (their own message: day + time + yes). Our own proposal is never a row
    until they agree; a decline (`text_rules.WALK_DECLINE`: "No sorry", "not available", "no showings") drops the row, sets
    `walk_declined_at` and nothing pushes a walkthrough again. `booked_claim_problem` ("walkthrough on the calendar / confirmed /
    booked" with no record) is refused at the SMS reservation point (by phone), in `human_copy.lint(deal=)` and the e-mail
    `thread_audit`.
  - **Never attending**: `text_rules.in_person_problem` (IN_PERSON + EXCUSE: "Monday at 2 PM works for me", "accompany me", "see you
    then", "Something came up", "my buyer can't make it") in `walkthrough_policy.problems`; RESCUE / VIDEO_ONLY rewritten.
  - **Answer first**: `text_rules.direct_answers` (full name / e-mail / buying LLC, "do you have an agent?" = unrepresented principal +
    disclosed dual agent) leads every SMS draft, fallback and the e-mail template (`ai_negotiator.answer_first`); the net question
    is asked once (`asked_net`: we asked it, or they said they don't know); "give me a number" -> `sms_safe.priced_draft`
    ([APPROVE-REPLY] with the ladder's next rung) plus a price-free holding text; a DEAD deal gets no fallback text.
  - **[UNANSWERED] reasons**: `auto_negotiator.decided` records each message's outcome (state key `decisions`); `unanswered` maps it
    to a reason or "no answer due"; a hand-typed reply from ANY mailbox to the same person naming the street counts as answered.
  - **AUTO-LOI**: `offer_ladder.stated_prices` skips figures quoted as comps / sold / ARV / list / their number (`not_ours`).
  - **SMS ledger**: `python -m engine.sms_transport --integrity | --repair [--force] [--db PATH]` (copy aside to `.corrupt.<utc>`,
    iterdump else row salvage, quick_check, refuses to lose a dnc row, refuses while autonomous-sms runs). A malformed-database worker
    failure sends one [SYSTEM-CRITICAL] per UTC day naming the repair command. Ledger connections were already WAL + busy_timeout.
  - **[SMS-REPLY] digest** (`engine/sms_reply_digest.py`): non-urgent texts are batched into one e-mail every 30 minutes (SMS worker,
    5-minute flush); a question, a number, a call request or a stop still goes at once.
- **v6.8 AI redraft + reply SLA, 2026-12-10** (operator: no reply is ever "stuck"; `engine/redraft.py`, `engine/reply_sla.py`,
  `tests/test_v68_ai_redraft.py`; older fixtures pin `redraft.ENABLED`, `sms_negotiator.REDRAFT`, `ai_negotiator.REDRAFT`,
  `reply_sla.ENABLED` off in `_pre_v68_defaults`):
  - **Redraft loop**: when a gate refuses a model draft (SMS `rejection()` + greeting + walkthrough policy; e-mail validators V1-V10),
    the model is called again with the exact refusal reasons, up to 3 times (Haiku, Haiku, Sonnet; env `REDRAFT_MODELS`), job
    `redraft` through `llm_router.call` only (reply bucket of the AI budget, Claude only, no provider fallback). Every redraft passes
    the SAME checks; numbers still come only from code. Only when every attempt fails, or budget / API / no key, does the old path run
    (templates, then [SMS-STUCK] / the approval queue). E-mail: one loop per inbound message (`state.redraft_runs`; the SLA watchdog
    grants one more); V11-V14 (recipient, pace, budget, log) are never redrafted; only in a live llm_mode.
  - **Outcomes** (`telemetry.reply_outcomes`, append-only: channel, source ai / ai_redraft / template / human / none, attempts, refusal
    reason CODES, never text). `redraft.stuck_line` = the REPLY STUCK RATE line in the digest header and `/desk` (`stuck_rate`).
  - **10-minute SLA** (`reply_sla.tick`, run by the `unanswered` runner hook every 10 minutes, 8 AM-8 PM ET): texts re-driven once
    (`sms_gateway.redraft_stuck(min_age=10 min)`), e-mails the engine blocked / fell back / queued get one more redraft; still nothing
    10 minutes later = ONE `[SLA-MISS]` per message (last 4 digits of a phone, Message-ID only). Shadow mode, escalations and
    stop / binding messages are skipped. `redraft.self_heal` mails ONE `[SELF-HEAL]` a day naming each refusal class seen 3+ times in
    24 h (counts only).
- **Pre-warm slot, 2026-12-10** (operator: "focus on the other deals too, so we don't start badly like Hamilton"; `tests/test_v67_throughput.py`): the
  hunting deals' pitches (lane -1, outside the 1-in-3 metro share) had starved every other deal's staged buyer teasers (Dec 10: 63 teasers pending on 7
  live deals, none sent). The 2nd pitch slot of each `tick_priority_desk` cycle now goes to a NON-hunting deal's metro teaser
  (`desk_dispatch.dispatch(prewarm=True)`, `candidates(prewarm=True)`), past the metro share for that one slot; every other gate is unchanged, an
  empty slot falls back to the hunt, and `PREWARM_SLOT=off` turns it off. `scripts/sms_send.py` skips the National DNC hold only for a reply
  (`replying_to_inbound`: an inbound in 30 days, never an opt-out, not on the gateway DNC table; fails closed; operator yes 2026-12-10).

- **Mailbox census, 2026-12-10** (`scripts/sent_census.py`, `tests/test_v68_mailbox_census.py`): the operator reads only the primary Gmail and
  took the pool mailboxes for idle; the 22:00Z digest showed 223/258 in 24 h, nine pool mailboxes at 21-28 of their caps, pool2 paused (10%
  hard bounces), and "primary 12/28 <- under 50%". The primary was really full: tick_send counts the larger of the desk ledger and the
  external messages in that mailbox's Gmail Sent, and ~23 notes typed in the primary Gmail that day used the same 28. Now
  `mailbox_capacity` / `capacity_lines` (digest, /desk) and `status_rows` (--status, the 2 PM under-capacity alarm) print that same number
  (`gmail_sent_external_24h`: the in-process Sent index or the disk cache, never a network call), split "N by the desk + M typed in Gmail",
  plus the desk's sends since midnight ET. `_load_sent_cache` counted every cached message, the primary's 100+ self-mailed digests and
  alerts included, so a cycle that fell back to the cache saw the primary as full; it now counts only mail to someone else, like the live
  read. `python scripts/sent_census.py [--date YYYY-MM-DD] [--json]` signs in to every mailbox, opens Sent read-only (headers, BODY.PEEK)
  and counts that Eastern day's new / Re: / self messages next to the desk ledger; it prints no address, name or subject.

- **v6.9 pipeline audit, 2026-12-11** (`engine/ceiling_evidence.py`, `engine/dispo_ladder.py`, `tests/test_v69_pipeline_audit.py`; older fixtures pinned by
  conftest `_pre_v69_defaults`):
  - **Evidence-graded ceilings** (`ceiling_evidence.level`: operator > buyer_bid > comps (3+) > record_arv > ask_guess > none): with no ARV,
    `deal_underwriting` set `flex_buyer_max = 0.80 x ask` and most live ceilings were a fixed share of the ask. `deal_underwriting.underwrite`
    now stamps `ceiling_evidence`; `offer_ladder.compute` (`EVIDENCE_CAP`) caps an ask-only guess at `ASK_GUESS_BUYER_MAX_PCT` (0.75, env, clamped
    0.50-0.85) of the ask (`sources["ask_guess_cap"]`); evidenced ceilings are unchanged.
  - **Comps replace the guess**: `written_offer.start` also runs for a deal whose ceiling is only a guess, and `underwrite` overwrites a guessed
    exit with the sold-comps one (`replaced_ask_guess_at`). `start(reason="backfill")` (from the dispo ladder) records the job and sends no
    [APPROVE-CONTRACT].
  - **Buyer-first by evidence** (`deal_ledger.BUYER_FIRST_MODE` "evidence", env `BUYER_FIRST_MODE=strict` restores v5.6): with no committed buyer
    number a written seller number may go only when the ceiling is evidenced AND the metro has `BUYER_FIRST_MIN_BUYERS` (5) real cash buyers
    (`buyer_first.metro_real_buyers`, memoized 5 minutes); an ask guess, a thin metro or an unreadable registry keeps the strict rule. A
    committed buyer number still caps every offer at that number less $5K.
  - **EMD**: `emd_tracker.available` uses the lower of the pool cap and `EMD_CAP_USD`; [INSPECTION-CLOCK] prints the deal's real EMD (default $250).
  - **Dispo ladder** (runner hook `dispo_ladder`, every 30 minutes any day; `DISPO_LADDER=off`; `python -m engine.dispo_ladder --status | --run`):
    for an accepted / UNDER_CONTRACT deal with no committed buyer, the buyer price steps down toward contract + $5K as the inspection deadline nears
    (>= 7 business days the start = contract + $10K or the buyer price on file; 5-6 one third of the room; 3-4 two thirds; <= 2 the floor;
    $500 rounding, never back up). A step stages one `price_update` note (lane -1) to buyers who confirmed non-circumvention only, never in a
    buy-box-only or no-marketing state. At <= 5 business days one [DEAL-AT-RISK] per step (numbers, buyer coverage, call / renegotiate /
    cancel choices) and a P1 buyer blitz for the ZIP. Warm deals whose ceiling is a guess get the free comps backfill, 3 a run. Nothing here
    signs, cancels or moves a seller-side number.

- **v7.0 audit fixes, 2026-12-11** (`tests/test_v70_audit_fixes.py`; the VM audit of that night: the disposition tick failed every ~12
  minutes, `mail_hub.py --unanswered` printed nothing and its inbox pass hung 56 minutes, 8 "Hi there" greetings to a known name):
  - **Dispo tick time boxes** (`anthropic_dispo_brain.tick`): every slow step (metro buyers, hydrate, comps, buyer discovery, tier-1
    release) runs in a daemon thread under `DISPO_STEP_SECONDS` (150) and the whole tick under `DISPO_TICK_BUDGET_SECONDS` (540, under
    the unit's 12-minute start timeout); each deal is stamped `last_tick` BEFORE its slow steps, so a deal that hangs no longer leads every
    run. A timed-out step is a hold (`{"deal", "step", "error": "Timeout" | "tick_budget"}`), never a failed unit. Status:
    `state/dispo_tick_status.json` (finished, seconds, holds).
  - **Unanswered watchdog** (`engine/unanswered.py`): bodies are fetched only for messages whose headers may belong to us
    (`ThreadIndex.might_relate`: a known sender, our Message-ID in In-Reply-To / References, a street in the subject; `HEADER_PREFILTER`),
    and each mailbox folder read and Sent read runs under `UNANSWERED_FETCH_SECONDS` (120); a slow mailbox is skipped, not the scan.
  - **Greetings** (`reply_brain.bare_signature_name`, `thread_first_name`, `conversation.repair_greeting`): a first name signed alone on one
    of the last lines counts as the signature; a fused brokerage word ("Cordovarealty") is never a name; every reply in a live thread
    (`auto_negotiator.send_reply`, warm sends in `national_autopilot.send_item`, the warm follow-up, the negotiator's fallback) has
    "Hi there," / a company / a "Team" greeting replaced by the person's known first name, and a non-person name with nothing known becomes
    "Hi there,". `GREETING_REPAIR` turns it off.
- **v7.0b, 2026-12-11** (`tests/test_v70b_retry_cap_and_scan.py`): (1) **Retry cap on failed drafts** (`ai_negotiator.CHECK_RETRY_CAP`,
  `CHECK_FAILURE_LIMIT` 3, `CHECK_BACKOFF_MINUTES` 10 / 30): a scheduled reply that fails its send-time checks is swapped for
  `SAFE_NEXT_STEP` (a price-free note that passes the closer-step check: the old "I'll follow up here if I have something useful to add" failed
  "the reply lacks a concrete next step" and was re-checked every few minutes all night), re-checked after 10 then 30 minutes, and on the 3rd
  failure parked (`_park`): off the pending lane, into the approval queue in any mode, decision `ai_parked`, `parked_drafts[message_id]`,
  ONE [DRAFT-PARKED] alert; `handle()` returns `ai_parked` for that message with no model call until `mail_hub.py --approvals reprocess ID`
  clears it. conftest leaves the cap on (older tests unaffected). (2) **Unanswered scan** (`unanswered.read_mailboxes`): one daemon worker per
  mailbox (`UNANSWERED_WORKERS` 6), each read under `UNANSWERED_FETCH_SECONDS` (now 60), the whole read phase under
  `UNANSWERED_DEADLINE_SECONDS` (150); a mailbox still reading is reported "<mailbox>: deadline" and skipped; the Voice check reuses the
  primary's Sent read (it was a second, unboxed read).
  (3) **Freshness hold** (`national_autopilot.FRESHNESS_MAX_AGE_HOURS` 72): a "still active" check counts for 72 h (0 = the old "checked
  today" rule); 860 items had sat on hold while the listing provider re-checked the whole queue. `anthropic_dispo_brain.prune` re-checks
  only the next `PRUNE_HORIZON_ITEMS` (300) items in send order (`rank_items`, held / no-street / inactive left out), skips one checked
  within 48 h, and stops while `fls.provider_day_left()` is at or under `PRUNE_PROVIDER_FLOOR` (100), so the refill keeps its lookups.
  (4) **Live eligible count**: `capacity_orchestrator` stores `eligible_live` (uncapped up to `DISPLAY_CAP` 5,000; the planning count is
  capped at the goal) and /desk prints it (it showed 12 while 243 were eligible). (5) **Supply**: 17 tier-3 spillover markets in
  `config/pilot_policy.yaml` (Pontiac, Macomb south, Wayne suburbs, Lansing, Flint, Toledo, Youngstown, Canton, Fort Wayne, South Bend,
  Elkhart, Gary, Chattanooga, Knoxville, Montgomery, Mobile, Huntsville; ZIPs from general knowledge, NOT Census-screened); their deed costs
  are ASSUMED (Ohio statutory maximum 4 per 1,000; Indiana and Alabama copy Marion / Jefferson; Tennessee is the statewide statute), each
  labeled "NOT verified" in its source. (6) **Free contact steps**: `email_verifier.precheck` (strict syntax + `cold_guard.dead_domain`)
  marks an undeliverable address INVALID (provider "precheck", cached) before any paid verifier; DNS trouble is "can't tell", never a
  verdict (`EMAIL_PRECHECK`). `contact_enrichment` reads the listing office's own site first (`ROSTER_FREE`: `ROSTER_PATHS` /agents,
  /our-agents, /team, /our-team, /roster, /; at most 3 pages; `public_data_enricher._fetch`: strict robots, honest User-Agent, pacing; a
  per-office source key so one refusal stops only that site): an address spelling the agent's full name on the office domain or webmail
  counts, before Hunter / Serper / Tavily. (7) **Buyers**: `buyer_shortlist.rank` keeps only buyers `deal_ledger.fits_buyer` accepts
  (`FIT_FILTER`; three warm deals had 15-buyer shortlists all skipped "buy_box_mismatch"); a [ROUTINE-BUYERS] buyer whose address a patient
  verification calls SAFE also joins the buyer registry (`routine_ingest.register_buyers`, `TO_REGISTRY`; market = the subject after the
  prefix, "[ROUTINE-BUYERS] Dayton"), its queue note still HELD. conftest `_pre_v70b_defaults` turns precheck, roster and registry off for
  older fixtures.
- **v7.0c supply and buyer pitches, 2026-12-11** (`tests/test_v70c_supply_and_buyers.py`; older fixtures pinned by conftest
  `_pre_v70c_defaults`; after v7.0b went live the refill pulled 356 listings and added 0, none of the 17 spillover markets added anything,
  the paid contact quotas were used up, and a deal marked ready had 15 shortlisted buyers and 0 pitched):
  - **Spillover reserve** (`free_lead_sourcing.SPILLOVER_RESERVE` 0.35, env `SPILLOVER_RESERVE` clamped 0-0.8): the tier 1-2 pass, now
    mostly duplicates, used every provider call and the run's time, and the spillover pass needs calls and time left. When spillover
    markets exist the first pass may use only (1 - reserve) of the calls and time left; then the limits are restored. Spillover markets
    rotate by the hour (`rotate_spillover`, `SPILLOVER_ROTATE`) with a quota of at least 1 each. A skipped spillover pass logs why
    (`spillover_skipped`: room / time / provider_blocked / day_budget / run_calls); `first_pass_call_share_hit` when the share bound.
  - **Free contact fallback** (`FREE_CONTACT_FALLBACK`, `FREE_LOOKUPS_PER_REFILL` 30): every candidate teaches brokerage -> office domain
    (`learn_office_domain`, cache "officedom:<brokerage>", 90 days, custom domains only). Past the paid per-run cap, a listing whose
    office or own agent domain is known gets a `free_only` lookup: `contact_enrichment.find_agent_email(roster_domains=, free_only=True)`
    reads up to `ROSTER_SITES` (2) roster sites (`roster_sites`: no webmail, no portal, no repeats) and stops before Hunter / Serper /
    Tavily. On a catch-all or excluded domain only the agent's webmail address found there counts. Only SAFE_TO_EMAIL is queued, as before.
  - **Buyer pitches** (`desk_dispatch.RETIRE_UNSENDABLE`, `PERMANENT_SKIPS`, `retire`): a pitch that can never go (not on the deal's buyer
    list, withdrawn, outside the buy box, role / dead / stopped address, conversation cold cap / annoyed / warm done) leaves the pending
    lane as "skipped" with its reason; the buyer checks run before a mailbox is picked. Temporary skips (caps, gaps, hours) stay pending.
    `anthropic_dispo_brain._dispatch_fits` (`STAGE_FIT_CHECK`) applies dispatch's own `fits_buyer` before the reply teaser / metro blast
    stage anyone. `buyer_shortlist.FIT_VERSION` (2) forces a rebuild of shortlists built before the fit filter, and the shortlist blast
    re-runs (`REBLAST`, at most 3, 2 h apart) when the list was rebuilt after the last blast, nobody was contacted or replied, and no
    pitch to a real buyer is pending. Every guardrail (cold cap, stop list, verifier, state gate, no street before "Confirmed") is unchanged.
- **v7.0d rolling window and buyer priority, 2026-12-11** (`tests/test_v70d_rolling_window_and_buyers.py`; older fixtures pinned by conftest
  `_pre_v70d_defaults`; after v7.0c went live, four refills pulled 497 listings, 455 of them duplicates, and added 0 sellers, spillover was
  skipped "day_budget" every run, the free contact fallback never ran, and live-deal metros had too few buyers: Dayton 4, Akron 0):
  - **The allowance is a rolling 24-hour window** (`provider_day_left`, ledger rows from the last 24 UTC hours, kept 48), so it never resets
    and the tier 1-2 pass drained it every run; v7.0c's per-run share only split what was left. `SPILLOVER_DAY_SHARE` (0.25, env, clamped
    0-0.6) of PROVIDER_CALLS_PER_DAY is now held for spillover INSIDE the window: the tier 1-2 pass runs in the "core" lane
    (`provider_lane`), and neither its claims (`_claim_provider_call`) nor `provider_day_left` may use the part of the hold the spillover
    lane hasn't used yet (`spill_hold`). Spillover calls are recorded per hour in the ledger table `provider_lane_calls`. The spillover lane
    and every caller outside a refill keep the whole allowance. Counts: `core_day_hold_hit`.
  - **Spillover first on alternate runs** (`SPILLOVER_ALTERNATE`, `refill_turn_seq` -> run state `refill_seq`, `spill_first_turn`): every other
    live refill pulls the spillover markets before tiers 1-2 (`spillover_first`); a dry run never takes the turn.
  - **Duplicate-heavy ZIPs skipped** (`DUP_SKIP`, run state `dup_zips`): after a live refill, a ZIP that showed 6+ candidates (`DUP_SKIP_MIN`),
    80%+ of them duplicates (`DUP_SKIP_RATIO`), is not requested for 12 hours (`DUP_SKIP_HOURS`); a cache hit is still read (free). A
    market whose every ZIP is skipped is passed over whole (no RentCast or waterfall top-up is bought for it). A ZIP that shows new listings
    again is cleared. Counts `dup_zips_active`, `dup_zips_skipped`, `dup_markets_skipped`, `dup_zips_flagged`.
  - **Buyer priority** (`buyer_targets.priority_metros`: a metro with a live deal and fewer than `PRIORITY_FLOOR` 10 contactable buyers,
    fewest first): `capacity_orchestrator` runs `priority_buyer_round` for up to 4 of them every cycle, before the general metro round
    (`PRIORITY_ROUND`; status `priority_metros`, `last_priority_buyers`). In `buyer_sourcing.discover_repeat_buyers(web_fallback=True)` a
    priority metro whose deed source named no company (or failed) also gets the city web search (report entry `after`: empty_source /
    source_error), and its web search runs inside `routine_coverage.exempt("buyer")`, so a [ROUTINE-BUYERS] file (which names no metro we can
    check) no longer stops it. The normal budget caps, the e-mail verifier and every buyer guardrail are unchanged. Dayton still has no deed
    source the strict robots policy allows (the Montgomery County GIS download sits behind click-through terms), so its buyers come from the
    web search and research packs.
- **v7.0e buyers for every negotiation, 2026-12-11** (`tests/test_v70e_negotiation_buyer_priority.py`; older fixtures pinned by conftest `_pre_v70e_defaults`;
  live seller negotiations in two metros showed `priority_metros` empty):
  - **Negotiations count** (`buyer_targets.negotiating`, `NEGOTIATION_SIGNALS`): an offer we made, a seller number (`facts.price_floor`), a number they
    turned down, a priced letter, an acceptance, or a conversation past INQUIRY within `NEGOTIATION_DAYS` (45) makes a deal active; metro rows list
    them under `negotiating`, and `priority_metros` puts hunting / contract metros first, then negotiations, then the fewest buyers.
  - **Where a deal is** (`METRO_BY_MARKET`, `market_label`, `with_place`, `queue_places`): a deal in a pilot market's ZIPs or naming its city is grouped
    under that market's search label ("Dayton", not a suburb), and a hand-seeded ledger row with no city / ZIP takes them from the deal queue (by
    normalized street + state, memoized 5 minutes). A cityless deal used to be dropped from every metro count.
  - **Approval queue** (`APPROVAL_DEALS`, `approval_deals`): a pending seller reply (not partner, not opt-out / courtesy close / Spam / state hold,
    last 14 days) counts as a live negotiation before the ledger holds the deal.
  - **Lower-priority round** (`buyer_targets.seller_sourcing_metros`, `capacity_orchestrator.SOURCING_ROUND`, `sourcing_buyer_round`): pilot markets
    with unsent deal-queue items or seller e-mails sent in 14 days and fewer than 10 contactable buyers, minus the metros this cycle already worked,
    get `enrich_buyers.py --discover --apply --limit 6` at most hourly (busiest first, the rest rotated by the hour, 3 a run). The priority round
    now runs whenever a priority metro exists, even with no other shortfall. Same scripts, verifier and budget caps; nothing here sends.
- **v7.1 close two deals by Dec 31, 2026-12-11** (`tests/test_v71_close_two_deals.py`): (1) **Buyer notes share** (`national_autopilot.BUYERS_FIRST_SHARE` 0.5,
  env, `buyers_first_ok`): while a metro is under its buyer target, buyer notes still go first, but only while they are under PARTNER_RESERVE or
  under that share of today's SENDS (deal sends x share / (1 - share)) and a seller Touch 1 is ready; past it the normal shares decide. Measured
  on sends, not on summed mailbox caps (the fleet sends about half its caps, so a cap share never binds). Dec 10: 128 of 129 cold sends were buyer
  notes. 1.0 = the v6.0 unlimited first claim. (2) **AUTO_LOI self re-arm** (`kill_switches.SELF_REARM`, env `AUTO_LOI_SELF_REARM`, default on):
  a first trip clears itself 48 h (`REARM_AFTER`) after the last above-ceiling draft, with one "[AUTO-LOI] re-armed by itself" alert; a second trip
  within 7 days of a self re-arm is sticky until `--rearm`; an explicit AUTO_LOI_ENABLED=0 always wins. Only a number above the ceiling restarts
  the 24-hour clock now (`CLOCK_RESET_ALL`, env `AUTO_LOI_CLOCK_RESET_ALL=1` restores every blocked number). The letter stays a non-binding LOI and
  every one passes the self-audit; the operator does not act on alerts, so a permanent trip had left written-offer requests at [APPROVE-CONTRACT].
- **v7.2 live fixes, 2026-12-11** (`tests/test_v72_live_fixes.py`; the Dec 11 audit of live telemetry; pre-contract buyer pitching stays as it was:
  confirm first, address only after "Confirmed"):
  - **Redraft** (`engine/redraft.py`): every redraft call gets at least 1,500 tokens (2,400 with a schema) and `effort` low (adaptive thinking shares
    max_tokens with the answer: 18 cut-off drafts a day), and two cut-off drafts end the loop (no Sonnet escalation on a cut-off).
  - **AI spend** (`ai_spend.lines`): "e-mail replies today" plus "texts today: ai / ai redraft / template / human / none" from `reply_outcomes`.
  - **Tenants**: an SMS draft may repeat a monthly rent figure only as the agent wrote it (`sms_negotiator.rent_echo`); the prompt answers "will you
    keep the tenants / honor the lease?" directly. A purchase price still comes only from the ladder.
  - **Tapbacks** (`text_rules.REACTION` / `is_reaction` / `strip_reactions`): 'Liked "..."', 'Loved "..."', 'Reacted 👍 to "..."' quote our own words:
    a pure reaction gets no text, no alert, no [UNANSWERED] row and no redraft sweep; a reaction line plus their own words is answered on the words.
    `deal_ledger.binding_request` strips reactions first (a 'Loved "... contract ..."' had raised [APPROVE-CONTRACT]).
  - **[SMS-REPLY] digest** (`sms_reply_digest.notify(key=)`): each text is reported once by its provider event id (kept 4 days), and identical items
    are queued and printed once (the redraft sweep had re-reported one text in 10+ digests).
  - **Auto-close**: "I / we sold it", "it sold yesterday" are DEAD (`_DEAD_WORDS`; "sold for $X" is history, not dead); "are you a wholesaler? If so
    not interested" is no-wholesalers (`offer_ladder.NO_WHOLESALER`). Both apply to NEW messages only.
  - **Quiet deals** (`deal_ledger.admin_thread` / `contracted` / `alert_quiet`): a title / paperwork thread (a subject line where the street should be)
    and a signed or accepted deal are off the money sheet; dead, no-wholesaler, paperwork and SIGNED deals raise no written-offer [APPROVE-CONTRACT]
    (`offer_letter.route_written`, `written_offer.underwrite`). A seller ACCEPTANCE still raises it (the agreement must be written).
    `money_sheet.greeting_name`: "The Young Team" -> "Hi there", never "Hi The".
  - **Inspection clock** (`buyer_first.deal_emd`): the hint's `--amount` is the deal's own EMD (facts, else the contract packet manifest, else the
    policy) with its source, to check against the title receipt. The BUYERS FIRST header splits signed / seller-accepted not signed / buyer hunt only
    (`buyer_targets.signed`); buyer hunting itself is unchanged.
  - **AI override expiry** (`anthropic_client.override_expired`, env `AI_OVERRIDE_UNTIL`, ISO, Eastern when naive): from that moment AI_MODEL_POLICY and
    AI_DAILY_CAP_USD in the environment are ignored (lean, $3.00 a day) with no SSH needed.
  - **Manual-cancel escrows** (`emd_tracker --open ID ... --manual-cancel`, escrow field `manual_cancel`): deadlines and alarms run, but Day 8 raises
    [APPROVE-CONTRACT] with the staged notice instead of sending the cancellation (`manual_cancel_alert`).
  - **Send cap** (`national_autopilot.counts_external`): mail to our own mailboxes / the alert inbox / OPS_MAIL_TO and tagged "[ALERT]" subjects never
    count toward a mailbox's 24-hour external count. Hand-typed mail to agents still counts.
- **v7.1 reverse wholesaling, 2026-12-11** (operator: buyers on full blast, more states and cities, houses for locked buy boxes;
  `engine/buy_box.py`, `engine/buyer_relationships.py`, `engine/reverse_wholesale.py`, `tests/test_v71_reverse_wholesale.py`; older fixtures
  pinned by conftest `_pre_v71_defaults`; prompts in `prompts/reverse_wholesale_buy_box_and_seller_match_1211.md`):
  - **Buy boxes** (`engine/buy_box.py`, store `state/buy_boxes.json`, env `WHOLESALE_BUY_BOXES`): a regex parser (no model) reads ZIPs,
    metros, price cap / floor / % of ARV, beds, baths, products, units, rehab level, tenants OK, close days, funding, POF, exits, capacity and
    exclusions from a buyer's own words. Each field keeps its source; a lower source (buyer 4 > operator 3 > deed 2 > research 1) never
    overwrites a higher one. LOCKED = location, price, product and condition stated by the buyer (or the operator) within 60 days; stale
    after 45 (the cadence asks to re-confirm). `anthropic_dispo_brain.remember_buy_box` records every buy-box reply; the registry
    (`state/verified_buyers.json`) seeds research / deed boxes and gets the stated ZIPs / price / multifamily back (`sync_registry`), so the
    existing matcher uses them. The Duet importer reads "Buy box" / "Criteria" / "ZIPs" columns.
  - **Relationships** (`engine/buyer_relationships.py`, `state/buyer_relationships.json`): tier A (closed with us, or locked box + POF / 3+
    recorded buys + a reply in 60 days), B (locked box or a reply in 90 days), C (buys, no reply), D (stopped, or 3 check-ins unanswered:
    one try after a 90-day rest). Check-ins every 7 / 14 / 21 / 90 days: the next missing box question, a re-confirm of a stale box, or
    "what are you buying right now?" ("I'm working on a few as-is houses in <metro>" only when a live deal is there). Price-free and
    property-free; Michigan / Alabama boxes are summarized without a price; Pennsylvania gets nothing. One check-in per sender cycle
    (`national_autopilot.tick_priority_desk`, `RELATIONSHIP_SLOT`), 40 a day, through the same gates as a buyer pitch (cold block,
    mailbox caps and pacing, conversation kind `buyer_checkin`: 6 days apart and 3 unanswered at most, state gate, Indiana lines, CAN-SPAM).
  - **Seller matching** (`engine/reverse_wholesale.py`, runner hook every 15 minutes): metros with 2+ locked buyers in a state that has a
    closing table become refill markets (`rw_<metro>_<st>`, tier 2, their ZIPs) and their ZIPs are pulled first; a house that fits a locked
    box (place, product, beds, tenants, rehab, exclusions, ask at most 1.2x the buyer's number) gets +15 close-probability points; a deal that
    fits a tier A / B buyer carries `deal["reverse"]` = {lined_up, buyer_price, fee, offer_cap}. `offer_ladder` caps buyer_max at that
    buyer's number (a stated box only ever LOWERS what the seller hears) and `buyer_first` marks the deal READY (`buyer_lined_up`), so the
    shortlist and the metro teaser go the same cycle. Pitching rules are unchanged: confirm-first, no street before "Confirmed".
  - **$1,000 fee floor** (operator: any profit of $1K or more is a deal): `deal_ledger.FEE_FLOOR` / `offer_ladder.FEE_FLOOR` 1,000, the
    fee ladder ends 5,000 / 2,500 / 1,000 (`config/state_profiles.yaml`, `state_rules.DEFAULT_FEE_LADDER`), `offer_math.buyout_fee` steps
    $5K then $2.5K then $1K. `reverse_wholesale.fee_for` aims for 8% of the buyer's number, $1,000-$10,000.
  - `python -m engine.buy_box --parse "<text>" | --stats`, `python -m engine.buyer_relationships --due | --tiers`,
    `python -m engine.reverse_wholesale --demand | --markets | --tick [--dry-run]`.
- **v7.4 saved data APIs + two live stragglers, 2026-12-12** (`tests/test_v74_api_wiring.py`, `tests/test_v74_buyer_texts.py`; older fixtures pinned by
  conftest `_pre_v74_defaults`). Code is frozen 5-7 days after this release (operator).
  - **Free-quota counter** (`engine/api_quota.py`, key `free_quota` in data/brain/api_ledger.json under the Anthropic ledger's lock): every free / trial
    data API is claimed BEFORE the call and stops at 85% of its plan (ZeroBounce 100 / month, MillionVerifier 100, Emailable 83 left = cap 70, Hunter 28
    left = 23, RealtyAPI 250 / month, ZillAPI 100, ATTOM trial 100, Telnyx caller name 60, HUD 10,000); `API_QUOTA_<PROVIDER>` overrides (0 = off); an
    unreadable ledger spends nothing. `python -m engine.api_quota --status`.
  - **E-mail verification**: ZeroBounce (US endpoint) is first in `email_verifier.PROVIDERS`; ZeroBounce, MillionVerifier and Emailable are asked only while
    their counter has room (`ALLOWANCE`, `QUOTA_CAPS`); verdicts are cached for good (`TTL_SECONDS` = inf; `EMAIL_VERIFY_TTL_DAYS` sets an age). The VM's
    `EMAIL_VERIFY_ORDER` = zerobounce,millionverifier,emailable,myemailverifier,campaignkit. Hunter (`contact_enrichment.HUNTER_BUYERS_ONLY`) only in
    `find_company_contact` for Columbus / Detroit metro buyer companies (`hunter_market`); listing-agent lookups never use it.
  - **Listing evidence on warm deals** (`engine/listing_intel.py`, hook `listing_intel` hourly in business hours, 3 deals a run, each re-checked after 72 h,
    answers cached 3 days): RealtyAPI -> ZillAPI -> RentCast (`/avm/value`, the shared 45-a-month counter, never past 42) -> ATTOM, each asked only for what
    the earlier ones left unknown (status, photos, value). Writes `deal["listing_intel"]` (status, active, photo count, value, rent, list price, up to 6
    address-free comps), `deal["photos_online"]` at 3+ photos (so nothing asks the agent for photos) and `deal["hud_fmr"]` (ZIP + bedrooms). A listing that
    now reads sold / pending / off market raises one throttled [LISTING-STATUS]. Evidence only: no ceiling, offer or buyer price moves, nothing is sent.
    Cold queue items are never looked up (the plans hold a few hundred calls a month). The HUD token is read as HUD_FMR_TOKEN or HUD_USER_API_TOKEN.
    The no-address reply teaser adds "HUD Fair Market Rent there is about $X a month for a N-bedroom." (`anthropic_dispo_brain.fmr_line`; never in a
    buy-box-only state).
  - **Caller name** (`engine/caller_name.py`, hook hourly in business hours, 5 a run): one Telnyx caller-name lookup per buyer phone on a deal that is
    confirmed / committed / qualified and has no name, company or LLC on record; never a seller, a listing agent or a stopped number (an unreadable stop
    list = no lookup); cached 180 days in state/caller_name.db; the name goes on the buyer's ledger row (`caller_name`, source telnyx_cnam). Last 4
    digits in logs.
  - **Buyer texts** (`engine/sms_negotiator.py`): a confirmed buyer who texts an e-mail address gets the packet e-mailed FIRST, then "Got it, the property
    details are in your inbox now..." (`PACKET_ON_EMAIL`; if the packet can't go: "I'm putting the property details together..." + [PACKET-NEEDED]); a
    casual yes ("Sure thing", `CASUAL_YES`) to the non-circumvention ask gets ONE "reply with the single word Confirmed" (`CONFIRM_NUDGE`, stamped
    `confirm_nudge_at`; a second casual yes gets nothing); the conversation gate is checked while drafting (`CONVERSATION_PRECHECK`), and a text the
    reservation still refuses (`SMSDuplicate`) becomes [SMS-STUCK] instead of an unhandled error (Dec 12: two buyers' texts failed 4 tries each and only
    the SLA alert saw them).
  - **Stuck scheduled replies**: a scheduled e-mail reply cancelled at send time now records its own decision (`ai_negotiator.CANCEL_DECIDES`:
    ai_cancelled_queued / ai_cancelled / superseded), and the runner's [UNANSWERED] scan (`unanswered.REQUEUE_ORPHANS`, never the read-only CLI) puts
    every older "ai_scheduled" message with no pending item and no approval row back in the approval queue once (Dec 12: five pool replies sat
    "scheduled but not sent"; each had failed its send-time conversation gate before v7.3 and was never queued).
  - **Health ping**: `python scripts/api_health.py [--free-only] [--only a,b]` prints `<provider> ok|error` only (free account endpoints for ZeroBounce,
    MillionVerifier, Emailable, Hunter, HUD, Telnyx; one counted landmark lookup for RealtyAPI, ZillAPI, RentCast, ATTOM).
  - **Deal-desk root causes** (`tests/test_v74_deal_thread_fixes.py`): the warm follow-up sweep (`national_autopilot.pick_warm_followup`,
    `WARM_LEDGER_CHECK`) skips a thread whose deal is DEAD in the deal ledger or where our own reply stepped back (`auto_negotiator.STEP_BACK`:
    "step back for now", "I'll pass", "can't get to $"; `log_reply` stamps `stepped_back` on the send record); "after / once / if we have an
    accepted offer" is a condition, never under contract (`hot_reply_alerts.strip_conditional_accept`, also in the reply classifier); and
    `anthropic_dispo_brain._target_price` never prices a buyer under the seller's floor + fee (`TARGET_FLOOR_GUARD`: a listing with no ask had
    fallen back to the seller-side opening rung). A packet e-mailed to a texted address records it as that buyer's e-mail on the deal.
- **v7.5 contract blast, 2026-12-13** (operator: one last disposition upgrade, then code freeze; `engine/contract_blast.py`,
  `tests/test_v75_contract_blast.py`; older fixtures pinned by conftest `_pre_v75_defaults`):
  - **Signed deals are uncapped** (`contract_blast.contract_deal` = `buyer_targets.signed`, marketing not "none", not dead / no-assignment /
    no-wholesaler): from `CONTRACT_BLAST_START` (default Mon 2026-12-14 8:30 AM ET) `sweep` (in `tick_priority_desk`, each deal every 15 min)
    stages EVERY reachable uncontacted buyer from the whole ranked pool (`buyer_shortlist.rank(size=None, hunt=True)`) plus the hourly
    partner / registry match (time boxed 90 s): e-mail first, a text only when there is no e-mail route or the e-mail went 24 h ago with no
    reply. Texts carry a `contract-` key, go straight into the SMS queue and are conversation kind `buyer_hunt_pitch` (per-property limit, the
    daily cap and every body rule; not the cross-deal cold cap). Pitches the cold cap / old price fit held are revived once. Never a passed,
    withdrawn, confirmed, stopped or listing-agent contact; the "Confirmed" gate and buy-box-only states are unchanged.
  - **Priority**: contract pitches sit in lane -10 (before hunt pitches), the prewarm slot steps aside while any wait, and a contract pitch
    may use a mailbox's whole cold cap; anything below warm replies (other buyer pitches, cold seller e-mail, partner notes) leaves
    `REPLY_RESERVE` (2) per mailbox until 4 PM ET (`cap_for`, `reserve_filter`). No cap, gap or brand limit was raised.
  - **BUYER_HUNT** shortlists hold 25 (was 15) and the acceptance blast takes the whole shortlist.
  - **Urgency, signed deals only** (`deal["contract_urgency"]` = {walk_start, walk_end, closing_date}, set from the live deal; past dates
    drop out): the walkthrough window with the listing agent, the closing date, and "the first buyer with a signed assignment and deposit
    takes it", in the pitch and the buyer follow-ups. `FORBIDDEN` refuses any cancel / terminate / back out / inspection / due-diligence /
    contingency wording, so the seller-side inspection deadline never reaches a buyer.
  - The SMS worker no longer treats our own thread-status "under_contract" mark as someone else's contract on a deal we signed.
  - `python -m engine.contract_blast --status [--now ISO]`: counts only, with what a sweep would add.
