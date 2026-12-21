# v8.3.0 Production Deployment Guide

This guide is written but **not executed**. Nothing in this candidate was merged, installed, restarted, sent, spent or deployed. Live validation is outstanding. Run every step only inside the existing production authorization, and do not enable the optional inbound timer without a separate decision.

Placeholders: `REPO=/home/<user>/realestateauto` (the existing deployment path), `STATE=<the configured state directory>` (`NATIONAL_AUTOPILOT_STATE_DIR`, else `DESK_STATE_DIR`, else `$REPO/state`), `RELEASE_COMMIT=<the merge commit of this candidate>`, `PREV_COMMIT=09d7f6092447c2a17e985ca170a0a498fdc329d7` (v8.2.18 production baseline).

## 1. Preflight

1. Confirm the repository is clean and on the intended commit:
   - `cd "$REPO" && git fetch origin && git status --short && git log -1 --oneline`
   - The deployment commit must be the reviewed/merged release commit, not an unreviewed branch tip.
2. Confirm the candidate test result and record the exact command used. The release evidence is in `docs/v8.3.0/test-comparison.md`; rerun the full suite in a disposable copy if anything differs.
3. Confirm Python and dependencies: `"$REPO/.venv/bin/python" -V`; `"$REPO/.venv/bin/pip" check`.
4. Confirm secrets are present without printing them: `.env` exists, is owned by the service user and is not group/world-readable. Do not `cat` it. Do not print any credential.
5. Confirm host role guards are correct: `data/CLOUD_ACTIVE` present and `data/MAC_ACTIVE` absent on the VM; the reverse on the Mac.
6. Confirm no operator-only or human-only hold was removed and no deal evidence was invented for the deployment. Legacy deals with no evidence will report as held after the release; that is expected.

## 2. Backup and verification

1. Stop the writers for the maintenance window or accept a short snapshot race; do not copy a live SQLite database without its WAL. Prefer a filesystem snapshot. For a file-level backup with services stopped:
   - `sudo systemctl stop wholesale-autopilot.service autonomous-sms.service wholesale-watchdog.timer`
2. Copy the entire state directory, `.env` and the installed unit files to a backup location outside the repo, preserving ownership and mode:
   - `sudo tar -C "$(dirname "$STATE")" -cpf /var/backups/realestateauto-state-$(date +%Y%m%dT%H%M%S).tar "$(basename "$STATE")"`
   - `sudo tar -C "$REPO" -cpf /var/backups/realestateauto-env-$(date +%Y%m%dT%H%M%S).tar .env`
   - `sudo tar -C /etc/systemd/system -cpf /var/backups/realestateauto-units-$(date +%Y%m%dT%H%M%S).tar wholesale-*.service wholesale-*.timer`
3. Verify the backup before changing code:
   - `sudo tar -tf <backup>.tar >/dev/null` for each archive.
   - Restore the state archive into a throwaway directory and confirm `deals_ledger.json` parses as JSON and the file count matches the source. Do not restore over production to test.
   - For SQLite files, run `PRAGMA integrity_check` on the restored copy with the application stopped.
4. Record the backup paths and verification output in the deployment log. A backup that was not read back is not verified.

## 3. Deploy the release

1. Fetch and check out the reviewed release commit in the existing deployment path, or deploy a versioned release directory and switch the service `WorkingDirectory`/`ExecStart` only after the canary. Do not edit production files in place.
   - `cd "$REPO" && git fetch origin && git checkout --detach "$RELEASE_COMMIT"`
2. Reinstall dependencies only if `requirements.txt` changed: `"$REPO/.venv/bin/pip" install -r requirements.txt`. Record the resolved versions.
3. This release adds no database schema migration. State files are backward compatible additions (`marketing_review`, offer evidence fields, recorder attribution fields). Do not hand-edit production JSON. If a migration is later added, it must be versioned and run with a backup verified first.
4. Render and verify the optional unit without installing: `bash deploy/install_units.sh --dry-run wholesale-inbound.service wholesale-inbound.timer`. Read the diff. Do not install yet.
5. Start the existing daemon in shadow mode:
   - Keep `mail_hub --auto-mode shadow_approval` (the default) and `--auto-qual off`; do not turn on live autonomous sending for this canary.
   - `sudo systemctl start wholesale-autopilot.service`
   - Confirm ownership: `sudo systemctl status wholesale-autopilot.service --no-pager` and the application log's ownership line. Only one owner may run.
