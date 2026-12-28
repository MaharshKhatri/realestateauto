# Host account handoff

**Scope of status.** CONNECTED means an executable path has run against the checked-out host models and an isolated database. OUTSTANDING means deployment or required evidence is missing. No service ran on the production VM. Run [COMMANDS.md](COMMANDS.md) in order. Preserve the existing signed webhook, email intake and review processes through every pause.

## 4.1 · Due decisions — CONNECTED

**Files and symbols.** `bridge.publish`, `bridge.collect`, `bridge.stage`, `host.cycle`, `feed.claim` and `feed.once` in the corresponding outreach modules. The host timer runs `python -m outreach.host once`. Each of ten email workers and one SMS worker takes at most one due item and opens the current `OUTREACH_REVIEW_DB`. No legacy sender queue is scanned.

**Evidence and input.** A trusted application process calls `outreach.bridge.publish(engine, d)` using the migrated SQLAlchemy engine, or submits a private JSON object with `python -m outreach.host publish "$P/decision.json"`. An existing producer may instead commit an Interaction with outcome `outreach_due`, matching channel, lead_id and contact_id, and debrief_json containing the object under `outreach`. Use an application-owned producer. Never expose the publisher to an untrusted request.

| Decision fields | Contract |
|---|---|
| id, revision, channel, endpoint, mailbox | Stable nonempty ID, positive integer revision, email or sms, verified destination, optional preferred pool ID for email. Never primary. |
| lead_id, contact_id, property_id | First two are positive integers. The last is a decimal string. Match the existing Contact, Lead and Property rows. |
| role, party, organization, related_parties, transaction, market, zone, thread | Role is seller, buyer or listing_agent. Use verified identifiers, a list of related names, a supported city, recipient IANA zone and stable thread reference. |
| purpose, body, subject | nonbinding_inquiry or reviewed_offer. Include the actual street and business identity. Supply an email subject. Omit subject on SMS. |
| created, due, expires, verification_until, dnc_until | Integer UTC seconds. Decision, verification and DNC evidence must still be current. |
| source, evidence, verification_evidence, approval_ref, approval | Nonempty references to source records and independent review. Approval must be reviewed. |
| identity_verified, business_reviewed, contact_verified, restrictions_checked, dnc_clean | True only after the host verifies each check. identity_conflict must be false. restrictions and open_conflicts are empty lists for clear decisions. A supplied denial or expiry is respected. |
| approved_digest | With all three IDs as integers in ids, use `outreach.legacy.digest(ids, channel, normalized_endpoint, subject.strip(), body.strip())`. The subject defaults to an empty string. Normalize with `outreach.legacy.point`. This binds approved text to a contact. It does not authenticate the producer. |
| valuation_id, offer_cents | Required for an offer. Both are integers. See 4.5. |
| line_type | A host-reported mobile contributes to the supply gauge. Every target still receives its own lookup before an SMS job is created. |

**Output and recovery.** The direct publisher commits the Interaction and pending feed row together under BEGIN IMMEDIATE. The collector commits the journal cursor and imported rows together. Identity is the digest of channel, id and revision. Identical repeats have one effect. A changed payload with the same revision fails. Only a pending or held predecessor can be superseded. A malformed journal entry aborts its batch. Correct the source under host change control, then run another pass. A claim expires after 180 seconds. Only a claim with no job can automatically return to pending. A queued job found after a crash is held. Provider operations run outside the claim transaction.

**Test.** test_timer_to_single_host_decision and test_shutdown_and_restart. **OUTSTANDING in production** — no verified producer of approved decisions, installed account roster or live feed exists in this checkout. The timer consumes the host journal. It never promotes a legacy draft into an approved decision.

## 4.2 · Eligibility — CONNECTED

**Files and symbols.** `scheduled.deliver_due`, `eligibility.record_check`, `queue.gate`, `dispatch.contact_record`, `dispatch.sms_clear`, `dispatch.enqueue`, `dispatch.enqueue_email` and `governor.reserve`. Input is one claimed decision, linked host rows and the current review store. Recheck identity, active lead, restrictions, reply history, time, content and host authorization. Email requires live MX. SMS requires E.164 and an exact mobile lookup. The provider result must be fresh within 120 seconds at claim. Landline yields email_only, unknown yields line_type_hold. No automatic email is generated.

