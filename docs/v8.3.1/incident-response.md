# v8.3.1: December 21, 2026 production incident response

This document covers repository changes only. Nothing here was deployed, restarted, merged, sent or spent. The production facts below are the confirmed incident report supplied by the operator; they are not re-measured by this document.

## What changed

| Incident | Repository change | Regression evidence |
|---|---|---|
| Hamilton shown `UNDER_CONTRACT` / `buyer_confirmed` after cancellation, zero secured buyer | `engine/contract_state.py` reconciles the withdrawal block into stage `DEAD`, status `withdrawn_refund_pending`, clears unsupported acceptance/hunt/buyer labels and preserves any real contract URL for the refund. Wired into `buyer_targets.mark_hunt` and the `money_safety` hooks. | `tests/test_v831_incidents.py` contract-state tests |
| Cross-channel replies counted as unanswered | `engine/response_reconciliation.py` recognises a later provider-confirmed SENT/DELIVERED reply on another channel; `engine/unanswered.py` now checks deal actions and Telnyx history before listing an e-mail. | `tests/test_v831_incidents.py` cross-channel tests |
| Gmail draft / scheduled / failed / ambiguous conflated with a send | `engine/delivery_evidence.py` normalises every transport into SENT, DRAFT, SCHEDULED, DELIVERED, FAILED or AMBIGUOUS. A manual reply is reconciled before automated dispatch. | `tests/test_v831_incidents.py` delivery-evidence tests |
| Zero fresh never-contacted leads despite capacity and a 1,200 reserve | `engine/supply_continuity.py` measures the real queue, counts only records with a usable recipient and no contact, and calls the existing authorized refill path when below the low-water mark. New business/overnight hooks replace the four-hour supply gap. | `tests/test_v831_incidents.py` inventory/refill tests |
| One source failure can starve supply | `engine/supply_continuity.py` orders healthy sources first, cools an open circuit and fails over without raising; a cooled source becomes eligible again. | `tests/test_v831_incidents.py` failover tests |
| Missing hourly digests / zero provider-confirmed SMS / aged approvals | `engine/business_watchdogs.py` measures provider-confirmed sends, fresh leads, unanswered count, queue age, approval age, digest heartbeat and shadow-mode blockage. Unknown evidence is reported as unknown, never healthy. | `tests/test_v831_incidents.py` watchdog tests |
| Read-before-processing messages missed after a mailbox UIDVALIDITY change | `scripts/national_autopilot.py` now recovers the bounded three-day window instead of resetting the cursor past every waiting reply. | `tests/test_national_autopilot.py::test_a_uidvalidity_change_recovers_the_bounded_window_instead_of_skipping_it` |

## Executed test evidence

All tests ran locally against synthetic fixtures with outbound network disabled by the existing test configuration. No production state, mailbox, phone number or provider was touched.

```text
$ python -m pytest tests -q
... 39 failed ... (exit 1)
```

- Collected: 7,830 tests.
- Candidate failures: 39. The exact set is byte-identical to the v8.3.0 candidate set recorded in `docs/v8.3.0/test-comparison.md`.
- New failures introduced by this supplement: 0.
- Baseline comparison: the pristine `origin/claude/project-thread-gqyfg2` set has the same 39 plus `tests/test_v70e_negotiation_buyer_priority.py::test_the_orchestrator_runs_priority_then_a_lower_sourcing_round_hourly`, which this candidate fixes.
- The 39 are pre-existing environment failures: expired promotional Anthropic credit, missing optional `dnspython`, isolated network, and date-sensitive fixtures. They are not caused by this change and were not weakened, skipped or deleted.

Focused regression evidence:

```text
$ python -m pytest tests/test_v831_incidents.py -q
22 passed

$ python -m pytest tests/test_v62_unanswered.py -q
8 passed

$ python -m pytest tests/test_national_autopilot.py -q
...
$ python -m pytest tests/test_national_scaling.py tests/test_v831_incidents.py -q
56 passed
```

