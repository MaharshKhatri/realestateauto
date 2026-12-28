# Operator commands in execution order

Run one row at a time in Bash. Every unexpected result or nonzero exit stops advancement. The pause sequence is at the end. Rows 1–12 are offline. Later rows describe a future authorized cutover. A feature branch or a passing simulation does not authorize contact. Do not start the live sequence with any unresolved release blocker in [PR.md](PR.md).

## Build and tests

Start in an isolated checkout with dependencies available from the approved package source. Provide the reviewed commit as RELEASE_SHA. Keep production credentials and state out of test runs.

| Step | Command | Expected | Abort if |
|---|---|---|---|
| 1 | `git branch --show-current` | outreach-engine | Wrong branch or detached |
| 2 | `git status --porcelain` | Empty | Any unreviewed change |
| 3 | `git rev-parse HEAD && test "$(git rev-parse HEAD)" = "$RELEASE_SHA"` | Approved full SHA, exit 0 | Missing or different SHA |
| 4 | `umask 077 && python3 -m venv .venv && . .venv/bin/activate` | Exit 0, Python 3.11 or later | Wrong environment |
| 5 | `python -m pip install -e '.[dev]' -r outreach/requirements.txt && python -m pip check` | Dependencies installed and consistent | Missing dependency or conflict |
| 6 | `ruff check outreach && ruff format --check outreach && git diff --check` | Clean | Lint, formatting or whitespace errors |
| 7 | `python -m pytest -o addopts='' -q --tb=short outreach/tests` | Boundary suite passes | Any failure, error or skip |
| 8 | `python -m pytest -o addopts='' -q --tb=short tests` | Host suite passes | Any unresolved failure or unexplained skip |
| 9 | `python -m outreach.load` | Two seven-business-day reports, each 7,350 simulated dispatches and 7,350 rejected replays. Stacked total 1,500/day | Any day below 1,000/50, success below 99.5%, lost or duplicate job, breach, primary use, failover failure or missing segment |
| 10 | `python -m outreach benchmark` | Week 10,500, stress 15,000, month 45,000 processing events, identical replay counts | Missing events, late fixture answers, integrity failure or network attempt |
| 11 | `python -m outreach scenario outreach/examples/scenario.json` | Review-only result with a supported ceiling | Unsupported profile or inappropriate authority |
| 12 | `git diff --exit-code 1c104a55499ba422bbf3c1abbb54a963c963f00f HEAD -- . ':(exclude)outreach/**'` | Empty diff | Final pass changed host files |

## Private evidence and host preparation

On the authorized host use the approved checkout at $HOME/realestateauto. Repeat the SHA and cleanliness checks. Pause competing outbound work. Leave inbound processing and STOP active. The private directory, authenticated environment, private sender settings and historical evidence must already exist. See [RUNBOOK.md](RUNBOOK.md). Never print credentials.