**Evidence and recovery.** The two evaluations write eligibility_enqueue and eligibility_send with the job reference, phase result and exception type. An enqueue failure ends the attempt before the second phase. Admission and slot reservation commit together. A unique application job is claimed before transport. Quiet time and unavailable slots defer the existing feed key. An authorization failure holds it. The final verification sees intervening restrictions. Check outreach_audit and outreach_segment before investigating a claim. Tests include test_scheduled_email_scope_and_recheck, test_stop_during_lookup and test_multisegment_is_logged_before_cost.

**OUTSTANDING for live first-touch SMS** — engine.deal_controls.sms_permission still requires documented authority for program traffic. engine.sms_gateway.strip_opt_out removes the required sentence. The managed provider refuses changed wording. Resolve those host requirements before deployment. No code in this pass changes those host files.

## 4.3 · Observations and return path — CONNECTED

**Files and symbols.** `intake.pull` reads InboundReply and the ledger inbound and desk_sms_receipt tables. `events.webhook` verifies signed entries when called by a host handler. `events.ingest` accepts operator evidence. `bridge.mirror` and `bridge.insert_event` write outreach_event in the commercial database and add an Interaction for linked dispatch results. Every return has origin, source_id, kind, payload and time. Match feedback using evidence equal to the application job key or provider message ID and the normalized recipient. Unknown associations and unanswered questions remain visible for review.

**Transactions and recovery.** The review store commits before inbound checkpoints. A crash between commits replays the same IDs. The host commits mirrored events with its cursor. Mutable receipts are rescanned by content fingerprint. Conflicting IDs stop or flag review. STOP updates restrictions in the intake transaction. The gateway's own DNC table is checked again before SMS. Hard bounces are permanent. Restore archived permanent restrictions from the host journal with `host restore`, then sync. A simultaneous loss of both stores requires independent registers and post-backup evidence. Tests include test_host_intake_changes_and_replay and test_mirror_restore_and_question.

**OUTSTANDING in production** — verify signed webhook delivery, actual host inbox population, operator feedback imports, historical coverage and alert consumption. An event in the host journal is not evidence that a person read it.

## 4.4 · Uncertain outcomes — CONNECTED

**Files and symbols.** `reconciliation.sweep` and `reconciliation.lookup` take uncertain jobs and stale in-flight jobs. An email search matches one Gmail Sent Message-ID and recipient. SMS uses the stored provider ID or the matching ledger ID, then checks sender, profile and recipient on the provider response. Missing, ambiguous or unavailable results remain unknown. There is no automatic resubmission.

**Transactions and recovery.** Persist one reconciliation per job. Read the provider outside the lock. Commit job state, feed state and return event together. Recheck at most once per minute in normal operation, up to 100 per pass. At the first pass at or after 600 seconds from checked_at, write one uncertain_10m alert even when no lookup ID exists. Escalate to the operator responsible for the host journal. Reconcile provider evidence before authorizing any follow-up. Test test_escalation_and_lookup_only. **OUTSTANDING** — actual provider lookups and on-call notification are unverified.

## 4.5 · Negotiation ceiling — CONNECTED

**Files and symbols.** `bridge.ceiling` and `bridge.offer_body` use Property.city and annual_taxes, the current Valuation ID, ARV, repairs and conservative MAO, Lead.offer_amount and the host's quant_pricing.costs_for and quant_offer. The maximum is the lower of walkaway and conservative MAO, rounded down to cents. The exact reviewed offer must also match the host offer. Only the generated email wording and subject Property inquiry can use this path.

**Transactions and recovery.** Read at publication, admission and again from the host session before SMTP submission. No price is cached for reuse. Unknown or changed valuations, unsupported pricing, missing taxes, ambiguous current rows or an amount above the ceiling abort the offer. Return a fresh host decision only after new review. The same job identity prevents replay. Tests include test_offer_ceiling_refresh and test_pricing_real_binding_and_unsupported_markets.

## 4.6 · Systemd — OUTSTANDING on the production host

**Files and symbols.** `systemd/install.sh` renders `wholesale-outreach.service` and `wholesale-outreach.timer` for the account home and username. The service calls host.main with the protected environment. Requires data/CLOUD_ACTIVE, no data/MAC_ACTIVE and the environment file. Install, verify, enable and start using the ordered commands. Enabling was verified in an isolated filesystem tree only.

**Failure and recovery.** A oneshot pass exits with counts or a redacted error. The timer waits five seconds after completion. SIGTERM and SIGINT stop new claims, allow current handoffs to finish and join workers. Checkpoints are already durable per transaction. Systemd allows five minutes before forced termination. If interrupted, restart with the same databases and use lease recovery and reconciliation above. No second daemon or queue drain is needed. Test test_shutdown_and_restart and inspect systemd verification output. No production deployment was authorized.
