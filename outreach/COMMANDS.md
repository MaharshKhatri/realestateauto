# Outreach cutover commands

Run **one row at a time** from the root of the reviewed checkout. Every nonzero exit, missing input, unexpected identity, failed assertion or unverified result stops the sequence. Never paste the entire table into a shell. Keep inbound processing and STOP handling active throughout. The canary row submits real SMS. It requires separate operational approval and a reviewed internal list.

## 1 · Build and evidence

Use an isolated checkout for tests. Production credentials and state must be absent from the test environment. Use Python 3.11 or newer with timezone data.

| Step | Command | Expected output | Abort when |
|---|---|---|---|
| 1 | `git branch --show-current` | `outreach-engine` | Different branch or detached HEAD |
| 2 | `git status --porcelain` | Empty | Any unreviewed change |
| 3 | `git rev-parse HEAD` | Exactly the release SHA in the handoff | SHA differs |
| 4 | `umask 077 && python -m venv .venv && . .venv/bin/activate` | Exit 0 | Wrong Python or environment |
| 5 | `python -m pip install -e '.[dev]' -r outreach/requirements.txt` | Application and dependencies installed | Installation error |
| 6 | `python -m pip check` | No broken requirements | Conflict or missing dependency |
| 7 | `python -m pytest -o addopts='' -q --tb=short outreach/tests tests/test_quant_pricing.py tests/test_sms_gateway.py tests/test_sender_pool_1119.py tests/test_v62_telnyx_40021.py tests/test_v70h_carrier_lookup.py tests/test_v56_national_dnc.py tests/test_v811_overnight_fixes.py tests/test_v832_review_regressions.py` | All selected tests pass | Any failure, error or unreviewed skip |
| 8 | `python -m pytest -o addopts='' -q --tb=short tests outreach/tests` | Suite completes with zero failures | Any unresolved failure, error or relevant skip |
| 9 | `python -m outreach benchmark` | Week 10,500, stress 15,000, month 45,000. Same duplicate counts and zero late fixture answers | Count, integrity, SLA or replay discrepancy |
| 10 | `python -m outreach scenario outreach/examples/scenario.json` | Operator review with a ceiling and no binding authority | Unexplained pricing difference |

## 2 · Target preflight

Continue on the target host at the same verified commit in the prepared environment. Repeat rows 1–3. Pause any competing outbound worker for the selected identities. The host must supply the actual SQLite URL, SMS state directory, existing mailbox settings, holds, restriction registers and current provider secret through its protected environment. Use a rotated key. Keep shell tracing off. See [RUNBOOK.md](RUNBOOK.md) for file formats.

| Step | Command | Expected output | Abort when |
|---|---|---|---|
| 11 | `set +x; umask 077; . .venv/bin/activate && P="$(cd ../Khatri-integration && pwd -P)" && test -r "$P/operator.json"` | Exit 0 | Private directory absent or shared |
| 12 | `set -a; . "$P/sender.env" && set +a` | Silent | File unavailable, not reviewed or contains a key |
| 13 | `test -n "$TELNYX_API_KEY" && test -n "$WHOLESALING_DATABASE_URL" && test -f "$SMS_STATE_DIR/sms_compliance.db" && test -r "$OUTREACH_OPERATOR_CONFIG"` | Exit 0, no values printed | Missing secret, state or configuration |
| 14 | `python -m outreach.control schema` | Both databases present, models matched, seven SMS table counts, ready true | Missing file, schema drift, absent restrictions or unexplained counts |
| 15 | `B="$P/pre-cutover-$(date -u +%Y%m%dT%H%M%SZ)" && python -m outreach.control snapshot "$B"` | Two backups, integrity ok | Existing path, active competing sender, partial or invalid snapshot |
| 16 | `python -m outreach reconcile "$B/sms_compliance.db" > "$B/reconciliation.json"` | Private audit with one disposition per outbound row | Counts fail to balance, ambiguous IDs, unresolved prior attempts without review |
| 17 | `python -m outreach.control project "$B/sms_compliance.db"` | Measured source counts and conditional 40021 projection | Wrong window, unknown coverage or unresolved conflicts |
| 18 | `python -m outreach init "$B/review.db"` | Empty review store, zero events | Wrong location or unexpected records |
| 19 | `python -m outreach import-stops "$B/review.db" --sms "$B/sms_compliance.db" --commercial "$B/wholesaling.db" --state "$P/national_send_state.json" --dnc "$P/do_not_contact.json" --highwater "$P/highwater.json" --register "$P/restrictions.jsonl"` | Added count and coverage unverified | Missing source, rejected row or incomplete independent comparison with the source registers |
| 20 | `python -m outreach metrics "$B/review.db"` | Restriction counts agree with deduplicated evidence | Any omitted stop, hold, bounce, party or domain restriction |
| 21 | `python -m outreach preflight "$P/operator.json" --root . --dns` | Local inventory, primary held and domain records | Hold missing or sender authentication and alignment unverified in recent signed mail |
| 22 | `python -m outreach.control provider` | E.164 true, profile and number match, ASSIGNED, MNO_PROVISIONED, verified brand, positive USD balance and provider_ready true | Any unknown, stale or failed check, wrong campaign use case or webhook |
| 23 | `python -m outreach.control migrate` | installed or existing | Drift, partial installation or lock failure |
| 24 | `python -m outreach.control opening "$P/opening.json"` | Current Eastern month and approved preexisting cost | Stale, duplicate or unverified statement, cap exceeded or insufficient headroom |
| 25 | `python -m outreach.control email-check` | Selected mailbox, SMTP authenticated, zero messages | Wrong account, SMTP error, hold or no usable capacity |
| 26 | `python -m outreach.control configure` | Exactly one email and one SMS permission true, monthly cap 6000 cents, stage off | Another scope, stage or cap |
| 27 | `python -m outreach.control preflight` | Every check and ready true | Any false, missing evidence, approval hold, inactive transport, insufficient funding or no signed receipt route |

