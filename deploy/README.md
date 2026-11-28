# 24/7 cloud sender on the Google Cloud VM `wholesale-engine`

Goal: the standalone sender (`scripts/national_autopilot.py --daemon`, with its reply poller, the `mail_hub.py` reply engine, the sniper and the autonomous
brain) keeps running when the MacBook is closed.

The operator's VM (as stated by the operator; I could not check any of it from here):

| | |
|---|---|
| name / zone | `wholesale-engine`, `us-central1-a` |
| machine | `e2-medium` (2 vCPU, 4 GB RAM) |
| OS / disk | Ubuntu 24.04 LTS, 30 GB standard persistent disk |
| addresses | external `136.115.127.37` (a public VM address), internal `10.128.0.2` |
| app user | `wholesale` (created by the setup script, no password, sudo only for the wholesale units) |

What is in this folder:

| File | Runs on | What it does |
|---|---|---|
| `gcp_vm_setup.sh` | the VM | installs everything, idempotent; `--check` verifies only. `gcp_e2_micro_setup.sh` is a one-line shim that runs it (old name) |
| `systemd/wholesale-autopilot.service` | the VM | the sender, `Restart=always`, `RestartSec=15`, a start-time lock on `data/MAC_ACTIVE`, journal + `logs/national_autopilot.log` |
| `systemd/wholesale-watchdog.{service,timer}` + `cloud_watchdog.py` | the VM | every 10 min: is it alive, polling, disk / RAM ok, Gmail reachable; mails only you |
| `systemd/wholesale-brain.{service,timer}` | the VM | `autonomous_brain.py --tick` every 15 min |
| `sync_to_cloud.sh` | the Mac | moves the state to the VM in the one safe order; `--dry-run`, `--rollback`, `--readiness` (read-only GO / NO-GO report) |
| `apps_script_fallback.gs` | Google Apps Script | zero-card fallback: reply alerts + optional drafts only, no sending |
| `requirements-cloud.txt`, `requirements-sniper.txt` | the VM | the only Python packages needed (4; the sniper's `homeharvest` is optional) |

There are **no separate timers for the 6:30 AM sniper, the 6:35 PM digest or the 6:45 PM `[AI-DIGEST]`**: the sender daemon starts the sniper itself
(`tick_sniper`), sends the digest itself (`tick_watchdog`) and starts the reply engine every 3 minutes (`tick_auto_negotiator`), which sends the AI digest. A second
schedule would run them twice. The watchdog and brain are `Type=oneshot` units fired by their timers; systemd refuses `Restart=always` on a oneshot, so the
timer is their retry (a failed tick is simply followed by the next one).

## Honest caveats (read first)

- **Credits / free tier: operator-stated, unverified.** The operator says the VM is paid for by Google Cloud credits. I cannot see the billing account.
  An `e2-medium` is not an "Always Free" machine, so check **Billing -> Reports / Budgets & alerts** in the console and set a budget alert.
- **4 GB of RAM is comfortable, not unlimited.** The setup script still adds a 2 GB swapfile (`vm.swappiness=10`) as a cushion. The sender unit is capped at
  `MemoryMax=2G` (the sniper's pandas run is a child of the sender and counts against it); the watchdog mails you when RAM + swap runs low.
- **Outbound mail ports are not assumed.** Google Cloud blocks outbound port 25; 465 / 587 / 993 are expected to work but are not guaranteed.
  `gcp_vm_setup.sh` does a live TLS handshake (no login, nothing sent) to `imap.gmail.com:993`, `smtp.gmail.com:465` and `smtp.gmail.com:587`. It **fails loudly and enables
  no service** when 993 is unreachable, or when both 465 and 587 are. (One of the two SMTP ports failing is only a warning.) If that happens, do not move the sender.
- **The Mac and the VM must never both run the sender.** Two senders mean the same agent gets two e-mails. `sync_to_cloud.sh` stops the Mac first, waits until its
  processes are gone, and writes `data/CLOUD_ACTIVE`. The VM units run only while `data/CLOUD_ACTIVE` exists and `data/MAC_ACTIVE` does not (systemd
  `ConditionPathExists`), and the sender unit also has an `ExecStartPre` that refuses loudly if `data/MAC_ACTIVE` appears.
- **Google may treat a datacenter IP differently from your home IP** when it sees SMTP logins from a new place (a security prompt or a temporary block on the app
  password). Watch the first morning; a sign-in refusal shows up in `journalctl -u wholesale-autopilot`.
- The VM keeps your `.env` (Gmail app passwords, API keys). Anyone with ssh to the VM has them. Use a key (not a password), keep the firewall closed.
- Not verified here: the Ubuntu package names (`python3.12`, `python3-venv`, `python3-pip`, `unattended-upgrades`), how systemd 255 treats the units on that image,
  the GCP console labels, the Google API names in `scripts/set_keys.py`, and whether the guest agent leaves `/home/wholesale/.ssh/authorized_keys` alone.

## Is the gcloud CLI installed on the Mac? No.

`which gcloud` found nothing. You do **not** need it: plain `ssh` and `rsync` work once your public key is in the VM's metadata for the login name `wholesale`
(console -> Compute Engine -> Metadata -> SSH Keys, format `wholesale:ssh-ed25519 AAAA... comment`). If you want gcloud anyway:

```
brew install --cask google-cloud-sdk
gcloud auth login
gcloud config set project <your-project-id>
gcloud compute ssh wholesale-engine --zone us-central1-a
```

`sync_to_cloud.sh --gcloud` then sends the remote commands through `gcloud compute ssh wholesale@wholesale-engine --zone us-central1-a` and the files by rsync over
ssh to `136.115.127.37` (with `~/.ssh/google_compute_engine`, the key gcloud makes, unless you pass `--ssh-key`). The `--gcloud` path is tested only against a fake `gcloud`.

## Before the move: the readiness report (changes nothing)

```
cd ~/realestateauto
deploy/sync_to_cloud.sh --readiness                       # plain ssh, wholesale@136.115.127.37
deploy/sync_to_cloud.sh --readiness --ssh-key ~/.ssh/wholesale_gcp
deploy/sync_to_cloud.sh --readiness --gcloud
```

It lists: gcloud installed (a warning only: ssh works without it), ssh / rsync installed, an ssh key (missing = **NO-GO**), `136.115.127.37:22` reachable (closed = **NO-GO**),
ssh login and the VM's own `gcp_vm_setup.sh --check`, the Mac's loaded launchd jobs and running sender processes, `.env` variable **names** only (a missing
`SMTP_USER` / `SMTP_APP_PASSWORD` = NO-GO; the two API keys are warnings), queue sizes, free disk, and ends with `GO:` or `NO-GO:` with each blocker spelled out.
Defaults come from the variables `INSTANCE=wholesale-engine`, `ZONE=us-central1-a`, `IP=136.115.127.37`, `VM_USER=wholesale` (override by environment).

## One-time VM setup

The VM exists. As the admin user you log in with (the one with sudo), once:

1. Make an ssh key on the Mac if you have none: `ssh-keygen -t ed25519 -f ~/.ssh/wholesale_gcp -C operator`, and add `cat ~/.ssh/wholesale_gcp.pub` to the VM's
   metadata (any login name works for the admin user, for example `operator`). Test: `ssh -i ~/.ssh/wholesale_gcp operator@136.115.127.37`.
2. On the VM, get the code and run the setup (it creates the user `wholesale`, copies your ssh key to it, installs the packages, the venv and the units):
   ```
   sudo apt-get update && sudo apt-get install -y git
   sudo adduser --disabled-password --gecos "" wholesale
   sudo -u wholesale -H git clone https://github.com/MaharshKhatri/realestateauto.git /home/wholesale/realestateauto
   sudo /home/wholesale/realestateauto/deploy/gcp_vm_setup.sh
   ```
   If `deploy/` is not on GitHub yet, copy the code instead from the Mac (step 3 below, `--with-code`), and run the setup afterwards.
   Add `--with-sniper` if the daily sniper is on (it needs `homeharvest`, about 150 MB). Read the PASS / WARN / FAIL lines. The Gmail lines decide whether anything is
   enabled (see the caveats). It ends with `RESULT: all checks passed`. Re-run it any time; `deploy/gcp_vm_setup.sh --check` changes nothing.
   At this point the units are enabled but **not running** (no `data/CLOUD_ACTIVE` yet, no state): that is intended.
3. Back on the Mac, test the login as the app user: `ssh -i ~/.ssh/wholesale_gcp wholesale@136.115.127.37 true` (same key; the setup script copied it).

What `gcp_vm_setup.sh` does, in order: apt packages; `America/New_York` (all schedule logic is Eastern); 2 GB swap; user `wholesale`; repository; venv with only the
dependencies in `requirements-cloud.txt`; directories and `chmod 600 .env`; the live Gmail probe; systemd units + logrotate + sudoers (the user may start / stop /
restart only the wholesale units, nothing else; `visudo -cf` checks the file first); enable. `unattended-upgrades` is left on (it never reboots by itself unless you
change that).

## Cutover checklist (in this order)

1. `deploy/sync_to_cloud.sh --readiness` -> `GO`.
2. `deploy/sync_to_cloud.sh --dry-run`, read every step.
3. `deploy/sync_to_cloud.sh` (type `MOVE`). It: (a) checks ssh and the VM's setup check, (b) stops the Mac services (watchdog, brain, then the sender) and waits until no
   sender process is left, (c) rsyncs `.env`, `config/settings.local.yaml`, `data/overnight_drops/` (queues, state, send log, do-not-contact, approvals, thread
   ledger, Voice book; the big `_work/` scratch folder only for the sub-folders a queue file names), `data/brain/`, `data/sniper/` (never `--delete`),
   (d) writes `data/CLOUD_ACTIVE` on the Mac and the VM and removes `data/MAC_ACTIVE` there, (e) renames the three Mac plists to `.plist.disabled`,
   (f) runs the setup check and starts the VM services, (g) prints size + sha256 of the send log and state, Mac vs VM. Add `--with-code` to also copy the Mac's code.
4. On the VM: `cd ~/realestateauto && .venv/bin/python scripts/national_autopilot.py --status`, `.venv/bin/python deploy/cloud_watchdog.py --status`,
   `systemctl status wholesale-autopilot wholesale-watchdog.timer wholesale-brain.timer`, `journalctl -u wholesale-autopilot -f`. Inside 8 AM-9 PM ET the sender polls
   every 5 minutes; `last poll` should be under 5 minutes old.
5. On the Mac: `launchctl list | grep wholesale` prints nothing; `ls ~/Library/LaunchAgents | grep wholesale` shows only `.disabled` files. Close the lid.
6. First morning: `[CLOUD-WATCHDOG] OK <date>` after 8 AM ET. No OK mail by 8:30 AM = the VM or its timer is down (check the console).

The two API keys: type them at hidden prompts in your own Terminal (never in a chat): `cd ~/realestateauto && .venv/bin/python scripts/set_keys.py`
(`--enable-all` after the smoke tests pass; `--status` / `--verify` change nothing). Do it on the Mac before the move so `.env` carries them to the VM.

## Logs and everyday commands (on the VM, as `wholesale`)

| What | Command |
|---|---|
| live sender log | `journalctl -u wholesale-autopilot -f` (same lines in `~/realestateauto/logs/national_autopilot.log`) |
| last 200 lines | `journalctl -u wholesale-autopilot -n 200 --no-pager` |
| watchdog / brain | `journalctl -u wholesale-watchdog -n 50`, `journalctl -u wholesale-brain -n 50` |
| timers | `systemctl list-timers 'wholesale-*'` |
| restart the sender | `sudo systemctl restart wholesale-autopilot` |
| sender control (hold, release, pause) | `cd ~/realestateauto && .venv/bin/python scripts/national_autopilot.py --status` and the usual flags |
| setup re-check | `~/realestateauto/deploy/gcp_vm_setup.sh --check` |

The unit files only run while `data/CLOUD_ACTIVE` exists and `data/MAC_ACTIVE` does not. `data/overnight_drops/national_send_state.json` must exist too.
Code updates: `cd ~/realestateauto && git pull --ff-only && sudo systemctl restart wholesale-autopilot` (or `sync_to_cloud.sh --with-code` from the Mac).
Stopping everything needs the admin user: `sudo systemctl stop wholesale-brain.timer wholesale-watchdog.timer wholesale-autopilot.service` (the `wholesale` user may run
exactly the stop command `sync_to_cloud.sh --rollback` uses, in its own order).

## Roll back to the Mac

On the Mac: `deploy/sync_to_cloud.sh --rollback` (add `--dry-run` first; add `--gcloud` or the `user@host` you used). It stops the VM services and waits until the VM
sender is gone, copies the VM's state back (any Mac file it overwrites is kept in `data/.rollback-backup-<time>/`), writes `data/MAC_ACTIVE` (the VM then refuses to
start), renames the plists back and bootstraps the ones that were live before the move. Never start the Mac sender by hand while the VM is running.

## Where the Apps Script fallback fits

Use it only if the VM cannot be used. It runs inside your Google account, costs nothing and needs no card, but it **cannot run the Python system**: no cold sending, no
Touch 2 bumps, no gates, no reply engine. It gives you (a) `[DEAL-REPLY] <street>` alerts within about 10 minutes for replies on your deal threads, (b) optional AI
**drafts** in Gmail Drafts (off by default; a hard daily USD cap; nothing is ever sent for you) and (c) a 6:45 PM digest. Setup steps and Google's quotas are in the
header of `apps_script_fallback.gs`. When the VM is running, remove its triggers (`teardown()`), so you do not get every alert twice.

## Not verified here

- Everything about Google Cloud: billing and credits, the console labels, whether ports 465 / 587 / 993 are open from the VM (the setup script tests that at run time).
- That the e2-medium handles the sender plus a `mail_hub.py --auto-run` pass every 3 minutes and a daily sniper run (the dependencies were checked by importing every
  entry point in a throwaway Python 3.13 venv; the VM's Python 3.12 was not available here).
- The systemd units were checked for syntax and directives by tests, not run on Linux. `shellcheck` was not installed here, so only `bash -n` and tests with fake
  `ssh` / `rsync` / `launchctl` / `gcloud` / `nc` were run.