| Step | Command | Expected | Abort if |
|---|---|---|---|
| 13 | `set +x; umask 077; cd "$HOME/realestateauto" && . .venv/bin/activate && P="$HOME/.config/wholesale" && H="$P/historical" && test "$(git rev-parse HEAD)" = "$RELEASE_SHA"` | Silent success | Host, account or SHA mismatch |
| 14 | `test "$(stat -c %a "$P")" = 700 && test "$(stat -c %a "$P/outreach.env")" = 600 && test -O "$P/outreach.env"` | Exit 0 | Wrong owner, unreviewed file or unsafe permissions |
| 15 | `set -a; . "$P/outreach.env" && set +a` | Reviewed environment loaded without output | Missing secret injection, tracing or shell code in environment file |
| 16 | `test -n "$TELNYX_API_KEY" && test -r "$OUTREACH_OPERATOR_CONFIG" && test -n "$OUTREACH_REVIEW_DB" && test -f "$SMS_STATE_DIR/sms_compliance.db" && test -f data/CLOUD_ACTIVE && test ! -e data/MAC_ACTIVE` | Exit 0 | Missing evidence, conflicting owner or wrong path |
| 17 | `python -m outreach.control schema` | models matched, both databases present, seven SMS table counts, ready true | Missing or drifted schema, failed integrity or incomplete account evidence |
| 18 | `B="$P/before-$(date -u +%Y%m%dT%H%M%SZ)" && python -m outreach.control snapshot "$B"` | Two consistent snapshots, integrity ok | Existing path, incomplete backup or active competing writer |
| 19 | `python -m outreach reconcile "$H/sms_compliance.db" > "$B/dispositions.json"` | One disposition per historical outbound with separate desk and receipt evidence | Ambiguous population, missing rows or unreviewed unresolved attempts |
| 20 | `python -m outreach.control project "$H/sms_compliance.db"` | Historical counts and conditional 40021 projection | Wrong cohort or incorrect linkage |
| 21 | `if test -e "$OUTREACH_REVIEW_DB"; then python -m outreach backup "$OUTREACH_REVIEW_DB" "$B/review.db"; else python -m outreach init "$OUTREACH_REVIEW_DB"; fi` | Existing store backed up with integrity ok or first-use empty metrics | Existing history missing, wrong path or validation error |
| 22 | `python -m outreach import-stops "$OUTREACH_REVIEW_DB" --sms "$H/sms_compliance.db" --commercial "$H/wholesaling.db" --state "$H/national_send_state.json" --dnc "$H/do_not_contact.json" --highwater "$H/highwater.json" --register "$H/restrictions.jsonl"` | Added count. Coverage still unverified | Any rejected record or incomplete register |
| 23 | `python -m outreach.history "$H" "$H" "$OUTREACH_REVIEW_DB"` | passed true, missing 0 in suppressions, at least 17 registered addresses, 1,207 plus 12 unknown separately, 1,219 unique dispositions | Any missing identity, unmatched source population or unverified register provenance |
| 24 | `python -m outreach import-stops "$OUTREACH_REVIEW_DB" --sms "$B/sms_compliance.db" --commercial "$B/wholesaling.db" --state "$P/national_send_state.json" --dnc "$P/do_not_contact.json" --highwater "$P/highwater.json" --register "$P/restrictions.jsonl"` | Current restrictions merged, historical stops retained | Incomplete or stale current register |
| 25 | `python -m outreach.control migrate` | migration installed or existing | Schema conflict, missing backup or lock error |
| 26 | `python -m outreach.host sync && python -m outreach metrics "$OUTREACH_REVIEW_DB"` | Export count and restriction, SLA and exception totals | Source mismatch, unresolved critical exception or missing current evidence |
| 27 | `python -m outreach.control opening "$P/opening.json"` | Correct Eastern month and verified unallocated cost | Duplicate opening, unknown spend, insufficient monthly headroom or stale statement |

## Preflight, seed, canary, soak and promotion

Rows 28 onward require explicit operational authorization for authenticated network activity. Row 35 sends 50 internal SMS and incurs charges. No real send was performed in the engineering session. Before the canary, verify the signed callback, supported copy, recent mailbox alignment and operational alerts with the host owner.

| Step | Command | Expected | Abort if |
|---|---|---|---|
| 28 | `python -m outreach preflight "$OUTREACH_OPERATOR_CONFIG" --root . --dns` | Eleven identities, primary held, three business domains, observed DNS | Missing SPF, DKIM evidence, DMARC, alignment, current holds or expected domain |
| 29 | `python -m outreach.control provider` | Exact number, profile, webhook, ASSIGNED, MNO_PROVISIONED, verified brand and provider_ready true | Unknown or mismatched account, registration, permitted use, webhook or cost |
| 30 | `python -m outreach.control email-check` | Pilot SMTP authenticated, messages zero | Wrong account, host hold or credential error |
| 31 | `python -m outreach.control configure` | Stage off, no active mailboxes, two channel permissions true and 6,000 cents | Roster differs from ten authorized non-hold identities, wrong number or any active sender |
| 32 | `python -m outreach.control preflight` | ready true, all checks true, required_micro_usd 42000000 and shortfall_micro_usd 0 | Unknown balance, positive shortfall, wrong ledger, transport or approval hold |
| 33 | `python -m outreach.control seed` | Stage seed, 60 per mailbox, SMS 50, none active | Missing roster or wrong limits |
| 34 | `python -m outreach.control flip` | Stage canary, exactly the selected custom mailbox and the one number | Other sender active, primary available or fewer than 50 unspent SMS slots |
| 35 | `python -m outreach.control canary "$P/canary.json"` | 50 submitted, pending_receipts. All 50 slots consumed | Any duplicate, rejected number, missing approval, carrier rejection, altered body, extra segment, suppression error, cap breach or uncertain submission. Stop and reconcile. Never restart with a different manifest |
| 36 | `python -m outreach.host sync && python -m outreach.control status` | Receipt changes journaled and immutable canary_hash present | Any of the 50 final receipts missing, ambiguous or linked to the wrong recipient, or any carrier error |
| 37 | `python -m outreach.control soak` | Stage soak, at least 45 delivered out of 50 final linked receipts | Below 45, any rejection, unresolved state or incident. Time starts at changed_at |
| 38 | `python -m outreach.control status && python -m outreach.host status` | Same hash and soak time, healthy feed, all ten accounts provisioned by host | Incomplete monitoring, wrong batch, unresolved incident or missing inventory |

