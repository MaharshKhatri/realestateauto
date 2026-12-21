# v8.3.0 Architecture Map

Scope: the release candidate on `codex/release-v830-20261221`, built from PR #56 (`072c0184`), which contains PR #55 (`4f04311`) and PR #54 (`ad887cc`), against production `claude/project-thread-gqyfg2` at v8.2.18 (`09d7f60`). This map describes the code as it exists in the candidate; it does not claim any live deployment.

## Runtime entry points

| Entry point | Role | Sending capability |
|---|---|---|
| `scripts/national_autopilot.py` | Long-running national desk loop: ownership, cycle orchestration, queues, SMTP dispatch, watchdog, hooks | Yes, through `send_smtp` and its gates |
| `scripts/mail_hub.py` | Per-mailbox inbox/reply/approval CLI; `--auto-run` is one engine pass used by the daemon and the inbound unit | Yes, operator replies and approved sends only |
| `scripts/deal_watch.py` | Read-only weekend watch; one alert to the operator | No counterparty sends |
| `scripts/national_autopilot.py --presend-audit` | Dry-run queue audit through the pre-send gate | No |
| `scripts/record_deal_evidence.py` | New in v8.3.0: the only supported writer for deal-control evidence | No |
| `scripts/release_health.py` | New in v8.3.0: read-only runtime health snapshot; unknown is never zero | No |

`one_cycle` in `national_autopilot.py` runs sniper/acquisition work, auto-negotiation, polling, watchdog, outbox, follow-ups, sends, drains and hooks. PR #56 moved the poll ahead of outbound work so inbound is seen before the cycle's sending half. The loop sleeps `min(300, 20 * (1 + failures))` seconds and `POLL_EVERY` defaults to 120 s (60 s on the VM); the measured full cycle is 12-14 minutes. That gap is why a separate inbound path exists.

## Inbound path

1. `national_autopilot.tick_poll` reads INBOX and Spam with `BODY.PEEK` across the configured mailboxes. It is serial; the PR #54 benchmark measured 11 mailboxes x 6 s = 18 s inline for the first mailbox's batch versus 66 s when every mailbox is fetched before any is processed.
2. `engine/fast_inbound.py` is the isolated decision layer: `InboundMessage` identity, `JsonDedupe` durable claims, `SentIndex` reconciliation by `In-Reply-To`/`References` and by recipient plus normalized subject, suppression and human-only callbacks, 5/8/10-minute escalation, and a bounded pass that defers rather than drops. `AUTO_SEND_ACTIONS` is empty; the module never sends and imports no SMTP/IMAP/model client.
3. `FastInbound.process` calls `JsonDedupe.claim` before returning a decision, so a crash never loses mail and a second worker sees `already_seen`. A deferred message is not claimed.
4. `sweep` polls each mailbox independently, hands each batch to `on_batch` as soon as it arrives, isolates a mailbox failure, and reports unreached mailboxes as deferred. With the 30 s budget, the first mailbox is actionable inside the 60 s poll target; the remainder stays due.
5. The production reply path remains `mail_hub.py --auto-run`, which takes the `auto_negotiator` file lock, applies its reply gates and lands refusals in the approval queue. `deploy/systemd/wholesale-inbound.service` runs one such pass; the timer is optional and must not be enabled until shadow validation (see the deployment guide).
6. `engine/deal_controls.acknowledgment` distinguishes a courtesy acknowledgment from an unanswered commercial opportunity, and `text_hold` blocks withdrawn properties, unverified appointment confirmations and valuation/condition/commitment claims.

## Outbound and dispatch

- `engine/desk_dispatch.py` stages buyer/deal email. PR #56 added `deal_controls.stopped` and `is_viable_for_buyer_blast` checks before an action is staged, so a withdrawn or unevidenced deal cannot be pitched. `CATCH_ALL_GMAIL` remains on for catch-all buyer addresses, which must still go from a Gmail pool mailbox.
- `engine/presend_gate.py` is the mandatory pre-send gate for the national sender: role inbox/relay, MX, brokerage-domain match, structured REO/short-sale evidence, with a 30 s time box. MX presence is domain routing evidence only, never individual mailbox verification.
- `engine/send_lockdown.py` is the hard last-mile lock: primary mailbox never sends automated outside mail, nobody on the seller side of a signed/accepted deal gets automated contact, and hand-handled people are stopped on every deal. It is checked at SMTP DATA, in the reply engine, and at the SMS reservation point; operator actions run inside `operator()`.
- `engine/send_state_gate.py`, `engine/outreach_policy.py`, mailbox caps, recipient-local windows, campaign registration, DNC/STOP, bounce suppression and cross-channel suppression remain their existing authorities. The candidate does not replace them with a new bypass path.
- `engine/sms_gateway.py` keeps the documented v5.9 operator decision: no carrier STOP line is appended (`APPEND_OPT_OUT = False`), and a queued body is stripped of a previously appended line. Inbound STOP, DNC and documented consent still gate every text.
- `engine/routine_replies.py` auto-sends only administrative routine replies. v8.3.0 keeps transaction terms, deposits, deadlines and declines operator-only; financial, legal, signing and price commitments never auto-send.

## Deal controls and evidence

`engine/deal_controls.py` is the shared fail-closed policy:

