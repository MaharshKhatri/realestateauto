# Operating the acquisitions communication boundary

Use [COMMANDS.md](COMMANDS.md) for the sequence and stop conditions. [HOST-INTEGRATION.md](HOST-INTEGRATION.md) defines the decision, return journal and recovery contracts. This release remains off until the operator resolves the recorded blockers.

## Before release

1. Verify the reviewed commit, account ownership, active host, complete evidence sources, historical dispositions and available disk. Preserve the incoming webhook and monitored inbox. Pause competing outbound processes. The timer is a bounded host worker. It does not replace those inbound services.
2. Set up a private directory at `$HOME/.config/wholesale` with mode 0700 and files mode 0600. Supply the names in `.env.example` through a protected environment. Use only shell and systemd compatible assignments in outreach.env. Never log, commit, forward or pass credentials on the command line. Rotate previously exposed credentials before any authorized use.
3. Use an absolute SQLite WHOLESALING_DATABASE_URL, SMS_STATE_DIR with the current ledger and campaign snapshot, OUTREACH_REVIEW_DB for the active review store and NATIONAL_AUTOPILOT_DROPS for mailbox_holds.json. Point OUTREACH_OPERATOR_CONFIG at the reviewed JSON. The host loads config/settings.yaml and private settings.local.yaml. Never initialize a blank commercial database or SMS ledger for release.
4. Configure the ten actual private pool entries under sender_accounts.accounts with id, email, role pool, password_env, enabled and daily_cap. The host file supplies primary by default. SMTP_USER is the reply inbox. Keep primary in mailbox_holds.json and exclude primary from managed sending and overflow. Check reply routing, authenticated alignment, monitored bounces and signed Telnyx callback ingestion. No Gmail connector participates in delivery.
5. Keep the historical cohort in the private historical directory and current registers in the private directory. Both contain national_send_state.json, do_not_contact.json, highwater.json and restrictions.jsonl. Each restriction has kind, value, reason and evidence_id. Include all 17 historical email identities explicitly, with domain, phone, party, organization and transaction restrictions as applicable. The historical directory also contains standalone, consistent wholesaling.db and sms_compliance.db backups. Verify the cohort's provenance. The count check alone cannot establish that these are the right identities. Preserve all 12 unknown records separately from the 1,207 known-state and reserved records.
6. Each approved operator JSON contains mailboxes and telnyx. Each mailbox has id, address, historical_daily_cap, operator_hold and live_send_permitted. Require primary with a zero cap, hold true and permission false. Use pool1 through pool10 with unique addresses. Explicitly authorize all ten for the staged roster only after review. Select one custom pilot via OUTREACH_MAILBOX_ID and OUTREACH_MAILBOX. The telnyx object contains profile_id, number, webhook, name, public_key, reported_balance_cents, monthly_cap_cents and live_send_permitted. Match the assigned E.164 number, profile, callback and public verification key to the protected environment. Omitted permissions are off.

## Warmup and release

Use a Monday–Friday Eastern calendar for capacity. Business-day age starts at seed. The release stage and the warmup limits both apply. Calendar age does not prove sender health.

| Business day | Each of four Gmail | Each of six business | Nominal total | Maximum scheduled email with full roster | Number |
|---|---:|---:|---:|---:|---:|
| 1 | 60 | 60 | 600 | 600 | 50 |
| 2 | 85 | 85 | 850 | 850 | 50 |
| 3 | 110 | 110 | 1,100 | 1,000 | 50 |
| 4 | 135 | 125 | 1,290 | 1,000 | 50 |
| 5 onward | 150 | 125 | 1,350 | 1,000 | 50 |

The first two limits cannot produce 1,000. At maturity the reserve is 350, or 25.9% of installed capacity. Gmail shares 600. Each custom domain shares 250. The host's own lower account limits and active holds remain binding. Default OUTREACH_EMAIL_SEED is 60. The number starts at 50.

* **Seed.** Register the complete roster with the stage off. Run preflight and seed. Seeding records limits without sending. Flip enables only the selected business mailbox and assigned number. Scheduled commercial work waits for ramp.
* **Canary.** Use a private canary.json array of 50 unique internal recipients, each with phone, internal true and approval_ref. Verify ownership, documented gateway authority and local zone. Preserve manifest order and its hash. The canary sends SMS only. It consumes all 50 slots and $2 of reservations that day. No further SMS allowance exists that day. A missing, conflicting, uncertain or rejected receipt, any carrier error, duplicate, cap violation or suppression error stops advancement. Require 50 distinct terminal outcomes and at least 45 delivered before entering soak.
* **Soak.** Count elapsed time from the stored soak changed_at. For promotion supply fast.json or standard.json containing that canary_hash, UTC epoch as_of no older than one hour, traceable evidence_ref, integer duplicates, cap_breaches, suppression_errors and carrier_rejections all zero, and a reviews array. Obtain the incident counts independently from the host and provider evidence. Missing fields fail. The audit retains the path, timing, evidence reference and digest, counters, delivery and sample score.
* **Quality.** Score distinct historical threads using thread_id, reviewer, and booleans grounded, tone, one_ask, no_invention and next_step. All five must pass for a thread to pass. At 24 to under 48 hours require at least 49/50 delivered and 135/150 passing. At or after 48 hours require at least 45/50 delivered and 405/450 passing. The fast path can supply all 450 early. Otherwise preserve the first 150 unchanged and add 300 distinct scored threads in quality.jsonl. Require 405/450 by midnight Eastern closing the first business day with 1,000 nominal slots at or after promotion. The stored reviews_due is exclusive. Overdue dispatch holds. A late completion is logged.
* **Ramp.** Recheck all ten SMTP logins, the number, release state and funding. The full roster becomes active. Enable the timer only after all release conditions pass. Submit only individual reviewed decisions. Do not feed it a legacy outbox.