Select exactly one promotion row. Retain the incident export, review rows and receipts. The CLI checks all ten mailbox logins at promotion. The incident export has to match the batch and be at most one hour old.

| Step | Command | Expected | Abort if |
|---|---|---|---|
| 39F · 24 to under 48 hours | `python -m outreach.control ramp "$P/fast.json"` | promotion fast, 10 active, 1,000/50. At least 49/50 delivered, 150 distinct reviews with at least 135 passes, exact zero duplicates, cap breaches, suppression errors and carrier rejections. reviews_due present for the partial sample | Under 24h, delivery below 97%, any nonzero or missing counter, stale or changed evidence, insufficient reviews or wrong scope. A clean 45–48/50 may wait for standard review |
| 39S · At least 48 hours | `python -m outreach.control ramp "$P/standard.json"` | promotion standard, 10 active, 1,000/50, 45/50 or better, all four incident counters zero, 450 distinct and at least 405 passing | Short soak, any failed criterion, account failure or unresolved incident |
| 40 | `sudo outreach/systemd/install.sh "$HOME" "$(id -un)"` | Timer enabled, no immediate start | Wrong account or path, competing timer or installation error |
| 41 | `sudo systemctl daemon-reload && sudo systemd-analyze verify /etc/systemd/system/wholesale-outreach.service /etc/systemd/system/wholesale-outreach.timer` | Exit 0 | Unit validation fails |
| 42 | `sudo systemctl is-enabled wholesale-outreach.timer && sudo systemctl start wholesale-outreach.timer && sudo systemctl is-active wholesale-outreach.timer` | enabled, active | Conditions, clock, operator approval or worker ownership unverified |
| 43 | `python -m outreach.host publish "$P/decision.json"` | pending for one reviewed decision, or duplicate for that same input | Unknown producer, invalid linkage, approval mismatch, pricing failure or unexpected duplicate |
| 44 | `python -m outreach.host status && python -m outreach.control status && sudo journalctl -u wholesale-outreach.service -n 20 --no-pager` | Progressing cursors, understood alerts, no unauthorized effects | Repeated errors, unexpected holds, stale claims, bad routing or missing reconciliation |
| 44A · Each new feedback file | `python -m outreach ingest "$OUTREACH_REVIEW_DB" "$P/feedback.jsonl" && python -m outreach.host sync` | Recorded or duplicate results and a host export count | Rejected input, conflict, unlinked complaint or unresolved bounce |
| 45 · Fast path | `python -m outreach quality "$P/quality.jsonl" && python -m outreach.control quality-close "$P/quality.jsonl"` | Original 150 unchanged plus 300 distinct, pass true, at least 405 of 450 | Incomplete, changed or late sample. Finish before reviews_due. Pause if missed |
| 46 | `python -m outreach.control status && python -m outreach metrics "$OUTREACH_REVIEW_DB"` | reviews_due null, correct limits and timely responses | Any missing evidence or unauthorized access |

## Incidents, rollback and recovery

For global incidents perform A–D. Preserve inbound processing. Use E–G only after investigation. For one isolated mailbox pause, use H while the healthy roster continues.

| Step | Command | Expected | Abort if |
|---|---|---|---|
| A | `sudo systemctl stop wholesale-outreach.timer && sudo systemctl stop wholesale-outreach.service` | Timer stopped, in-flight pass finished or recorded | Forced timeout or unresolved handoff. Keep outbound stopped |
| B | `python -m outreach.control pause` | Stage off, both permissions false, zero active mailboxes | Any active scope. Keep timer stopped |
| C | `sudo systemctl disable wholesale-outreach.timer && python -m outreach.host status` | Timer disabled, evidence preserved | Other sender still active |
| D | `python -m outreach backup "$OUTREACH_REVIEW_DB" "$P/review-$(date -u +%s).db"` | backup_integrity ok | Incomplete snapshot |
| E | `python -m outreach.host restore && python -m outreach.host sync` | Restrictions restored from verified host journal, sources replayed | Missing current restrictions, damaged or regressed host history |
| F | `python -m outreach.history "$H" "$H" "$OUTREACH_REVIEW_DB"` | passed true | Missing evidence |
| G | `python -m outreach.control status && python -m outreach.host status` | Off, no unexplained claims. Repeat authorized preflight and staged release | Pending provider ambiguity, stale batch or missing reconciliation |
| H | `python -m outreach.control resume-mailbox "$P/resume.json"` | Named account resumed after a verified repair and authenticated check | Missing repair evidence, hold, failed authentication or unhealthy sender |