- `stopped(d)` blocks dead/closed/cancelled/withdrawn records, cancellation notices, human-only holds and the 2229 Hamilton / BC-26-70204 withdrawal. The block lifts only through `withdrawal_cleared`: a `cleared_at` inside 7 days, an HTTPS evidence URL, a named reviewer and a non-empty reason. Newer authoritative evidence can therefore restore a record without editing code.
- `marketing_hold(d, now, under)` requires an active contract or `UNDER_CONTRACT`, a review for the same deal id, a review inside 72 h, all seven marketing flags explicitly true, a future `review_expires_at`, four HTTPS sources (executed contract, title evidence, notice contacts, marketing authority), a future cancellation deadline, at least three distinct recent same-ZIP comps with HTTPS sources, ARV at or below the comp median, positive price/rehab/soft costs, costs matching the review snapshot, non-negative spread, at least $5,000 net and ARV at least 1.18x buyer price plus rehab plus soft costs.
- `offer_hold(deal, price, now)` requires assignment authority with an HTTPS source and future expiry, positive costs, cash covering the deposit, a sourced and unexpired cash position, verified refund terms and expiry when a deposit is required, and a funded buyer with verified proof of funds, a source URL, a commitment message id, anti-circumvention confirmation, a future evidence expiry, and at least $5,000 spread at the proposed price.
- `record_marketing_review` and `record_offer_evidence` validate input, copy deal costs rather than trusting the caller, stamp their own timestamps and set expiries (72 h review, 7-day cash, 30-day deposit/buyer, 180-day assignment authority). `apply_*` write the result onto a deal. `scripts/record_deal_evidence.py` is the operator-facing path to those recorders; it requires a named reviewer, supports `--dry-run`, and writes through `desk_state.edit` (file lock plus atomic replace).
- Every gate fails closed. A legacy record with no evidence stays held until evidence is recorded; that is a deliberate operational state, not a permanent inability to operate, because the recorder is the supported update path.

## Supply and imports

- `engine/inbound_supply.py` (PR #56) stages inbound supply and holds records until release requirements are met; it never promotes a held record automatically.
- `engine/import_evidence.py` (PR #54) records import provenance and freshness. `engine/deal_underwriting` and `engine/inbound_supply` treat an import timestamp as provenance, not listing verification; imported records stay ineligible until independent evidence satisfies the existing release rules.
- Contact evidence categories distinguish invalid syntax/domain, published business contact, corroborated professional identity, historical successful correspondence, valid existing verification, unknown deliverability and suppression. A valid MX record is `domain_route=mx_present` only; it never means a verified individual mailbox.
- `engine/free_lead_sourcing.py`, `engine/rentcast_supply.py` and the import scripts feed the queue. No lead, ARV, rehab cost, maximum offer, email address or active status is fabricated; unknown stays unknown and blocks the dependent action.
- PR #55's research-hold and buyer-status reconciliation tests keep held research held and reconcile buyer status against evidence rather than optimistic defaults.

## State, concurrency and recovery

- `engine/desk_state.py` owns the private state directory: `directory()` honors `NATIONAL_AUTOPILOT_STATE_DIR`, then `DESK_STATE_DIR`, then `state/`; `edit()` takes an `flock` and writes via fsync plus `os.replace`; `database()` uses SQLite WAL with a 30 s busy timeout and private permissions.
- `deal_ledger.path()` is `deals_ledger.json` (or legacy `deal_ledger.json`), read via `desk_state.read` and written only through `desk_state.edit`. The evidence recorder follows the same path and refuses if the deal disappears between validation and write.
- `engine/fast_inbound.JsonDedupe` locks its own `seen.json.lock`, reloads under the lock, and atomically replaces the file. It is idempotent across restarts. Its whole-file rewrite is linear enough for a burst but not intended for hundreds of thousands of durable claims in one file; the stress report records the measured bound.
- `mail_hub.py --auto-run` prevents overlapping passes with the `auto_negotiator` file lock, has a wall-clock pass limit, and detects/takes over a hung pass. The optional inbound systemd unit is `Type=oneshot` with `OnUnitInactiveSec=45s`, so the same unit does not overlap itself; it can still overlap the main loop's poll, which the shared send gates and send lockdown are designed to make safe but which must be observed in shadow mode before enablement.
- Hooks are subprocesses; a hook failure is isolated from the cycle.

## Configuration and deployment surface

- `deploy/systemd/wholesale-inbound.service` runs `scripts/mail_hub.py --auto-run` with the repository virtualenv, `--auto-run` only, a 12-minute start timeout, `NoNewPrivileges`, `UMask=0077`, and guards for `data/CLOUD_ACTIVE`, absence of `data/MAC_ACTIVE`, `.env`, and the national send state file.
- `deploy/systemd/wholesale-inbound.timer` starts 30 s after boot and 45 s after the unit goes inactive. It is shipped for review; the deployment guide treats enabling it as a separate, authorized canary step.
- Secrets live in `.env` on the host and are never printed or committed. The evidence JSON contains sources and observations, not credentials.

## Trust boundaries

- Counterparty text, subjects, attachments and imported listing data are untrusted input. They can inform a draft but cannot authorize a send, a price, a payment, a legal notice or a status change.
- Model output is untrusted. `routine_replies`, `offer_ladder.self_audit`, `verified_copy` and the reply validators are the constraints; financial/legal commitments stay operator-only.
- An HTTPS evidence URL is provenance, not proof by itself: the recorder requires a named reviewer and the gate re-checks expiry, deal identity and cost consistency.
- A message id, subject match or Gmail draft is not proof of a sent reply. `SentIndex` requires our own Sent `In-Reply-To`/`References` or a recipient plus normalized-subject pair; `already_answered` is separate from `already_seen`.