The combined focused run passed 569 tests with one failure, `test_recipient_local_window_keeps_sunday_closed`. That failure reproduces on the pristine baseline when `tests/test_national_autopilot.py` runs earlier in the same pytest session, and it passes in isolation on both trees. It is a pre-existing test-order interaction, not a regression from this change.

## Diagnosis notes from the repository

1. `wholesale-freshness-1221.service` does not exist in this repository. It is a production-only unit or an ad hoc file. Treat it as external: inspect it read-only, do not assume the repository can repair or own it. The repository fix is the measured supply controller above, which does not depend on that unit.
2. `deploy/systemd/wholesale-operator-digest.timer` runs every two hours (`08,10,12,14,16,18,20` America/New_York), not hourly. It runs `scripts/operator_digest.py`, which is telemetry, not `engine/desk_digest.py`. The hourly `[DESK-DIGEST]` is a runner hook. `desk_digest` only mails when inbound exists, by design and by existing test. The watchdog now reports a stale digest heartbeat; it does not invent an empty digest mail.
3. The reply engine was in `shadow_approval` and the LLM in `shadow`, with nine approvals pending and seven older than four hours. This is an approval-capacity and observation failure, not a transport failure. The changes do not auto-approve, auto-send or bypass approval. The watchdog escalates aged approvals and shadow blockage.
4. Telnyx outbound SMS was zero in 24 hours. The watchdog reads the outbox for provider-accepted/sent/delivered status; queued is not counted. A zero result with pending approvals is reported as an outcome failure, not a healthy worker.
5. Hamilton marketing actions were held by `engine/deal_controls` (correct) while dashboards still read stale contract labels (incorrect). The reconciliation fixes the labels; it does not release the marketing hold and does not create a contract or buyer.
6. Repeated questions and unsupported buyer claims already have dedicated controls in `engine/conversation_quality.py` and `engine/deal_controls.text_hold`. No assertion was weakened in this change. The new evidence model ensures a draft is not mistaken for an answer, which was one route to duplicate follow-up questions.

## Read-only VM diagnostic bundle

Run these on the production VM as the service user or with read-only sudo. They do not mutate state, restart anything, send anything or print secrets. Replace `REPO` and `SERVICE_USER` as appropriate.

```bash
REPO=/home/$SERVICE_USER/realestateauto
cd "$REPO" || exit 1

# 1. Units and timers, read-only. Note that wholesale-freshness-1221.service is not repository-managed.
systemctl status wholesale-autopilot.service autonomous-sms.service cloudflared.service --no-pager
systemctl status wholesale-freshness-1221.service --no-pager || true
systemctl list-timers --all --no-pager | grep -i -E 'wholesale|inbound|autopilot|fresh' || true
systemctl cat wholesale-freshness-1221.service 2>/dev/null || true

# 2. Recent failures and restarts, no full environment output.
journalctl -u wholesale-autopilot.service --since "-6 hours" --no-pager | grep -E 'Traceback|ERROR|CRITICAL|GAVE UP|SUPPLY-WATCH|BUSINESS-WATCH' | tail -200
journalctl -u wholesale-freshness-1221.service --since "-6 hours" --no-pager | tail -200 || true
journalctl -u autonomous-sms.service --since "-6 hours" --no-pager | tail -200

# 3. Repository health report (read-only; missing/unreadable data must show unknown, never zero).
.venv/bin/python scripts/release_health.py --json

# 4. Outcome snapshot without sending: inventory, approvals, digest heartbeat, SMS outbox.
.venv/bin/python - <<'PY'
import json
from engine import business_watchdogs as bw
print(json.dumps(bw.collect(), indent=1, default=str))
print(json.dumps(bw.evaluate(bw.collect()), indent=1, default=str))
PY

# 5. Supply inventory without refilling (read-only).
.venv/bin/python - <<'PY'
import json
from engine import supply_continuity as sc
print(json.dumps(sc.inventory(), indent=1, default=str))
PY

# 6. Queues, counts only. Do not print message bodies or contact details into a ticket.
.venv/bin/python - <<'PY'
import json
from pathlib import Path
from engine import auto_negotiator as an
items = an.load_approvals().get("items") or []
pending = [i for i in items if i.get("status") == "pending"]
print({"approvals_total": len(items), "pending": len(pending),
       "oldest_created": min((i.get("created") for i in pending if i.get("created")), default=None)})
print({"sms_queue_exists": Path("state/sms_copy_paste_queue.json").exists()})
PY
```

