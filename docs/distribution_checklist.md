# Distribution checklist (any deal, any channel)

Run this before any buyer marketing, price update or deal sheet goes out, and again after any correction. Every line needs
evidence (a command output, a ledger field, a message id), not a summary. No names, phones, streets or prices belong in this file.

## 1. Status: is the deal what we say it is?
- [ ] Contract state read from the deal ledger (`stage`, `contract_executed`, `status_evidence`), not from a message or a digest.
- [ ] Signed contract on file (title file number recorded); seller acceptance is OUR number (`money_safety.acceptance` = accepted), not a
      counter, a conditional or another buyer's offer.
- [ ] Inspection / notice deadlines computed in business days and present in `emd_tracker --status`; the watch config
      (`state/watch_deals.json`) carries the deadline and its name.
- [ ] Listing status re-read (pending / off market / sold) within 72 hours.

## 2. Eligibility: may this deal be marketed, and to whom?
- [ ] State gate allows buyer marketing (`send_state_gate.blocked_reason`); MI / AL buy-box only; PA and blocked states never.
- [ ] No `no_assignment`, `no_wholesalers`, `dead`, `human_only` or manual-takeover flag on the deal.
- [ ] Buyer price is the one pinned price (`deal_ledger.pinned_buyer_price`) and leaves at least the $1,000 fee after buyer-paid costs.
- [ ] Recipients are real cash buyers (recorded purchases, a stated buy box or a prior reply), never the listing agent, the seller side
      or anyone at the listing brokerage.
- [ ] "Confirmed" non-circumvention gate still holds before any street, agent contact or document.

## 3. Suppression: will every stop hold at the moment of sending?
- [ ] Global stop list readable (`send_lockdown.stop_reason` on a probe returns no error); a damaged list must refuse, not pass.
- [ ] Every recipient checked against the stop list, the DNC book (dot / +tag spellings), the SMS `dnc` table and suppression history.
- [ ] Operator-only contacts refused on every channel (`send_lockdown.sms_block` / `email_block` for each listed phone and address).
- [ ] Passed, withdrawn and hand-handled buyers excluded for this deal; per-person duplicates folded (person, phone, company, domain).
- [ ] Texts: approval-only is on (`python -m engine.sms_approval --count` grows, nothing reaches Telnyx without `--send`); no cold SMS.

## 4. Publication evidence: what exactly will be said?
- [ ] Copy uses verified facts only for a guarded deal (`verified_copy_only` on, `verified_lines` set): price, as-is, disclosed defects,
      independent verification, appointment-only access, closing date.
- [ ] No ARV, rehab, occupancy, rent, yield, Section 8, bedroom / size, access or deposit claim unless it is documented in the file.
- [ ] No inspection / cancellation / contingency wording to buyers; urgency only from the closing date and the offers deadline.
- [ ] Nothing says the operator attends a showing or a video call.
- [ ] Every queued item (pitch, price update, metro action, packet, attachment, template, retry) built from the CURRENT facts; anything
      built earlier is quarantined (held with a reason), never replayed.

## 5. Correction history: does anyone hold an older, wrong version?
- [ ] List every message already sent on this deal (Gmail Sent of all mailboxes + the SMS ledger), with what it stated.
- [ ] For each recipient who received a fact that is now wrong: a correction is drafted for approval, not sent automatically.
- [ ] The correction and its reason are written on the deal (`status_evidence` / notes) so the next run does not repeat the old fact.

## 6. Inbound ownership: who answers what comes back?
- [ ] Each reply channel has one owner: e-mail approvals (`mail_hub.py --approvals list`), SMS drafts (`engine.sms_approval --list`),
      Google Voice relays (read separately from Voice history).
- [ ] An inbound message counts as unanswered only from the stored record (ledger / approvals / Sent), never from a notification alone.
- [ ] The weekend watch is running (`systemctl list-timers wholesale-deal-watch.timer`) and its last status file is fresh.
- [ ] Scheduled deal checks exist, survive a restart and produce a visible alert; a scheduled check is not a completed action.

## Report
State, for this deal: delivered actions (with message ids), merely scheduled actions, queued-and-held counts, unanswered inbound,
blocked channels and the next scheduled check.
