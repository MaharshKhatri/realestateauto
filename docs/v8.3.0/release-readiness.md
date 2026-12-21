# Release Readiness Verdict: v8.3.0

## Verdict

**Ready for independent code review. Not approved for production deployment.**

The candidate is a coherent, testable release candidate that preserves the intended safety controls while correcting their implementation. It introduces no new full-suite regressions against the pristine v8.2.18 baseline and fixes one baseline failure. It does not yet satisfy every production-readiness requirement, so deployment, live sending, spending and permission changes remain unauthorized and unperformed.

## Evidence behind the verdict

- One integration branch, `codex/release-v830-20261221`, layered once on PR #56 head `072c0184`, which already contains PR #55 and PR #54. No PR was merged and no change was applied twice.
- Candidate full suite: 39 failures, all present on the pristine baseline. Baseline compared set: 40 failures. Candidate introduces zero new failures and fixes `test_v70e_negotiation_buyer_priority.py::test_the_orchestrator_runs_priority_then_a_lower_sourcing_round_hourly`.
- One candidate-only regression was found and fixed: the new `wholesale-inbound.service` now carries `Restart=on-failure`, `RestartSec=15` and `MemoryMax=512M`.
- No assertion was weakened, no test deleted and no failing test skipped to produce green output. Baseline failures are documented in `test-comparison.md`.
- New focused suites for evidence recording, acquisition controls, runtime health and stress all pass.
- No deployment, service restart, live outbound message, purchase, account-permission change or production-state write was performed.

## Exact remaining blockers

1. **Unified final dispatch gate is not complete.** Email and SMS still enforce overlapping rules at separate call sites. `send_lockdown` is the hard last-mile lock for both, but there is no single composed gate that owns every transport rule in one place. This is an architectural requirement, not a test failure, and must be closed before a production release.
2. **Real-time inbound latency is not live-validated.** The decision layer, durable dedupe and escalation boundaries are tested synthetically, but there is no production p50/p90/p95/p99/max measurement. The optional `wholesale-inbound` timer is not enabled or live-validated.
3. **No live end-to-end mailbox validation.** Duplicate-answer prevention, Sent-versus-draft reconciliation and acknowledgment classification are covered by synthetic tests, not by the live mailbox set.
4. **No deployment, backup or rollback was executed.** The deployment guide contains exact commands and verification steps, but host access and explicit deployment authorization are required. No production backup was taken or restored.
5. **No live evidence has been recorded for legacy deals.** The supported recorder exists and is tested, but operators must enter reviewed marketing and funding evidence before those deals can pass the gates. The candidate does not invent or auto-promote evidence.
6. **Baseline failures need external conditions.** The remaining 39 failures are baseline conditions: the promotional Anthropic credit ended 2026-12-17, optional `dnspython` is absent, network-isolated tests cannot reach ArcGIS, and date-sensitive fixtures differ. Resolving them requires an authorized budget/credential change or separate production work.
7. **Provider terms and campaign registrations were not re-verified.** Existing limits, windows, DNC/STOP records, SMS permission and suppression were preserved, but external provider state was not changed or live-checked.
8. **Hamilton remains withdrawn.** The property stays out of marketing and the refund remains pending unless newer authoritative evidence is reviewed and recorded through `record_deal_evidence.py`. No reinstatement evidence was asserted or invented.

## What is ready now

- Reviewable code, migrations-free state additions, tests and operator documentation.
- Validated acquisition paths for marketing authority and offer funding, with named reviewers, HTTPS provenance, expiry and atomic writes.
- Fail-closed withdrawal handling, financial safeguards and funded-buyer requirements.
- Bounded systemd units and a read-only runtime health diagnostic where unknown is not reported as zero.
- A deployment guide with backup, shadow, preflight, canary, health, rollback and duplicate-timer checks, ready for an authorized operator.

## Conditions to promote

Promotion requires, at minimum: closing blocker 1; an authorized deployment window with a verified backup; enabling and live-validating the inbound path with measured latency; recording real evidence for any deal expected to market or receive an offer; and a separate authorization for live sends, spending or permission changes. Until then, this candidate must not be merged, deployed or used to contact anyone.