## 3 · Staged release

Start only after the preceding checks pass and the release owner clears the outstanding acceptance gates. Each transition repeats live preflight. Stage changes are durable. Do not reissue an earlier step to force a transition.

| Step | Command | Expected output | Abort when |
|---|---|---|---|
| 28 · Warmup seed | `python -m outreach.control seed` | stage seed, email at most 20/day, SMS 50/day | Cap or identity mismatch |
| 29 · Single-mailbox flip | `python -m outreach.control flip` | stage canary with the one selected mailbox and number | Primary available for fallback, identity changed or another sender active |
| 30 · Canary | `python -m outreach.control canary "$P/canary.json"` | 50 submitted, delivered pending_receipts | Any hold, rejection, timeout, unknown result, unexpected cost or partial batch |
| 31 · Begin soak | `python -m outreach.control soak` | stage soak after all 50 final receipts, at least 45 delivered, zero error codes | Missing or mismatched receipt, any carrier rejection or delivery below 90% |
| 32 · Monitor for 48 h | `python -m outreach.control status && python -m outreach.control preflight` | Stage soak, unchanged start timestamp, ready true. Repeat at least hourly and review live alerts continuously | Any new stop requiring review, complaint, authentication fault, bounce spike, lost receipt, permission or cost change |
| 33 · Check elapsed time | `python -c 'import json,subprocess,time,sys; r=json.loads(subprocess.check_output([sys.executable,"-m","outreach.control","status"])); print(r["stage"], int(time.time())-r["changed_at"])'` | soak and at least 172800 seconds | Wrong stage or clock anomaly. If short, keep monitoring |
| 34 · Quality | `python -m outreach quality "$P/quality.jsonl"` | complete true, 450 distinct reviews and pass true | Missing evidence, fewer than 405 passing reviews or an unresolved critical exception |
| 35 · Ramp | `python -m outreach.control ramp "$P/quality.jsonl"` | stage ramp, email bounded by host and mailbox cap, SMS 150/day | Any guard fails, volumes exceed limits or projected cost exceeds available budget |
| 36 · Verify | `python -m outreach.control status` | stage ramp, same two permissions, cap 6000 cents | Unexpected scope, cap or release time |

Ramp makes the reviewed callback eligible. It starts no daemon. The owning scheduler must pass one due decision at a time with the current review store. Do not drain a legacy queue. The processing target does not raise these limits.

## Stop and recovery

| Command | Expected output | Abort when |
|---|---|---|
| `python -m outreach.control pause` | stage off, both permissions false, history retained | Any refusal or database error. Stop the managed worker separately if this fails |
| `python -m outreach.control status` | Confirms off and no enabled sender | Any sender remains enabled. Keep outbound workers stopped |
| `python -m outreach.control snapshot "$P/incident-$(date -u +%Y%m%dT%H%M%SZ)"` | Two verified backups | Integrity failure or partial snapshot. Preserve original files and WAL |

## Optional diagnostics in execution order

Run independently of release, after migration and budget review. Do not repeat paid lookups on a blind retry.

| Command | Expected output | Abort when |
|---|---|---|
| `python -m outreach.control project "$P/baseline.json"` | Conditional historical sensitivity calculation | Source counts inconsistent |
| `python -m outreach.control history` | Aggregates for December 1–26, 2026 UTC, complete_for_query true | Pagination, duplicate, scope or time-window discrepancy |
| `python -m outreach.control lookup-own` | One billable destination lookup of the sender, no jobs | Unknown or mismatched response. Landline classification concerns recipient routing only |
| `python -m outreach.control reclassify "$B/sms_compliance.db"` | Current line types applied to both historical sent and failed rows for the selected number | Run only with approval for one paid lookup per distinct valid destination. Stop on insufficient budget, incomplete data, lookup uncertainty or duplicates |
