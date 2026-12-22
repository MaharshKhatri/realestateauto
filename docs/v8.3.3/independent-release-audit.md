# Independent Release Audit — realestateauto v8.3.x

**Audit date:** 2026-12-22
**Frozen candidate:** `763b8ae34c6802d5e61ab8efd6b06ec075217883` (PR #57, `codex/release-v830-20261221`)
**Baseline:** `09d7f6092447c2a17e985ca170a0a498fdc329d7` (`origin/claude/project-thread-gqyfg2`)
**Patch candidate:** `f190e8ba7494f101cd31429c252af965f3011ee2` (`audit/v832-final-boundary-defects`)
**Mode:** offline, synthetic data, no paid APIs, no real communications, no production writes.

## Verdict

**BLOCK the frozen candidate `763b8ae` for release.** Seven safety defects reproduce on it. Six are provider-boundary or state-age defects; the seventh is a fail-open seller-side lock when the deal ledger is unreadable.

**The patch `f190e8b` is the minimal re-verification candidate, not an approved deployment.** It passes the 17-check safety audit and all eight new synthetic regressions, and its full-suite run reproduced only the same 36 known date-sensitive failures with no new failures. Antigravity owns production diagnostics and deployment. This audit performed no merge, deployment, service restart, or live send.

## Confirmed Defects

| # | Defect | Candidate evidence | Patch result |
|---|---|---|---|
| 1 | A STOP recorded during SMTP login did not stop the national sender at the provider boundary | `national_email_stop_at_provider_boundary` FAIL | PASS: `DispatchBlocked` before acceptance |
| 2 | A STOP recorded during SMTP login did not stop the pooled sender | `sender_pool_email_stop_at_provider_boundary` FAIL | PASS: `OutboundBlocked` before acceptance |
| 3 | After primary SMS failure, the fallback provider was called even though STOP arrived during primary dispatch | `sms_fallback_stop_at_provider_boundary` FAIL (`primary=1, fallback=1, result=sent`) | PASS: fallback blocked before acceptance |
| 4 | An older reinstatement clearance erased a newer cancellation | `newer_cancellation_beats_older_clearance` FAIL (`stage=UNDER_CONTRACT`, `status=buyer_confirmed`) | PASS: newer cancellation remains withdrawn with refund pending |
| 5 | An explicitly unreadable queue age produced no watchdog finding | `watchdog_unknown_queue_age` FAIL (`findings []`) | PASS: reported as `unknown` |
| 6 | Pending approvals with an unreadable age produced no watchdog finding | `watchdog_unknown_approval_age` FAIL (`findings []`) | PASS: reported as `unknown` |
| 7 | With an unreadable deal ledger and a cold seller-contact cache, the seller-side lock treated every seller as a stranger | `seller_ledger_unreadable_fails_closed` FAIL; direct reproduction returned `block=''`, `seller? False` | PASS: refuses with `seller-side list unreadable (fail closed)` |

The candidate audit log is `logs/audit-safety-20261222.log`: **10 passed, 7 failed, verdict FAIL**. The patched log is `logs/audit-safety-patched-20261222.log`: **17 passed, 0 failed, verdict PASS**.

## Patch Scope

Commit `f190e8b` changes eight files: `scripts/national_autopilot.py`, `engine/sender_pool.py`, `engine/agent_outreach.py`, `engine/sms_gateway.py`, `engine/contract_state.py`, `engine/business_watchdogs.py`, `engine/send_lockdown.py`, and `tests/test_v833_release_audit.py`. It adds 288 lines and removes 14. The patch is based directly on the frozen candidate and does not touch the integration branch.

The patch:
- Re-runs unified outbound authorization after login and immediately before provider dispatch in the national, pooled, agent, and SMS paths.
- Keeps final authorization refusals out of mailbox failover, strikes, retries, and transport error accounting.
- Compares reinstatement clearance time with the latest durable withdrawal event time.
- Reports unreadable queue and approval ages as `unknown`, not healthy.
- Fails the seller-side lock closed when the deal ledger cannot be read and there is no warm contact cache.

## Test Evidence

### Focused regressions

- `logs/focused31-candidate.log`: **31 passed** on the frozen candidate.
- `logs/targeted-boundaries-candidate.log`: **17 passed**. Covered stale approvals, crash or quit after provider acceptance, ambiguous outcomes, dropped-line handling, draft suppression, cross-mailbox duplicate behavior, thread ownership, refill backoff and effectiveness, unknown inventory, and SMS handoff.
- `logs/hamilton-withdrawal-candidate.log`: **18 passed** (four v8.3.2 withdrawal regressions plus all of `tests/test_acquisition_controls.py`).
- `logs/production-marker-rollback-candidate.log`: **3 passed** for production-marker refusal, rollback restore, and rollback dry-run.
- `logs/runner-negotiation-candidate.log`: runner-hardening and auto-negotiator tests passed with one existing skip and no failures.
- `logs/patched-v833-tests.log`: **8 passed** for the new v8.3.3 patch regressions.
- `logs/concurrency-patched-20261222.log`: **4 passed** on the patch for concurrent claims and corruption, concurrent national queue operations with holds, many-thread SMS claims without overrun, and permanent silence/deduplication under concurrency.

### Full candidate suite

Command: `python -m pytest -q --disable-warnings` in the candidate copy. The suite collected **7,861 tests** and reported **43 failures** (`logs/candidate-full-20261222.log`).

All 43 are environmental, not candidate regressions:

- **36 failures** are the December 17, 2026 promotional AI-credit cutoff. The suite was run on December 22, 2026. The traceback states: `the promotional credit sprint ended 2026-12-17 6:30 PM ET: no further calls (AI_ALLOW_PURCHASED_BALANCE=1 opts in to the purchased balance)`.
  - Reproduced on the untouched baseline: the same 36 node IDs fail (`logs/baseline36-20261222.log`; set comparison was identical).
  - All 36 pass on the candidate with the test-only environment flag `AI_ALLOW_PURCHASED_BALANCE=1` (`logs/candidate36-purchased-balance-optin.log`, 36 progress marks, no FAILED lines). This flag was used only to separate the date cutoff from code behavior; it does not authorize paid API use.
  - Breakdown: 24 `test_ai_negotiator.py`, 4 `test_anthropic_client.py`, 1 `test_autonomous_brain.py`, 6 `test_mi_auto_underwrite.py`, 1 `test_v62c3_budget_auto_send.py`.
- **7 failures** were artifacts of running the candidate copy without `.git` metadata. The targeted tests passed after checking out `763b8ae` with Git present (`logs/git-context-candidate.log`, 7 passed): 3 `test_pipeline_health_audit.py`, 1 `test_pii_and_spread_guard.py`, 1 `test_telemetry.py`, 1 `test_v58_pof.py`, 1 `test_v62c_install_units.py`.

Per-test classification is in `reports/failure-classification.csv`.

A full baseline-suite run was attempted but stopped after the suite stalled on a pre-existing test; the targeted baseline run above is the direct comparison used for the 36 failures. The baseline single-test behavior is recorded in `logs/offmarket-baseline-standalone-timeout.log` (no completion output) versus `logs/offmarket-candidate-standalone.log` (passed).

### Full patched suite

The patched tree was run in a disposable clone that includes `.git` (`logs/patched-full-20261222.log`), using the same offline test-only environment as the candidate run. The run exited nonzero and emitted exactly 36 `FAILED` lines. Set comparison against the candidate's 43 failures showed the 36 are the identical December 17 promotional-credit node IDs, with no new failures; the seven failures absent from the patched run are precisely the Git-metadata artifacts that pass when `.git` is present. The log ends at the short-summary list without pytest's final tally line, so no pass count is claimed from this run; the exit status and exact failure set are the recorded evidence. Raw logs are retained unmodified.

### Safety audit

`python scripts/audit_safety.py` run against each checkout:
- Frozen candidate: 10 passed, 7 failed, verdict FAIL (`logs/audit-safety-20261222.log`).
- Patch `f190e8b`: 17 passed, 0 failed, verdict PASS (`logs/audit-safety-patched-20261222.log`).

### Scale and throughput

`scripts/audit_scale.py` passed on the frozen candidate (`logs/audit-scale-20261222.log`):
- 10,000 legacy deals gated offline.
- 100,000 inbound messages classified offline.
- 11 mailboxes across 72 simulated hours: 3,600 sends, all 11 mailboxes used, pool caps held at 100/day. The primary intentionally reached 200/day; this is documented primary-overflow behavior, not a pool-cap breach.

## Transport Coverage

The repository's static transport map is in `scripts/pipeline_health_audit.py`: `ENTRYPOINTS`, `TRANSPORTS`, `SELF_MAILS`, and `STANDALONE`. A separate source scan of `.send_message`, `sendmail`, `SMTP_SSL`, SMS provider endpoints, and Gmail send endpoints found no additional third-party provider path.

| Call path | Provider boundary | Final authorization | Evidence |
|---|---|---|---|
| `scripts/national_autopilot.py::send_smtp` | Gmail SMTP | Re-runs `authorize_email` after login before `send_message` | Candidate FAIL, patch PASS |
| `engine/sender_pool.py::smtp_send` | Pooled Gmail SMTP | Re-runs gate after login; refusal is not failed over | Candidate FAIL, patch PASS |
| `engine/agent_outreach.py::deliver` | Agent Gmail SMTP | Re-runs gate after login; refusal is not a mailbox strike or retry | New regression PASS |
| `engine/sms_gateway.py` primary, direct fallback, fallback after primary failure | Telnyx / Twilio HTTP | Rechecks SMS ledger suppression and re-runs `authorize_sms` before each provider call | Candidate fallback FAIL, patch PASS |
| `engine/firm_outbox.py::send_due` | No direct provider; queues to sender pool | Caller reaches pooled final gate | Static map plus full suite |
| `engine/gv_bridge.py::send_via_gmail` | No provider send; always refuses | Raises `VoiceSendRefused` | Source review |
| `engine/cloud_desk.py::_send_self`, `_send_self_files`; `scripts/autopilot_watchdog.py::send_self`; `engine/gmail_autopilot.py::test_connection` | SMTP to operator's own mailbox | Self-mail only; excluded from counterparty dispatch | Source review |
| `scripts/national_autopilot.py::cmd_test_mailboxes` | SMTP login only; no message | No send | Source review |
| `deploy/cloud_watchdog.py` | `smtplib` imported, no send call | No dispatch | Source scan |

The claim supported by this evidence is narrow: **no un-gated third-party provider dispatch was found in the repository code, and the three SMTP paths plus SMS primary/fallback enforce the final gate in offline tests.** This is not proof about a deployed binary or uncommitted production code.

Residual concurrency limit: a STOP written after the final authorization check and before the provider accepts the message remains a theoretical interval. The patch rechecks as late as the code can, immediately before `send_message` or the provider call, and the tests write STOP during login and before dispatch. No client-side check can make that interval zero; eliminating it would require provider-side atomic suppression, which this repository does not control.

## Runner, Watchdogs, and Recovery Behavior

- Hook registration: `runner_hooks_registered` PASS on both candidate and patch, reporting 28 hook modules, 30 scheduled hooks, and no registration issues.
- Negotiation hooks: runner-hardening and auto-negotiator tests passed with one existing skip.
- Watchdog invocation: the read-only diagnostic reported hooks `ok` with 28 modules and 30 scheduled hooks, while data health was `critical`/`unknown`; the code fix makes unreadable queue and approval ages explicit `unknown` findings instead of silent passes.
- Inventory refill: unknown inventory remained unknown and unhealthy; refill backoff, failure, effectiveness by new contact identity, and repeated empty successful measurements were covered by the targeted boundary suite.
- Responses and delivery: provider-confirmation timing, ambiguous provider outcomes, draft-not-sent suppression, and provider-versus-ledger discrepancies are covered by `tests/test_v832_review_regressions.py` and the targeted boundary suite. Gmail drafts never answer; `SENT+FAILED` and `DELIVERED+FAILED` remain ambiguous.

## Hamilton and Cavalier

**Hamilton:** Repository behavior passes. The synthetic Hamilton check reports `withdrawn / refund pending; unsupported acceptance labels removed`; four withdrawal regressions and the full acquisition-controls file pass. The audit reproduces the December 20, 2026 cancellation/refund instruction as the controlling repository fact and does not invent a newer status. Production records were not read or modified; whether the actual refund is in flight cannot be established from repository evidence.

**Cavalier:** No committed Cavalier deal exists. The only repository reference is a comment in `engine/offer_letter.py` describing a December 17 written LOI that restated an already-sent number. The synthetic audit check confirms conversational text creates no acceptance when no offer exists and no funding evidence is present. This proves the generic guard, not the production status of any Cavalier property.

## CI Finding

CI did **not** execute on the frozen commit. `.github/workflows/ci.yml` is manual-only (`workflow_dispatch`) following commit `27579e9`, whose message records GitHub billing failure. A read-only GitHub API query for `head_sha=763b8ae...` returned `{"total_count":0,"workflow_runs":[]}` (`reports/ci-runs-763b8ae.json`). PR #57 is open, non-draft, mergeable, and frozen at `763b8ae` (`reports/pr57-state.json`).

`reports/ci-offline-proposal.yml` is an **isolated proposal only**, not committed or enabled. It uses read-only permissions, no repository or production secrets, no deployment step, synthetic fixtures, and a test-only `AI_ALLOW_PURCHASED_BALANCE=1` to stop the date cutoff from masking unrelated assertions. GitHub Actions billing must be restored by an owner before it can run.

## Static Review

- `pyflakes` reported 84 findings on both candidate and patch, with no new warning category introduced by the patch (`logs/pyflakes-candidate.txt`, `logs/pyflakes-patched.txt`). The diff is line shifts and the existing `sender_pool.py` closure false positive for `exc`. A re-run after the seller-ledger change produced the identical 84 findings (`logs/pyflakes-patched-final.txt`), with no finding in `engine/send_lockdown.py`.
- A source scan found 119 broad `except Exception` handlers whose body is `pass`, `continue`, or `return None` in production modules. High-risk dispatch, watchdog, supply, and post-send bookkeeping handlers were inspected. Most either log, preserve last-known state, or intentionally avoid crashing the runner.
- The seventh defect above came from this review: `engine/send_lockdown.py::seller_contacts` caught an unreadable deal ledger and returned an empty set on a cold cache, so `is_seller_side` returned false. The patch adds a degraded marker and makes the e-mail and SMS locks refuse when the seller-side ledger is unreadable.
- Residual limitation: the patch does not convert every broad handler into a typed failure. Several recovery paths still deliberately log and continue after a provider has accepted a message; that is necessary to avoid re-sending, but it means health claims depend on the recorded ledger and provider evidence, not on the absence of exceptions.

## Production Evidence Boundary

A read-only production diagnostic (`logs/production-diagnostic.json`) reported `status: critical`: provider sends, fresh leads, unanswered count, and digest state were `unknown` because the underlying stores were unreadable; one approval was **302.3 hours** old; supply was `unknown`, not healthy; delivery evidence was uncollected. Hooks were `ok`, and the gate denied withdrawn marketing. This is a diagnostic snapshot only. It does not establish production correctness, and no production state was changed.

## Deployment Handoff (Not Executed)

Deployment remains owned by Antigravity. If the patch is authorized for production, the minimum sequence is:

1. Back up the current production release SHA, state directory, database, and configuration; record the backup location and restore test.
2. Apply `f190e8b` (or its equivalent reviewed merge) to the release branch; do not deploy `763b8ae` unchanged.
3. Run the offline safety audit, focused regressions, and full suite in a disposable copy with provider networking disabled.
4. Verify the production read-only diagnostic changes from `unknown` to known values before enabling automated dispatch.
5. Roll back by restoring the backed-up release and state, or reverting the patch commit. The rollback target must be the last known-good production release, **not** the defective `763b8ae` candidate.

No step above was executed in this audit.

## Evidence Index

| Path | Contents |
|---|---|
| `logs/audit-safety-20261222.log` | Candidate 17-check safety audit: 10 pass, 7 fail |
| `logs/audit-safety-patched-20261222.log` | Patch safety audit: 17 pass, 0 fail |
| `logs/focused31-candidate.log` | 31 focused regressions pass |
| `logs/candidate-full-20261222.log` | Full candidate suite, 43 failures |
| `logs/baseline36-20261222.log` | 36 candidate failures reproduced on baseline |
| `reports/baseline-candidate-36-comparison.txt` | IDENTICAL set comparison for the 36 failures |
| `logs/candidate36-purchased-balance-optin.log` | 36 failures pass with test-only balance opt-in |
| `logs/git-context-candidate.log` | 7 missing-Git artifacts pass with `.git` present |
| `logs/targeted-boundaries-candidate.log` | 17 boundary/refill/reconciliation tests pass |
| `logs/hamilton-withdrawal-candidate.log` | 18 Hamilton and acquisition-control tests pass |
| `logs/runner-negotiation-candidate.log` | Runner and negotiation tests pass with one skip |
| `logs/production-marker-rollback-candidate.log` | 3 marker/rollback tests pass |
| `logs/audit-scale-20261222.log` | 10k deals, 100k inbound, 11 mailboxes/72h pass |
| `logs/patched-v833-tests.log` | 8 new patch regressions pass |
| `logs/patched-full-20261222.log` | Full patched suite: 36 known date-sensitive failures, no new failures |
| `logs/concurrency-patched-20261222.log` | 4 concurrency and permanent-deduplication tests pass |
| `logs/pyflakes-patched-final.txt` | Pyflakes after seller-ledger change: same 84 findings |
| `logs/seller-ledger-cold-cache-candidate.log` | Candidate cold-cache seller lock returns no block |
| `logs/seller-ledger-cold-cache-patched.log` | Patch refuses e-mail and SMS when the seller ledger is unreadable |
| `reports/failure-classification.csv` | Per-test classification of all 43 candidate failures |
| `reports/ci-runs-763b8ae.json` | GitHub Actions query: zero runs |
| `reports/ci-offline-proposal.yml` | Isolated CI proposal, not enabled |
| `reports/patch-f190e8b.patch` | Reviewable patch |

## Reproduction

The audit scripts are `scripts/audit_safety.py` and `scripts/audit_scale.py`; both are offline and synthetic. From an audited checkout, with the audit root available, the recorded runs can be repeated as follows:

```bash
# Safety audit against the checkout in the current directory
python <audit-root>/scripts/audit_safety.py

# Scale audit: 10k deals, 100k inbound, 11 mailboxes / 72 simulated hours
python <audit-root>/scripts/audit_scale.py

# Full suite (candidate or patch); test-only date cutoff opt-in separates the promotion from code behavior
AI_ALLOW_PURCHASED_BALANCE=1 python -m pytest -q --disable-warnings

# New patch regressions and explicit concurrency checks
AI_ALLOW_PURCHASED_BALANCE=1 python -m pytest -q --disable-warnings tests/test_v833_release_audit.py
AI_ALLOW_PURCHASED_BALANCE=1 python -m pytest -q --disable-warnings \
  tests/test_acquisition_controls.py::Controls::test_concurrent_claims_and_corruption \
  tests/test_national_autopilot.py::test_concurrent_queue_ops_and_holds_lose_nothing \
  tests/test_v58_sms_worker_sqlite.py::test_concurrent_claims_from_many_threads_never_raise_and_never_overrun \
  tests/test_deal_autonomy.py::test_silence_and_permanent_deduplication

# Static findings
find engine scripts -name '*.py' -print0 | xargs -0 python -m pyflakes
```

All commands require the repository's test isolation fixtures, which block non-loopback network access and redirect state to scratch paths. No command above deploys, merges, or contacts a provider.