## Exact deployment commands

These commands are for the existing production authorization only. They are written, not executed. The new behavior is inside `wholesale-autopilot.service` hooks; there is no new repository-managed unit to install. Follow `docs/v8.3.0/deployment-guide.md` for backup and canary discipline.

```bash
REPO=/home/$SERVICE_USER/realestateauto
RELEASE_COMMIT=<reviewed merge commit containing this change>
PREV_COMMIT=09d7f6092447c2a17e985ca170a0a498fdc329d7

cd "$REPO" || exit 1
git fetch origin
git status --short
git log -1 --oneline
git checkout --detach "$RELEASE_COMMIT"
.venv/bin/pip check
.venv/bin/python -m compileall -q engine scripts
.venv/bin/python scripts/release_health.py --json

# The daemon must be restarted to load the new hook modules. Do not enable live outreach as part of this step.
sudo systemctl restart wholesale-autopilot.service
sudo systemctl status wholesale-autopilot.service --no-pager
journalctl -u wholesale-autopilot.service --since "-10 min" --no-pager | tail -200
```

Health checks after restart:

```bash
cd "$REPO"
journalctl -u wholesale-autopilot.service --since "-30 min" --no-pager | grep -E 'Traceback|SUPPLY-WATCH|BUSINESS-WATCH|GAVE UP' | tail -100
.venv/bin/python - <<'PY'
import json
from engine import business_watchdogs as bw
print(json.dumps(bw.collect(), indent=1, default=str))
PY
```

Expected: no traceback; `SUPPLY-WATCH` only when inventory is genuinely short; `BUSINESS-WATCH` names the measured outcome and evidence; no new send is caused by the watchdog itself. The first `supply_continuity` run may call the existing authorized refill path if the measured queue is below 25% of 1,200. That path enforces the existing provider budgets, suppression, consent and queue locks.

## Rollback

```bash
REPO=/home/$SERVICE_USER/realestateauto
PREV_COMMIT=09d7f6092447c2a17e985ca170a0a498fdc329d7

cd "$REPO" || exit 1
sudo systemctl stop wholesale-autopilot.service
git checkout --detach "$PREV_COMMIT"
sudo systemctl daemon-reload
sudo systemctl start wholesale-autopilot.service
sudo systemctl status wholesale-autopilot.service --no-pager
journalctl -u wholesale-autopilot.service --since "-10 min" --no-pager | tail -200
```

The new state is additive (`state_reconciliation`, `supply_continuity.json`, `business_watchdogs.json`). Do not delete it during a rollback; preserve it for forensics. Do not restore state unless the release corrupted it and a verified backup exists.

## Remaining blockers and evidence boundary

1. No production deployment, restart, live validation, send, spend, merge or permission change was performed. The repository candidate has not been validated against the production VM.
2. `wholesale-freshness-1221.service` is not in the repository; its unit file and logs must be captured read-only before anyone changes it. The repository cannot claim to have fixed a unit it does not own.
3. Nine pending approvals, seven older than four hours, require operator decisions. This change deliberately does not auto-approve them.
4. Telnyx inactivity cannot be confirmed as a code defect from the repository alone. The watchdog now measures provider-confirmed sends; the provider account, carrier status and credentials must be checked on the VM without printing secrets.
5. The lack of fresh leads has multiple possible causes (source credentials, provider budget exhaustion, refill lock, queue shape, or the external freshness unit). The new controller measures and fails over, but production evidence is still required to prove which cause was active.
6. Full-suite results for this supplement are recorded in the handoff message. Pre-existing baseline failures caused by expired promotional Anthropic credit, missing optional dependencies and network isolation are not fixed by this change and must not be reported as new regressions.
