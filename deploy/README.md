# 24/7 cloud sender on a free Google Cloud VM

Goal: the standalone sender (`scripts/national_autopilot.py --daemon`, with its reply poller, `mail_hub.py` reply engine, sniper and the
autonomous brain) keeps running when the MacBook is closed. Target: one Google Cloud `e2-micro` VM, Ubuntu 24.04, 30 GB standard disk.

What is in this folder:

| File | Runs on | What it does |
|---|---|---|
| `gcp_e2_micro_setup.sh` | the VM | installs everything, idempotent; `--check` verifies only |
| `systemd/wholesale-autopilot.service` | the VM | the sender, `Restart=always`, journal + `logs/national_autopilot.log` |
| `systemd/wholesale-watchdog.{service,timer}` + `cloud_watchdog.py` | the VM | every 10 min: is it alive, polling, disk / RAM ok, Gmail reachable; mails only you |
| `systemd/wholesale-brain.{service,timer}` | the VM | `autonomous_brain.py --tick` every 15 min |
| `sync_to_cloud.sh` | the Mac | moves the state to the VM in the one safe order, `--rollback` brings it back |
| `apps_script_fallback.gs` | Google Apps Script | zero-card fallback: reply alerts + optional drafts only, no sending |
| `requirements-cloud.txt`, `requirements-sniper.txt` | the VM | the only Python packages needed (4; the sniper's `homeharvest` is optional) |

## Honest caveats (read first)

- **A card is still required.** Google's "Always Free" e2-micro needs a billing account with a verified card. If that cannot be done this
  weekend, use `apps_script_fallback.gs` (see the last section): it keeps you informed, it does not send e-mail for you.
- **Free-tier terms: check on the GCP page** ("Free cloud features" / Compute Engine pricing). As far as I know: one non-preemptible `e2-micro`
  per month, only in `us-west1`, `us-central1` or `us-east1`, 30 GB-months of standard persistent disk, a small monthly network allowance.
  I could not verify any of this from here, and Google changes it. A different machine type, region, disk type or a second VM can cost money.
- **1 GB of RAM is tight.** The setup script adds a 2 GB swapfile (`vm.swappiness=10`) and installs pip packages with `--no-cache-dir`. Do not skip
  the swapfile. The sender service is capped at 700 MB (`MemoryMax`); the watchdog mails you when RAM + swap runs low.
- **Outbound mail ports are not assumed.** Google Cloud blocks outbound port 25; 465 / 587 / 993 are expected to work but are not guaranteed.
  The setup script does a TLS handshake (no login, nothing sent) to `imap.gmail.com:993`, `smtp.gmail.com:465` and `:587` and prints PASS / FAIL for
  each. If 993 or 465/587 fail, stop and do not move the sender.
- **The Mac and the VM must never both run the sender.** Two senders mean the same agent gets two e-mails. `sync_to_cloud.sh` stops the Mac first,
  waits until its processes are gone, and writes `data/CLOUD_ACTIVE`; the VM units refuse to start while `data/MAC_ACTIVE` exists.
- **Google may treat a datacenter IP differently from your home IP** when it sees SMTP logins from a new place (a security prompt or a temporary
  block on the app password). Watch the first morning; the watchdog mails you if Gmail cannot be reached, but a sign-in refusal shows up in the
  sender's own log (`journalctl -u wholesale-autopilot`).
- The VM keeps your `.env` (Gmail app passwords, API key). Anyone with ssh to the VM has them. Use a key (not a password), keep the firewall closed.

## One-time Google Cloud setup (click by click)

Screens move around; if a label differs, use the nearest one and "check on the GCP page".

1. Go to `https://console.cloud.google.com`, sign in with a Google account you control.
2. Top bar project picker -> **New project** -> name it `wholesale-sender` -> **Create** -> select it.
3. Menu (three lines) -> **Billing** -> link or create a billing account and add the card (verification only; stay inside the free tier).
4. Menu -> **APIs & Services** -> **Library** -> search "Compute Engine API" -> **Enable** (wait about a minute).
5. Make an ssh key on the Mac (once): `ssh-keygen -t ed25519 -f ~/.ssh/wholesale_gcp -C operator` (press Enter for no passphrase, or set one).
   Copy the public key: `cat ~/.ssh/wholesale_gcp.pub`.
6. Menu -> **Compute Engine** -> **VM instances** -> **Create instance**:
   - Name: `wholesale-sender`
   - Region: **us-east1** (any zone, for example us-east1-b). Eligible free regions: us-east1, us-west1, us-central1 (check on the GCP page).
   - Machine configuration: **General purpose** -> series **E2** -> machine type **e2-micro** (2 vCPU shared, 1 GB).
   - Boot disk -> **Change**: Operating system **Ubuntu**, version **Ubuntu 24.04 LTS** (x86/64), Boot disk type **Standard persistent disk**,
     Size **30** GB -> **Select**.
   - Firewall: leave **Allow HTTP traffic** and **Allow HTTPS traffic** UNCHECKED. No inbound port is needed (ssh on 22 is already allowed by the default network).
   - Expand **Advanced options** -> **Security** -> **Manage access** -> **Add manually generated SSH key** -> **Add item** -> paste the public key
     line. The login name is the key's comment (`operator`). Alternatively add the key later under Compute Engine -> **Metadata** -> **SSH Keys**.
   - **Create.** Copy the **External IP** from the VM list.
7. Test from the Mac: `ssh -i ~/.ssh/wholesale_gcp operator@EXTERNAL_IP` (answer `yes` to the host-key question). Log out again with `exit`.
8. The default network has no inbound rule for the sender; do not open anything. The Anthropic API, Gmail and DNS are all outbound.

## Sunday-night checklist (in this order)

0. **On the Mac, make sure `deploy/` is on GitHub** (commit and push this folder; ask Claude to do it). The setup script clones the repository.
   If you cannot push, copy the code instead (from the repo folder on the Mac, after the VM exists and step 2 works):
   ```
   ssh -i ~/.ssh/wholesale_gcp operator@EXTERNAL_IP 'mkdir -p ~/realestateauto'
   git ls-files -z --cached --others --exclude-standard | rsync -a --from0 --files-from=- -e "ssh -i ~/.ssh/wholesale_gcp" ./ operator@EXTERNAL_IP:realestateauto/
   ```
   and in step 3 skip the `git clone`: the setup script sees code that is not a git checkout, warns, and carries on.
1. **Create the VM** (section above).
2. **ssh in:** `ssh -i ~/.ssh/wholesale_gcp operator@EXTERNAL_IP`
3. **Run the setup script on the VM:**
   ```
   sudo apt-get update && sudo apt-get install -y git
   git clone https://github.com/MaharshKhatri/realestateauto.git ~/realestateauto
   cd ~/realestateauto && deploy/gcp_e2_micro_setup.sh
   ```
   Add `--with-sniper` if the daily sniper is on (it needs `homeharvest`, about 150 MB); the script warns when `sniper_control.json` says daily=true and
   the package is missing. Read the PASS / FAIL lines. All three Gmail lines must PASS (a 587 failure alone is tolerable). It ends with
   `RESULT: all checks passed`. Re-run it any time; `deploy/gcp_e2_micro_setup.sh --check` changes nothing. At this point the units are enabled but
   **not running** (no `data/CLOUD_ACTIVE` yet, no state): that is intended.
4. **On the Mac, move the state:**
   ```
   cd ~/realestateauto
   deploy/sync_to_cloud.sh operator@EXTERNAL_IP --ssh-key ~/.ssh/wholesale_gcp --dry-run     # read the steps first
   deploy/sync_to_cloud.sh operator@EXTERNAL_IP --ssh-key ~/.ssh/wholesale_gcp               # type MOVE when asked
   ```
   It stops the Mac services, waits until no sender process is left, copies `.env`, `config/settings.local.yaml`, `data/overnight_drops/` (queues, state,
   send log, do-not-contact, approvals, thread ledger, Voice book; the big `_work/` scratch folder only for the sub-folders a queue file names), `data/brain/`,
   `data/sniper/`, renames the three Mac plists to `.plist.disabled`, runs the setup check on the VM and starts the services. Add `--with-code` to also
   copy the Mac's code (including files not yet on GitHub). The last table compares size and sha256 of the send log and state, Mac vs VM, taken right after
   the copy.
5. **Verify on the VM:**
   ```
   cd ~/realestateauto
   .venv/bin/python scripts/national_autopilot.py --status
   .venv/bin/python deploy/cloud_watchdog.py --status
   systemctl status wholesale-autopilot wholesale-watchdog.timer wholesale-brain.timer
   journalctl -u wholesale-autopilot -f
   ```
   Inside 8 AM-9 PM ET the sender polls every 5 minutes; `last poll` in `--status` should be under 5 minutes old.
6. **Disable the Mac:** `sync_to_cloud.sh` already renamed the plists. Confirm: `launchctl list | grep wholesale` prints nothing,
   `ls ~/Library/LaunchAgents | grep wholesale` shows only `.disabled` files, and `data/CLOUD_ACTIVE` exists in the repo's `data/`. Close the lid.
7. First morning: you should get `[CLOUD-WATCHDOG] OK <date>` after 8 AM ET. No OK mail by 8:30 AM = the VM or the timer is down (check the console).

## Logs and everyday commands (on the VM)

| What | Command |
|---|---|
| live sender log | `journalctl -u wholesale-autopilot -f` (same lines in `~/realestateauto/logs/national_autopilot.log`) |
| last 200 lines | `journalctl -u wholesale-autopilot -n 200 --no-pager` |
| watchdog / brain | `journalctl -u wholesale-watchdog -n 50`, `journalctl -u wholesale-brain -n 50` |
| timers | `systemctl list-timers 'wholesale-*'` |
| restart the sender | `sudo systemctl restart wholesale-autopilot` |
| stop everything | `sudo systemctl stop wholesale-autopilot wholesale-brain.timer wholesale-watchdog.timer` |
| sender control (hold, release, pause) | `cd ~/realestateauto && .venv/bin/python scripts/national_autopilot.py --status` and the usual flags |
| setup re-check | `~/realestateauto/deploy/gcp_e2_micro_setup.sh --check` |

The unit files only run while `data/CLOUD_ACTIVE` exists and `data/MAC_ACTIVE` does not. `data/overnight_drops/national_send_state.json` must exist too.
Code updates: `cd ~/realestateauto && git pull --ff-only && sudo systemctl restart wholesale-autopilot` (or `sync_to_cloud.sh ... --with-code` from the Mac).

## Roll back to the Mac

On the Mac: `deploy/sync_to_cloud.sh operator@EXTERNAL_IP --ssh-key ~/.ssh/wholesale_gcp --rollback` (add `--dry-run` first). It stops the VM services and
waits until the VM sender is gone, copies the VM's state back (any Mac file it overwrites is kept in `data/.rollback-backup-<time>/`), writes
`data/MAC_ACTIVE` (the VM then refuses to start), renames the plists back and bootstraps the ones that were live before the move. Never start the
Mac sender by hand while the VM is running.

## Where the Apps Script fallback fits

Use it only if the GCP card check cannot be completed in time. It runs inside your Google account, costs nothing and needs no card, but it **cannot run
the Python system**: no cold sending, no Touch 2 bumps, no gates, no reply engine. It gives you (a) `[DEAL-REPLY] <street>` alerts within about 10 minutes
for replies on your deal threads, (b) optional AI **drafts** in Gmail Drafts (off by default; a hard daily USD cap; nothing is ever sent for you) and (c) a
6:45 PM digest. Setup steps and Google's quotas are in the header of `apps_script_fallback.gs`. When the VM is running, remove its triggers
(`teardown()`), so you do not get every alert twice.

## Not verified here (check before relying on it)

- Everything about Google Cloud: the Always Free terms, the regions, the console labels, whether ports 465 / 587 / 993 are open from your VM.
- That `e2-micro` with 1 GB handles the sender plus a `mail_hub.py --auto-run` pass every 3 minutes and a daily sniper run (the dependencies were checked by
  importing every entry point in a throwaway Python 3.13 venv; the VM's Python 3.12 was not available here).
- The systemd units were checked for syntax and directives by tests, not run on Linux. `shellcheck` was not installed here, so only `bash -n` was run.
