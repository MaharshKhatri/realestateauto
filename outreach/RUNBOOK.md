# Outreach operator runbook

[COMMANDS.md](COMMANDS.md) gives the order of operations and stop conditions. Use a private directory outside Git, mode 0700 with files mode 0600. Run the managed worker separately from unrelated processes. All applicable approvals and restrictions remain in force.

## Inputs and ownership

* The application loads `config/settings.yaml`, private overrides and environment. Use an absolute `WHOLESALING_DATABASE_URL` for the existing SQLite file. Point `SMS_STATE_DIR` to the directory containing the authoritative ledger and campaign state. Never create an empty ledger to pass preflight.
* The private sender environment supplies the profile, public webhook verification key, HTTPS webhook URL, E.164 number and one mailbox ID and address. Supply the API key through a secret manager. Revoke any disclosed key before deployment. The primary stays on hold and cannot be substituted.
* The operator JSON contains a mailboxes array with primary and pool1 through pool10. Entries specify id, address, historical_daily_cap, operator_hold and live_send_permitted. Exactly one custom-domain pool entry is permitted. The telnyx object supplies profile_id, number, webhook, name, public_key, reported_balance_cents, monthly_cap_cents and live_send_permitted. The cap is 6000 cents. The app's private sender_accounts.accounts entry must match the chosen ID, address, password_env and cap. The host holds file must retain the primary.
* Match restrictions against actual SMS STOP, postal and phone suppression sources, national sender state, email DNC, high-water marks and manual evidence. Each restrictions.jsonl line supplies kind, value, reason and evidence_id. A postal suppression key is never interpreted as an email address. Refresh restrictions before each due decision. If any register or the inbound feed is incomplete, pause.
* opening.json contains the current Eastern month in period (YYYY-MM), cost_micro_usd for earlier unallocated spend and a nonempty evidence_ref. Reconcile partial months and costs incurred by other workers against the provider statement. Do not count the same expense twice.
* canary.json contains an array of exactly 50 distinct internal destinations. Each entry has phone, internal set to true and an approval_ref. Keep the approved file immutable. Independently confirm list ownership and the approved campaign purpose. The existing SMS ledger must contain documented permission, a current expiry and timezone for every target.
* quality.jsonl has one independently scored record per historical thread. Provide thread_id, reviewer and booleans grounded, tone, one_ask, no_invention and next_step. A pass needs all five. Review every critical exception separately.

## Scheduling and safety

The host calls `outreach.scheduled.deliver_due(engine, review_db, ids, decision)` with the migrated application engine and a current private review database. Use the real integer contact_id, lead_id and property_id in ids. The reviewed decision uses the context in examples/decision.json, a decimal string property_id, the same integer contact_id and lead_id, due epoch seconds, approved body, approval_ref, and subject for email. Its approved_digest is the host-approved digest of ids, channel, normalized endpoint, stripped subject and stripped body in order. It binds a decision to the reviewed text. It does not authenticate an untrusted producer. Only the trusted application may invoke this callback.

SMS also needs affirmative_consent and line_type mobile in the decision. Telnyx must separately return mobile before enqueue. Use a single supported segment with an opt-out and no subject. A landline returns email_only. The host can issue a separate, eligible email decision. A hold never triggers a channel change. The managed queue checks the recipient again before handoff. Keep acceptance, signed delivery, inbound replies and financial settlement as separate events.

A managed job has a unique channel and decision revision key. Unknown provider results, abandoned claims and reservations require reconciliation. Never manufacture a new revision to retry. Use provider IDs and normalized endpoints, then compare signed receipts and the application ledger. Preserve evidence even after a pause.

## Spending, monitoring and recovery

The monthly limit applies to this application's reservations, measured in integer microdollars in America/New_York. The reservation assumptions are $0.01 per lookup and $0.03 per single SMS. Allow $2 for the 50-message canary. A pace of 500 new lookups plus 500 submissions per day would reserve $20 daily, or $600 in 30 days. Reconcile actual provider rates, fees and prior spend first. The balance can impose a tighter limit. This control does not change provider billing or cap unrelated workers.

On a hard bounce, suppress the address across all senders and inspect recent mailbox performance. On rejection, complaint, missing receipt or unexpected charge, pause and investigate before resuming. Check brand, assigned number, campaign, profile and webhook independently with the provider. Registration changes require a separate provider process. Keep signed inbound handling available during a pause.

Keep consistent snapshots and monitor free space, database integrity, WAL growth, outstanding claims and oldest unanswered thread. Restore into isolation first. Reconcile all post-backup submissions and restrictions before considering a release. Roll back unused outreach tables only through migration.downgrade. A database carrying sender, charge or job history must be preserved.
