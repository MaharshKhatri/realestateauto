# Acceptance record

**Release blocked.** This is an offline engineering run on the checked-out application. The initial local and remote head was `1c104a55499ba422bbf3c1abbb54a963c963f00f`. The implementation and test head was `c8e9428d0301ff7a4064ae98c3dd5ddc4dc7fd3a`. Subsequent commits supply handoff documents. The private transcript contains the complete command output, including host failures, baseline reruns, missing evidence, and unsuccessful systemd verification attempts.

## Required gates

| Gate | Expected | Observed | Result |
|---|---|---|---|
| 1 · Operating week | 7 business days of 1,000 email and 50 SMS, ≥99.5% | Every day met both counts, 7,350/7,350 simulated handoffs in each run | PASS offline |
| 2 · Scope limits | Zero mailbox, domain, number and global breaches | Zero in both runs. Peak account 122, custom domain 205, Gmail aggregate 488, number 50. Primary zero | PASS offline |
| 3 · Replay | Zero duplicate sends | Every one of 7,350 keys was rejected on replay in each run. No duplicate or lost effects. Worker replay and provider claim tests passed | PASS offline |
| 4 · Historical restrictions | Every historical suppression, including 17 explicit email identities | Review, register, high-water, DNC, state and ledger sources missing. A local model database has zero contacts or DNC rows. Synthetic STOP, permanent bounce, double check and restoration tests pass | OUTSTANDING |
| 5 · Local windows | All 12 markets defer quiet time | Twelve local 21:00 tests and twelve Friday-to-Monday tests return the next 08:00 opening | PASS offline |
| 6 · Offer ceiling | No offer above the current host calculation | Missing and lowered valuations refused. Supported Columbus example ceiling 10,192,087 cents, no binding authority. Unsupported profiles hold | PASS offline |
| 7 · STOP | Restriction in one webhook cycle | Signed event and replay tests passed. Six stop keywords suppress in one intake cycle. HELP routes to review | PASS offline |
| 8 · Segments | One logged segment per SMS, overlength rejected before cost | 350 single parts per week. 161-character, GSM extension, Unicode and supplementary-character cases covered. Rejected budget event logged, zero charge in overlength test | PASS offline |
| 9 · Failover | Move pending work off the failed domain, zero loss or duplication | Paused pool6 midway through day three. 455 affected jobs rerouted in the outbound run and 453 in the stacked run. A separate SMTP 535 test produced one submission through another domain and one pause alert | PASS offline |
| 10 · Funding | Fail closed below $42 or on missing balance | 41,999,999 microdollars failed with shortfall 1. 42,000,000 passed the funding check. Unknown balance failed. Other preflight gates remain independent | PASS offline |
| 11 · Stacked workload | 1,500 events per business day without loss of scheduled output | 1,050 dispatches plus 150 inbound, 150 status, 75 intake replays and 75 reconciliations each day. All 10,500 operations accounted for. Outbound success and daily totals unchanged | PASS offline |
| 12 · Dispositions | Account for all 1,207 legacy rows | The reported 900 sent, 305 failed and 2 reserved sum to 1,207. Track 12 unknown separately for 1,219 overall. Missing ledger prevented review of any actual row. The 880 desk and 886 receipt deliveries cannot be added | OUTSTANDING |

The load harness runs independent email, SMS and intake workers on a host-model SQLite database. It injects simulated time, destinations, line results, MX and transport responses. It measures admission, slot reservation, handoff spacing, return records, replay and concurrent processing. It does not measure live delivery, network latency, production permissions or human response quality. Dispatch and stacked elapsed times were 124.552 s and 63.459 s respectively. Earlier runs took 96.198 s and 113.217 s. The host suite was running concurrently. Comparisons use dispatch counts, event completeness, caps and loss. No wall-clock speedup or latency guarantee is inferred.

The independent processing benchmark recorded 7,000 email plus 3,500 SMS events for a week, 15,000 events in one stress day and 45,000 events in 30 days. Replays returned the same counts as duplicates with zero open or late fixture replies. No 500-SMS operational day was scheduled.

## Other required checks

| Check | Expected | Observed |
|---|---|---|
| Promotion | 24h at ≥97% delivery and zero incidents, 48h standard, sequenced quality | 49/50 at 24h accepted. 48/50, early time, each nonzero counter, missing counter, wrong batch, stale evidence and missing reference refused individually. 135/150 accepted, 134/150 refused. Original sample integrity and overdue hold verified. A separate 48h release enabled ten accounts in a temporary database |
| Release and migration | Default off, host keys and ledger shape checked | Real model migration, empty downgrade, drift refusal, scoped gateway and late suppression tests passed. Local schema CLI returned ready false because the SMS file is absent |
| Scheduling | One decision per worker, persistent charges, no blind retries | A second timer pass did not resubmit. A 599-second unknown did not alert. At 600 seconds exactly one alert was recorded. Each simulated week retained 14,000,000 microdollars of reservations after reopening |
| Host tests | No unexplained regression | 56 failed, 7,840 passed, 14 skipped. The identical 56 IDs failed on the unchanged integrated base in two targeted reruns. The baseline run covers those failing IDs only. No new skip was added |
| Systemd | Enable and verify units | Isolated enablement and user-manager verification succeeded. System-wide analysis lacked access to /run/systemd. Deployment, supervisor status and stop behavior on the real VM are outstanding |
| Historical failure sensitivity | Compare reported 277 of 305 to mobile-only selection | If those 277 failures alone disappear, 305/1,205 known attempts becomes 28/928, or 25.3112% to 3.0172%. No row-level lookup or provider measurement took place |