## Cost control

Use integer microdollars. Opening evidence in opening.json has period as YYYY-MM in Eastern time, cost_micro_usd and evidence_ref for preexisting spend. Count only unallocated spend. The monthly ceiling is 6,000 cents. Reserve $0.01 per lookup and $0.03 per single segment. A mobile inquiry therefore reserves $0.04, or $2 for 50. No per-message email debit is modeled.

| SMS operating days | Segments | Projected reserve | Remaining from reported $51.48 |
|---:|---:|---:|---:|
| 21 | 1,050 | $42.00 | $9.48 |
| 25 | 1,250 | $50.00 | $1.48 |
| 30 | 1,500 | $60.00 | −$8.52 |

The reported starting balance funds 25 whole days under these assumptions. It is not a current provider reading. Each preflight requires a fresh balance of at least $42 and names the shortfall in microdollars. The monthly cap and available balance apply independently. Nonmobile lookups, diagnostics, prior spend, carrier fees and other systems can shorten runway. No automatic top-up. Reconcile the immutable operation ledger with actual statements. A restart must reuse the same database.

Reject empty SMS, more than 160 characters or more than one encoded segment before submission. GSM extension characters can use two units. Unicode permits 70 UTF-16 units for one segment. Inspect outreach_segment and segment_budget_rejected. Overlength is a budget incident. Return for editing and fresh approval. Never split automatically. The approved first-touch sentence is “Reply STOP to opt out”. Current host rewriting prevents that handoff.

## Daily operation and exceptions

* Keep 6,000 email and 500 SMS decisions available. At target that is six and ten days respectively. Warn at five days, escalate at three, page at one. Check host status for incoming verified counts. The 600 email floor alone leaves a daily gap of 400 at full volume without additional supply or eligible follow-ups. The 100 mobile floor is a host evidence count. Actual lookup is still mandatory.
* Ten email workers and one SMS worker use local weekday windows from 08:00 inclusive to 21:00 exclusive. Respect at least 60 seconds between sends from the same domain and 10 seconds per recipient domain. Email spacing is 45–180 seconds by mailbox and SMS spacing 8–25 seconds. These are minimum randomized delays per job. A cap defers the same feed key. Check for expired approval before rescheduling.
* Import delivery feedback with origin, source_id, channel, endpoint, observed epoch seconds, thread, outcome and evidence matching the job key or Message-ID. For a new file use `python -m outreach ingest "$OUTREACH_REVIEW_DB" "$P/feedback.jsonl"`. Expect recorded or duplicate. Stop on rejected, conflicting or unmatched evidence. Sync to the host. Permanent hard bounces are never cleared by restarting. Inspect the failed address, authentication, source quality and related pending jobs. Do not infer the recipient from a mailer daemon address.
* The last 100 dispatches per mailbox, or all available when fewer, determine health. Pause at 4% bounce or 0.3% complaint. One complaint in 100 trips the rule. Spam placement halves capacity, rounded down. A bounce pause resets warmup. A pre-submission auth refusal or pause alerts the host and excludes that domain for affected jobs. Healthy mailboxes can take the same keys immediately when their timing allows. A pause never makes primary eligible. Use resume.json with box and evidence_ref only after remediation. A global pause and restart do not clear individual holds.
* STOP, STOPALL, UNSUBSCRIBE, CANCEL, END and QUIT suppress. HELP routes to review. Confirm questions, outstanding reply deadlines, manual responses and ambiguous identities daily. Never treat a draft as an answer. Uncertain provider outcomes require lookup and escalate at ten minutes. Reconcile the exact recipient and provider ID. No blind retries or replacement revision to evade an existing claim.

## Pause, rollback and registration

Stop the timer and allow the active unit to finish. Pause both channels, verify stage off and back up the application databases and review store. Keep STOP processing active. For a software rollback use the previously reviewed application build with outbound disabled. Preserve migration tables containing history. The empty-only downgrade rejects populated state. Restore snapshots in isolation, reconcile all later receipts, charges and restrictions, then restore the review journal, sync and re-run coverage. Never erase the prior canary hash or submissions to force a new release.

If 10DLC registration changes or is rejected, pause SMS and preserve the carrier codes and campaign history. The account owner must review the brand, truthful use case, sample messages, acquisition of permission, disclosures, HELP and STOP handling with the provider. Correct or re-register through the provider's approved process. Confirm brand status, MNO_PROVISIONED, ASSIGNED, the exact profile and number, the permitted use case, the current local campaign snapshot and signed callback before repeating preflight. A changed sender or campaign requires review of the old immutable scope and pending claims. The service does not register campaigns or override provider decisions.
