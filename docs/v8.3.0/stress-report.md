# v8.3.0 Stress Report

Environment: sandbox Linux, Python 3.14.8, single process, synthetic data only, no network, no production state. These are component measurements, not a production capacity guarantee. Timings are wall clock from `time.perf_counter()` on this host; a slower deployment host will differ.

## Method

- Gate evaluation: 10,000 synthetic legacy deals with only id/street/state/stage, each passed through `deal_controls.marketing_hold`. Every record is expected to return a hold reason (fail closed).
- Inbound classification: 100,000 synthetic `InboundMessage` objects with unique message ids, a 3-minute age, an in-memory dedupe implementing the same `seen`/`claim` contract, no suppression and no human-only thread. This isolates classification from durable file I/O.
- Durable dedupe: 500 and 2,000 sequential `JsonDedupe.claim` calls in a fresh temporary directory, including the lock and atomic rewrite per claim.
- Committed regression: `tests/test_v830_stress.py` runs the 10k gate case, the 100k classification case and a 2k durable-claim case with generous 30 s bounds, so a correct build passes on a slow CI host while a quadratic regression still fails.

## Results

| Workload | Measured | Notes |
|---|---|---|
| 10,000 `marketing_hold` evaluations | 0.013 s | All records returned a hold reason; no gate accepted a legacy record without evidence. |
| 100,000 inbound classifications | 0.37 s | All returned `needs_approval`; no send action exists. Escalation was evaluated per message. |
| 500 durable JSON claims | 0.33 s | Lock + full-set rewrite per claim. |
| 2,000 durable JSON claims | 1.46 s | Same design; approximately linear in this range on this host. |

## Interpretation and limits

- The gate and classification paths are far inside any realistic per-message budget at these sizes.
- The durable dedupe is correct, crash-safe and restart-durable, but its whole-file rewrite per claim is the scaling bottleneck. Extrapolating the measured trend to hundreds of thousands of claims in one file is not a production claim; the file also grows without bound. A high-volume deployment would need a bounded or indexed dedupe store. This is recorded as unresolved capacity work (RC-15) rather than hidden.
- No multi-process contention test was run beyond the lock's own behavior, and no 10k-property end-to-end cycle was run. The full suite and the deployment canary are the integration evidence.
- Latency percentiles for real inbound detection require live mailbox timestamps and were not measured. The synthetic benchmark of the decision layer is not a p50/p95/p99 production result.
