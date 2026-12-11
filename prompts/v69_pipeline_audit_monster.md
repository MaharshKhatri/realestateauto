# Monster Prompt v6.9: pipeline audit 2026-12-11 (evidence ceilings, buyer-first by evidence, dispo ladder) + the next sprint

Paste into Claude Code on the Mac, opened in `~/realestateauto`. Part A is ALREADY IMPLEMENTED in PR (branch `claude/project-thread-lolu6g`):
verify and deploy it. Part B is the next sprint: implement it on a new branch off `claude/pensive-volta-w4e3n2` after Part A merges.

## 0. Branch and base check (run first; stop if any line fails)

```zsh
cd ~/realestateauto && git fetch origin && git status --short
git log --oneline -1 origin/claude/pensive-volta-w4e3n2          # expect 7c6b134 or a later merge
git log --oneline -1 origin/claude/project-thread-lolu6g         # the v6.9 PR head (contains PR 23's 85fd048 underneath)
git diff --stat origin/claude/pensive-volta-w4e3n2...origin/claude/project-thread-lolu6g
```

## Hard invariants (never revert, never weaken)

- `[APPROVE-CONTRACT]`: Maharsh signs every binding PSA himself. Nothing signs, cancels or binds a contract by itself.
- Ohio R.C. 5301.95 standalone disclosure, Indiana IC 32-21-16.5-4 sentence + legal name, Tennessee equitable-interest rules, MI / AL buy-box only,
  PA hard blocked. No street, ZIP, photo or price to a buyer before they reply "Confirmed" (non-circumvention).
- Never a seller number above `offer_ladder` ceiling; never a number they rejected; numbers only from code.
- EMD: $250 refundable default, $1,000 max per deal, total open EMD <= `EMD_CAP_USD` (set it to 883 on the VM).
- SMS: consent + National DNC scrub + carrier brakes unchanged; e-mail CAN-SPAM opt-out line unchanged.
- Never claim a license, proof of funds we don't have, or an in-person / live / FaceTime walkthrough.
- Never stage `.env`, `state/`, `data/`, keys or tokens. No live street, name or price in tracked files (`python manage.py pii-scan`, the
  public-doc guard test).

## Part A (done in this PR): what the 2026-12-11 audit found and fixed

1. **Ceilings were ask-share guesses.** `deal_underwriting.underwrite` set `flex_buyer_max = 0.80 x ask` when no ARV existed, so most live
   ceilings were ~0.76 x ask with no sold comps behind them, and a live contract was signed at a number local cash buyers would not pay plus a fee.
   Fix: `engine/ceiling_evidence.py` grades the evidence; an `ask_guess` buyer max is capped at 0.75 x ask (`ASK_GUESS_BUYER_MAX_PCT`).
2. **The free comps job could never replace a guess.** `written_offer.start` skipped any deal that "had a ceiling" and `underwrite` never
   overwrote one. Fix: a guess no longer blocks it, comps overwrite the guessed exits, and the dispo ladder backfills 3 warm guessed deals a run
   silently (`reason="backfill"`).
3. **Strict buyer-first blocked almost every written seller number** (no committed buyer number exists before a contract). Fix: `BUYER_FIRST_MODE`
   "evidence": a number may go with an evidenced ceiling AND 5+ real cash buyers in the metro; else strict. `BUYER_FIRST_MODE=strict` reverts.
4. **No deadline-aware disposition.** A contract was pitched once at one price while its inspection window ran out. Fix: `engine/dispo_ladder.py`
   steps the buyer price toward contract + $5K by business days left, notes confirmed buyers only, raises one [DEAL-AT-RISK] per step at <= 5 days
   with the call / renegotiate / cancel choices, and opens a P1 buyer blitz for the ZIP.
5. **[INSPECTION-CLOCK] told the operator to open an escrow at $1,000** (the default EMD is $250). Fixed; the EMD pool honors `EMD_CAP_USD`.

Tests: `tests/test_v69_pipeline_audit.py` (28), full suite green.

### Deploy (Mac Terminal, zsh-safe, after the PR merges)

```zsh
cd ~/realestateauto && git checkout claude/pensive-volta-w4e3n2 && git pull --ff-only
.venv/bin/python -m pytest -q -p no:cacheprovider -n 8 tests/test_v69_pipeline_audit.py
deploy/sync_to_cloud.sh wholesale-vm --code-only
ssh wholesale-vm 'cd ~/realestateauto && grep -q "^EMD_CAP_USD=" .env || echo "EMD_CAP_USD=883" >> .env; sudo systemctl restart wholesale-autopilot autonomous-sms && sleep 20 && systemctl is-active wholesale-autopilot autonomous-sms'
ssh wholesale-vm 'cd ~/realestateauto && .venv/bin/python -m engine.dispo_ladder --status && .venv/bin/python scripts/national_autopilot.py --status | head -30'
```

Expected: both services `active`; `--status` lists every accepted deal with `contract`, `days_left`, `buyer_price`, `confirmed`. A deal showing
`contract: 0` has no contract price on the ledger: set it once (`deals[<id>].contract_price`) through the deal-ledger editor, never by hand-editing
state while the service writes it.

## Part B (next sprint, implement with tests; one commit per item)

1. **ARV without rehab.** `deal_underwriting` uses `0.78 x ARV` when rehab is unknown; apply the listing-text rehab tier (light / medium / heavy
   $/sqft floors already in `free_lead_sourcing`) before any exit, and mark `ceiling_evidence` "record_arv" only with a rehab figure.
2. **Offers-out follow-up.** A written number with no answer: one price-free nudge at 48 h, a re-check on any price drop (`deal_ledger` new_ask),
   then the 14-day check-in. Through `conversation.may_send` and `offer_ladder.self_audit`; never a new number without a seller move.
3. **Buyer contact sourcing at $0.** Repeat entity buyers already found (Linden LLCs etc.) have no e-mail: resolve via the state Secretary of State
   registered-agent / principal address (OH SOS, IN INBiz) and the company's own site; verify with the patient verifier; never people-search sites.
4. **Day-8 auto-cancel guard.** `emd_tracker.auto_cancel` must not send when any confirmed buyer replied in the last 24 h or a renegotiation is
   open: page the operator ([DEAL-AT-RISK] "cancel today?") instead; keep the deadline itself sacred.
5. **SMS ledger integrity on boot** (`sms_transport --integrity` at service start; refuse to send on malformed, one [SYSTEM-CRITICAL]).
6. **Telnyx 40021** stays undocumented: open a Telnyx support ticket with 3 message ids; until then keep the 7-day backoff.
7. **pool2 hard bounces** (10%): keep it braked; run `scripts/sent_census.py` daily and re-verify its queued recipients with the patient verifier.
8. **vm_full_audit script**: replace `deal_ledger.load()` with `deal_ledger.doc()`.
9. **CLAUDE.md drift**: reply delay is `DELAY_MINUTES (0.0, 0.5)` in code; document it (or restore 12-25 min if the operator prefers human pacing).

Each item: regression tests named `tests/test_v70_*.py`, full `pytest -n 8` green, `python manage.py pii-scan` 0, nothing from `.env`/`state/`/`data/`
staged, then the same deploy block as Part A.