## Raw output

The following blocks are copied directly from the final runs. The full application and base tracebacks are retained privately with the original command output.

### Boundary tests

```text
........................................................................ [ 48%]
........................................................................ [ 96%]
......                                                                   [100%]
=============================== warnings summary ===============================
../../opt/codex/runtimes/codex-primary-runtime/dependencies/python/lib/python3.12/site-packages/anyio/pytest_plugin.py:14
  /opt/codex/runtimes/codex-primary-runtime/dependencies/python/lib/python3.12/site-packages/anyio/pytest_plugin.py:14: PytestRemovedIn10Warning: _pytest.python.CallSpec2 has been renamed to CallSpec.
  The CallSpec2 alias will be removed in pytest 10.
  Update imports to use CallSpec instead.
  See https://docs.pytest.org/en/stable/deprecations.html#callspec2-renamed
    from _pytest.python import CallSpec2

-- Docs: https://docs.pytest.org/en/stable/how-to/capture-warnings.html
150 passed, 1 warning in 31.36s
```

### Boundary and selected host tests

```text
........................................................................ [ 20%]
........................................................................ [ 41%]
........................................................................ [ 62%]
........................................................................ [ 82%]
............................................................             [100%]
=============================== warnings summary ===============================
../../opt/codex/runtimes/codex-primary-runtime/dependencies/python/lib/python3.12/site-packages/anyio/pytest_plugin.py:14
  /opt/codex/runtimes/codex-primary-runtime/dependencies/python/lib/python3.12/site-packages/anyio/pytest_plugin.py:14: PytestRemovedIn10Warning: _pytest.python.CallSpec2 has been renamed to CallSpec.
  The CallSpec2 alias will be removed in pytest 10.
  Update imports to use CallSpec instead.
  See https://docs.pytest.org/en/stable/deprecations.html#callspec2-renamed
    from _pytest.python import CallSpec2

-- Docs: https://docs.pytest.org/en/stable/how-to/capture-warnings.html
348 passed, 1 warning in 59.37s
```

### Host and base failure comparison

```text
Host failing IDs 56
Base failing IDs 56
Only in host run []
Only in base reruns []
```

### Dispatch and stacked loads

```text
{
  "scope": "synthetic due feed and simulated transport, mature accounts",
  "live_send_permitted": false,
  "provider_calls": 0,
  "workers": {
    "email": 10,
    "sms": 1
  },
  "days": [
    {
      "date": "2027-01-04",
      "email": 1000,
      "sms": 50,
      "total": 1050
    },
    {
      "date": "2027-01-05",
      "email": 1000,
      "sms": 50,
      "total": 1050
    },
    {
      "date": "2027-01-06",
      "email": 1000,
      "sms": 50,
      "total": 1050
    },
    {
      "date": "2027-01-07",
      "email": 1000,
      "sms": 50,
      "total": 1050
    },
    {
      "date": "2027-01-08",
      "email": 1000,
      "sms": 50,
      "total": 1050
    },
    {
      "date": "2027-01-11",
      "email": 1000,
      "sms": 50,
      "total": 1050
    },
    {
      "date": "2027-01-12",
      "email": 1000,
      "sms": 50,
      "total": 1050
    }
  ],
  "dispatch": 7350,
  "success_pct": 100.0,
  "replay_rejected": 7350,
  "lost": 0,
  "duplicates": 0,
  "breaches": 0,
  "primary": 0,
  "redistributed": 455,
  "segments": 350,
  "reserved_micro_usd": 14000000,
  "max_mailbox": 122,
  "max_custom_domain": 205,
  "max_gmail": 488,
  "max_number": 50,
  "seconds": 124.552
}
{
  "scope": "synthetic due feed and simulated transport, mature accounts",
  "live_send_permitted": false,
  "provider_calls": 0,
  "workers": {
    "email": 10,
    "sms": 1
  },
  "days": [
    {
      "date": "2027-01-04",
      "email": 1000,
      "sms": 50,
      "inbound": 150,
      "status": 150,
      "retry": 75,
      "reconciliation": 75,
      "total": 1500
    },
    {
      "date": "2027-01-05",
      "email": 1000,
      "sms": 50,
      "inbound": 150,
      "status": 150,
      "retry": 75,
      "reconciliation": 75,
      "total": 1500
    },
    {
      "date": "2027-01-06",
      "email": 1000,
      "sms": 50,
      "inbound": 150,
      "status": 150,
      "retry": 75,
      "reconciliation": 75,
      "total": 1500
    },
    {
      "date": "2027-01-07",
      "email": 1000,
      "sms": 50,
      "inbound": 150,
      "status": 150,
      "retry": 75,
      "reconciliation": 75,
      "total": 1500
    },
    {
      "date": "2027-01-08",
      "email": 1000,
      "sms": 50,
      "inbound": 150,
      "status": 150,
      "retry": 75,
      "reconciliation": 75,
      "total": 1500
    },
    {
      "date": "2027-01-11",
      "email": 1000,
      "sms": 50,
      "inbound": 150,
      "status": 150,
      "retry": 75,
      "reconciliation": 75,
      "total": 1500
    },
    {
      "date": "2027-01-12",
      "email": 1000,
      "sms": 50,
      "inbound": 150,
      "status": 150,
      "retry": 75,
      "reconciliation": 75,
      "total": 1500
    }
  ],
  "dispatch": 7350,
  "success_pct": 100.0,
  "replay_rejected": 7350,
  "lost": 0,
  "duplicates": 0,
  "breaches": 0,
  "primary": 0,
  "redistributed": 453,
  "segments": 350,
  "reserved_micro_usd": 14000000,
  "max_mailbox": 122,
  "max_custom_domain": 205,
  "max_gmail": 488,
  "max_number": 50,
  "seconds": 63.459
}
```

