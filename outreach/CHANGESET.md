# Operating changes on outreach-engine

The comparison starts at `1c104a55499ba422bbf3c1abbb54a963c963f00f`. Values in the first column describe the previous operating specification. Where it differed from executable code, the change column identifies the difference.

| Section | Previous | Current and enforcement | Files in outreach/ |
|---|---|---|---|
| 3.1 | 1,500 mixed events, 1,000/500 ambiguous | Dispatch 1,000/50 per business day. Test 1,050 outbound plus 450 other events concurrently. Keep the independent 1,000/500 processing test. | policy.py, preflight.py, load.py, INTERFACE.md |
| 3.2 | One custom account and one number | Seed ten accounts, flip only the pilot, observe, enable all ten plus the same number. Primary always zero. A one-account manifest cannot ramp. | release.py, control.py, schema.py, COMMANDS.md |
| 3.3 | Ramp 150 SMS/day | 50 at seed, canary and promotion. A single number shares the global 50. | policy.py, release.py, governor.py, dispatch.py |
| 3.4 | Nominal 120 per mailbox and 300 per domain, lower legacy account settings possible | Four Gmail accounts at 150 each. Six business accounts at 125 each across three domains capped at 250 each. All Gmail accounts share spacing and a 600 aggregate. Nominal 1,350, operating limit 1,000. | policy.py, governor.py, queue.py, scheduled.py |
| 3.5 | 20 at seed, older simulation reached 26 on day two | Configurable seed 60. Add 25 per business day through day four subject to ceilings. Day five holds 150/125. Bounce pause resets the warmup clock. | .env.example, policy.py, governor.py, queue.py, release.py |
| 3.6 | 48 hours only | Standard at 48 hours, fast at 24 hours with at least 49/50 delivered. Verify four zero incident counters, retain the evidence and decision. | promotion.py, release.py, control.py |
| 3.7 | 450 distinct and 405 passing before ramp in the operating plan. Earlier advance did not enforce this. | Standard 450/405. Fast 150/135, then the original 150 and 300 more for 450/405 by the first full-volume day's close. Overdue dispatch stops. | promotion.py, scheduled.py, review.py (existing scoring), control.py |
| 3.8 | 50 internal messages | Still 50. Each reservation debits that day's single SMS quota. A completed canary leaves zero additional sends that day. | dispatch.py, governor.py, RUNBOOK.md |
| 3.9 | 6,000 cents/month, no minimum runway | Keep 6,000 cents. Require 21 × 50 × 40,000 microdollars, or $42. Report the exact shortfall or unknown balance. | policy.py, release.py, budget.py (existing reservations) |
| 3.10 | 1,500 email and 800 phone leads daily, ten days of inventory | 600 verified email and 100 verified mobile per day. Depth floors 6,000/500. Alerts at five, three and one day. | policy.py, metrics.py, intake.py, host.py |

## Schema and host corrections

The settings file is `config/settings.yaml`. The private account roster comes through `engine.sender_pool`. A root-level settings file and synthetic contact tables are unnecessary. The host joins Contact to Lead and Property using integer keys. The decision carries property_id as a decimal string. InboundReply stores a naive Eastern received time. Interaction stores structured debrief_json. Valuation.is_current and Lead.offer_amount determine which host price is authorized. The migration now verifies Valuation as well as the existing seven models.

The four existing outreach tables stay intact. The new ten tables cover mailbox state, audit, quality, dispatch, feed, returned events, cursors, feedback, segment evidence and reconciliation. An empty downgrade is supported. Existing state cannot be discarded by downgrade. SMS intake reads inbound.text and uses provider plus event_id. The receipt table changes in place and has a composite provider_id and phone key. The outbound ledger, desk and receipt counts overlap. Postal mail restrictions cannot be treated as email addresses. The private SMS database was unavailable for row-level verification.