6. Do not enable `wholesale-inbound.timer` in the first canary. The main loop's poll remains the live inbound path. The timer is a separate latency optimization.

## 4. Health checks and canary observation

1. Run the read-only health diagnostic against the deployed state:
   - `"$REPO/.venv/bin/python" scripts/release_health.py --json`
   - `unknown` or `attention` is not success; read the reasons. `deals: null` means the ledger was unreadable/missing, never zero.
2. Watch the first full cycle. Expected evidence: process alive, no traceback, ownership stable, no duplicate owner, queue drains not erroring, SMTP sends only through the existing gates, no seller-side automated message, no primary-mailbox automated external send.
3. Canary checks, read-only:
   - `journalctl -u wholesale-autopilot.service --since "-30 min" --no-pager | tail -200`
   - Confirm no `Traceback`, no `send_lockdown` refusal spike caused by the release, and no unexpected outbound burst.
   - Spot-check the approval queue: new replies must be queued, not silently sent; declines and transaction terms must be operator-only.
   - Spot-check a held legacy deal: it must report a specific hold reason (for example `missing_deal_review`), not a generic failure. Do not "fix" it by weakening a gate; record evidence through `scripts/record_deal_evidence.py` only with a real reviewer and real sources.
4. Do not spend money, change account permissions, release live outbound messages or merge anything as part of this guide without separate authorization.

## 5. Optional inbound timer canary (separate authorization)

Only after the main-loop canary is stable and after accepting that `mail_hub --auto-run` can send approved/auto-qualified replies:

1. Install and verify only the two inbound units: `bash deploy/install_units.sh wholesale-inbound.service wholesale-inbound.timer`; then `systemctl cat wholesale-inbound.service wholesale-inbound.timer`.
2. Confirm `OnUnitInactiveSec=45s` and `Type=oneshot`, and that the `auto_negotiator` lock is working. Check for overlapping `mail_hub --auto-run` processes before enabling.
3. Start the timer and observe: `sudo systemctl start wholesale-inbound.timer`; `systemctl list-timers wholesale-inbound.timer --no-pager`.
4. Measure real detection and response times from logs and Sent/approval timestamps. Record p50, p90, p95, p99 and max; do not claim the latency targets from the synthetic benchmark. If duplicates, lock waits or overlapping sends appear, stop the timer immediately:
   - `sudo systemctl stop wholesale-inbound.timer`
5. The timer is not required for the release to be correct; it is required only to approach the real-time targets. Leaving it off is a safe, supported state.

## 6. Rollback

Rollback is a code and unit rollback; state is additive, so do not delete evidence fields.

1. Stop the services and the optional timer:
   - `sudo systemctl stop wholesale-inbound.timer wholesale-autopilot.service autonomous-sms.service`
2. Restore the previous code:
   - `cd "$REPO" && git checkout --detach "$PREV_COMMIT"`
3. Restore the unit files only if they were changed, from the verified unit backup, then `sudo systemctl daemon-reload`.
4. Restore state only if the new release corrupted it. Prefer leaving the additive state in place; if a restore is required, stop all writers, verify the backup again, restore the whole state directory, and preserve the failed state for forensics.
5. Start the previous services, run the previous health checks, and confirm one owner, no traceback, and the approval queue intact.
6. Record what was rolled back and why. Do not re-enable the inbound timer during a rollback.

## 7. Service ownership and duplicate prevention

- `wholesale-autopilot.service` is the single cycle owner. `mail_hub --auto-run` takes the `auto_negotiator` lock; a second pass waits or exits. The inbound unit is `Type=oneshot`, so systemd will not start a second copy of that unit while it runs.
- Do not install a second copy of the same timer under a different name. Do not run `mail_hub --auto-run` from cron, a shell loop and systemd at the same time.
- Before enabling any new timer, list what is installed: `systemctl list-timers --all --no-pager | grep -i -E 'wholesale|inbound|autopilot'`.
- If ownership is unclear, stop the extra process rather than letting two owners run.

## 8. Post-deployment verification

1. Re-run `scripts/release_health.py --json`; investigate every `unknown`/`attention`.
2. Confirm the approval queue has no duplicate items for the same message id and no sent reply to a suppressed or seller-side contact.
3. Confirm a courtesy acknowledgment was not counted as an unanswered opportunity and a Gmail draft was not treated as sent.
4. Confirm no held record was auto-promoted and no imported record became eligible on an import timestamp alone.
5. Record the deployment commit, backup paths, health output, canary window and any rollback decision. Only after these checks may the release be described as deployed; this candidate makes no such claim.