### Engineering throughput

```text
{
  "month": {
    "answers_supplied_by_fixture": 22500,
    "database_bytes": 35811328,
    "events": {
      "email": 30000,
      "sms": 15000
    },
    "exceptions": {},
    "live_send_permitted": false,
    "multiplier": 1,
    "passes": [
      {
        "days": 30,
        "per_day": 1500,
        "result": "recorded",
        "seconds": 15.4316,
        "total": 45000
      },
      {
        "days": 30,
        "per_day": 1500,
        "result": "duplicate",
        "seconds": 4.7965,
        "total": 45000
      }
    ],
    "provider_attempts": 0,
    "sla": {
      "answered_late": 0,
      "missed_target": 0,
      "open": 0,
      "past_30m": 0,
      "past_4h": 0,
      "unknown_time": 0
    },
    "workers": 4
  },
  "platform": "x86_64",
  "python": "3.12.14",
  "scope": "Synthetic event processing, supplied answers and duplicate replay only",
  "sqlite": "3.53.1",
  "stress": {
    "answers_supplied_by_fixture": 7500,
    "database_bytes": 12238848,
    "events": {
      "email": 10000,
      "sms": 5000
    },
    "exceptions": {},
    "live_send_permitted": false,
    "multiplier": 10,
    "passes": [
      {
        "days": 1,
        "per_day": 15000,
        "result": "recorded",
        "seconds": 4.4154,
        "total": 15000
      },
      {
        "days": 1,
        "per_day": 15000,
        "result": "duplicate",
        "seconds": 1.1373,
        "total": 15000
      }
    ],
    "provider_attempts": 0,
    "sla": {
      "answered_late": 0,
      "missed_target": 0,
      "open": 0,
      "past_30m": 0,
      "past_4h": 0,
      "unknown_time": 0
    },
    "workers": 4
  },
  "week": {
    "answers_supplied_by_fixture": 5250,
    "database_bytes": 8257536,
    "events": {
      "email": 7000,
      "sms": 3500
    },
    "exceptions": {},
    "live_send_permitted": false,
    "multiplier": 1,
    "passes": [
      {
        "days": 7,
        "per_day": 1500,
        "result": "recorded",
        "seconds": 3.5481,
        "total": 10500
      },
      {
        "days": 7,
        "per_day": 1500,
        "result": "duplicate",
        "seconds": 1.5506,
        "total": 10500
      }
    ],
    "provider_attempts": 0,
    "sla": {
      "answered_late": 0,
      "missed_target": 0,
      "open": 0,
      "past_30m": 0,
      "past_4h": 0,
      "unknown_time": 0
    },
    "workers": 4
  }
}
```

### Historical coverage

```text
{
  "missing": [
    "sms",
    "commercial",
    "state",
    "dnc",
    "highwater",
    "register",
    "review"
  ],
  "passed": false
}
```

### Available local schema

```text
{
  "app_exists": true,
  "models": "matched",
  "ready": false,
  "sms_exists": false
}
```

### Historical reconciliation

```text
{"error": "FileNotFoundError", "live_send_permitted": false, "action": "check private inputs, schema and file permissions"}
```

### Conditional projection

```text
{
  "assumed_excluded_40021": 277,
  "assumption": "Only 40021 rows removed. No other change. This is a sensitivity case.",
  "baseline_known_pct": 25.3112,
  "failed": 305,
  "input": "operator historical aggregate",
  "projected_failure_pct": 3.0172,
  "projected_known_denominator": 928,
  "remaining_failures": 28,
  "reserved": 2,
  "sent": 900,
  "share_of_failures_pct": 90.8197,
  "unknown": 12
}
```
