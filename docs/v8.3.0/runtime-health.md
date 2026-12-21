# Runtime Health Diagnostic

`scripts/release_health.py` is a read-only snapshot. It never writes state, never contacts a mailbox, never calls a model and never changes a service.

## Commands

```bash
python scripts/release_health.py                 # human-readable
python scripts/release_health.py --json          # machine-readable
python scripts/release_health.py --service wholesale-autopilot.service --service autonomous-sms.service
```

Exit codes: `0` = no problem found; `1` = attention needed (for example a unit is inactive/failed); `2` = the snapshot is incomplete/unknown (for example no `systemctl`, or the ledger is missing).

## What it checks

- State directory presence and readability.
- Deal ledger presence, parseability and shape.
- Configured systemd services and timers via `systemctl is-active` (defaults: `wholesale-autopilot.service`, `autonomous-sms.service`, `wholesale-watchdog.timer`, `wholesale-inbound.timer`).
- Deal counts from the ledger.
- Marketing hold counts grouped by the exact `deal_controls.marketing_hold` reason, plus a count of records whose gate could not be evaluated.

## Unknown is not zero

- A missing ledger reports `deals: null` and `marketing_held: null`, not `0`.
- A missing `systemctl` reports each unit as `unknown`, not healthy.
- A gate exception increments `gate_errors` and adds an `unknown` check; it is never counted as a pass.
- A stale ledger file is flagged with `stale: true` after six hours; this is informational, not proof of a stopped daemon.

## Reading a snapshot

1. Fix `attention` before `unknown`; a failed service is actionable even if another check is unreadable.
2. A high `marketing_held` count is not automatically a defect. Read the reasons. `missing_deal_review`, `no_active_contract` and `review_evidence_expired` are expected for legacy or unreviewed records; they are the fail-closed state.
3. Do not clear a hold by editing JSON or weakening a gate. Record real evidence with `scripts/record_deal_evidence.py` and a named reviewer.
4. `gate_errors` above zero is a code/data defect until explained. Capture the deal id and the traceback from the application log.

## Limits

- The snapshot does not prove mail flow, send-gate correctness or latency. Those require the deployment canary and live timestamps.
- It does not read secrets and does not validate provider credentials.
- It is a point-in-time read; a healthy snapshot at 09:00 does not prove the next cycle is healthy.
