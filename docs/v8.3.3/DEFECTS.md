# v8.3.3 final-boundary defects

This patch corrects seven independently reproduced defects in the v8.3.2 candidate
`763b8ae34c6802d5e61ab8efd6b06ec075217883`. All checks are offline and synthetic.
No production state, credential, provider, or real recipient is used.

## Defect map

| ID | Defect and root cause | Affected boundary | Correction | Regression |
|---|---|---|---|---|
| V833-01 | `scripts/national_autopilot.py::send_smtp` authorized the message before opening SMTP, then called `send_message` immediately after `login`. A STOP written during login was never re-read. | National Gmail SMTP provider boundary | Re-runs the same `authorize_email` decision after login and immediately before `send_message`; refusal raises `DispatchBlocked`. | `test_national_smtp_rechecks_stop_after_login_before_sending` |
| V833-02 | `engine/sender_pool.py::smtp_send` had the same pre-login-only authorization. Its broad `except` also classified an authorization refusal as a transport failure, which could trigger mailbox failover and a strike. | Pooled Gmail SMTP provider boundary | Re-runs `authorize_email` after login before send, and re-raises `OutboundBlocked` before the transport-error handler so a final refusal is not failed over. | `test_sender_pool_rechecks_stop_after_login_before_sending` |
| V833-03 | `engine/sms_gateway.py` checked suppression before reserving the send, but the primary and fallback provider calls happened later. When the primary failed after a STOP arrived, the fallback was still called. | Telnyx/Twilio SMS primary, direct fallback, and fallback-after-primary-failure boundaries | Adds a provider-boundary authorization helper that rechecks the DNC ledger and `authorize_sms` immediately before every provider call; it marks the outbound failed and raises the specific refusal. | `test_sms_fallback_is_not_called_after_stop_arrives_during_primary_failure` |
| V833-04 | `engine/contract_state.py::withdrawal_reason` honored any `withdrawal_cleared` proof before considering the durable withdrawal, so an older reinstatement review could erase a newer cancellation notice. | Contract withdrawal state, not a provider boundary | Carries the durable withdrawal timestamp and clears only when `cleared_at >= withdrawal_at`; an older clearance leaves the newer cancellation in force. | `test_an_older_reinstatement_review_cannot_clear_a_newer_cancellation` |
| V833-05 | `engine/business_watchdogs.py::evaluate` only emitted a queue finding when the age was non-null and over the limit. An explicitly unreadable age therefore produced no finding and looked healthy. | Watchdog queue-age evaluation | When `queue_age_hours` is present but null, emits an `unknown` finding instead of silence. | `test_an_explicitly_unreadable_queue_age_is_an_unknown_finding_not_a_pass` |
| V833-06 | The same watchdog treated `pending_approvals > 0` with a null oldest age as healthy because the comparison was skipped. | Watchdog approval-age evaluation | Emits an `unknown` finding for pending approvals whose oldest age cannot be read. | `test_pending_approvals_with_an_unreadable_age_are_not_reported_healthy` |
| V833-07 | `engine/send_lockdown.py::seller_contacts` caught an unreadable deal ledger and returned the cache, which was empty on a cold start. `is_seller_side` then returned false and the seller-side lock allowed automated e-mail and SMS. | Seller-side e-mail and SMS gate before dispatch | Marks the cache degraded, exposes `seller_side_unreadable`, fails `email_block` and `sms_block` closed, and treats `is_seller_side` as true while degraded. | `test_an_unreadable_seller_ledger_fails_closed_instead_of_becoming_empty` |

## Additional boundary regression

`engine/agent_outreach.py::deliver` had the same pre-login-only authorization shape as
V833-01/V833-02. It was not one of the seven observed failures, but the patch applies the
same provider-boundary recheck and prevents `OutboundBlocked` from becoming a mailbox
strike or retry. It has its own regression:
`test_agent_outreach_rechecks_stop_after_login_before_sending`.

This makes eight new tests: seven for the seven defects and one defense-in-depth test for
the agent SMTP boundary.

## Residual limit

A STOP written after the final authorization check but before the provider accepts the
message remains a theoretical interval. The patch checks as late as client code can,
immediately before the provider call. Eliminating that interval would require atomic
suppression at the provider, which this repository does not control.

## Safety audit

`python scripts/audit_safety.py` runs the complete 17-check offline audit and writes JSON.
On the patched source `f190e8b` it reported 17 passed, 0 failed, verdict PASS. On candidate
`763b8ae` it reported 10 passed, 7 failed. The captured patch result is
`safety-audit-patch-f190e8b.json`.

## Compact defect suite for independent integration

`python scripts/audit_defect_regressions.py` runs only the seven defect checks and emits
machine-readable JSON with one result per defect:

- `FIXED`: the invariant holds in that checkout.
- `PRESENT`: the defect reproduces.
- `ERROR`: the check could not run.

It exits 0 only when all seven are `FIXED`. The captured results are
`defect-regressions-candidate-763b8ae.json` (7 `PRESENT`) and
`defect-regressions-patch-f190e8b.json` (7 `FIXED`).

## Baseline comparison

The 36 non-Git candidate failures were reproduced on the untouched baseline. The exact
node-ID lists and the `diff: IDENTICAL` result are in `baseline-failure-comparison.txt`.
The other seven candidate failures were missing-Git artifacts and pass when `.git` is
present. They are not code regressions.

## Reproduction

Run from the repository root of the checkout under test:

```bash
python scripts/audit_safety.py
python scripts/audit_defect_regressions.py
python -m pytest -q --disable-warnings tests/test_v833_release_audit.py
AI_ALLOW_PURCHASED_BALANCE=1 python -m pytest -q --disable-warnings
```

`AI_ALLOW_PURCHASED_BALANCE=1` is a test-only switch that separates the expired
December 17 promotional AI-credit cutoff from code behavior. It does not authorize paid
API use. Every test still uses the repository's network-isolation fixtures.
