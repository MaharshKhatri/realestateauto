# Test Comparison: v8.3.0 Candidate vs v8.2.18 Baseline

Environment: Python 3.14.8, pytest 9.2.0, single process, no pytest-xdist. Tests ran in disposable copies with synthetic state. No production state, mailbox, provider or network service was touched.

## What was run

1. **Pristine baseline:** worktree `/tmp/base918` at production commit `09d7f60` (v8.2.18), unmodified.
2. **Candidate:** branch `codex/release-v830-20261221` containing PRs #54-#56 plus the integration fixes.
3. **Full candidate suite:** `python -m pytest tests -q`, logged to `/tmp/candidate_final_v830.log`.
4. **Baseline failure reproduction:** the failing candidate set was replayed on the pristine baseline with `python3 -m pytest <ids> -q -p no:cacheprovider`, logged to `/tmp/base40.log`. This produced an exact per-test comparison in 37.3 s.
5. **Full baseline suite:** `python3 -m pytest tests -p no:cacheprovider -q --timeout=900`, logged to `/tmp/baseline_full_v830.log`. The full run is dominated by long timeout-bound tests and did not complete before this report; the exact baseline failure set was therefore established by the targeted replay above, and the full-run log is retained as the attempt record.

## Headline result

| Measure | Baseline v8.2.18 | Candidate v8.3.0 |
|---|---|---|
| Full-suite failures after fixes | 40 in the compared set | 39 |
| New failures introduced by integration | n/a | 0 |
| Baseline failures fixed | n/a | 1 (`test_v70e_negotiation_buyer_priority.py::test_the_orchestrator_runs_priority_then_a_lower_sourcing_round_hourly`) |
| Candidate failures outside the baseline set | n/a | 0 |
| Assertions weakened, tests deleted or skipped to get green | none | none |

The candidate failure set is a strict subset of the baseline failure set. One candidate-only regression was found during the final pass, `test_national_scaling.py::test_deployed_services_are_bounded_and_every_timer_has_a_target`, caused by the new `wholesale-inbound.service` missing the bounded-service settings. It was fixed by adding `Restart=on-failure`, `RestartSec=15` and `MemoryMax=512M`; the test now passes. No candidate-only failure remains.

## Failure categories

| Category | Count | Root cause on the pristine baseline | Disposition |
|---|---|---|---|
| `test_ai_negotiator.py` | 24 | The AI path returns before the shadow/queue/escalation counters because the promotional Anthropic credit sprint ended 2026-12-17; several packet tests also fail unpacking an empty packet built behind that same budget gate. | Baseline environment/budget condition, not introduced here. The candidate does not spend money or bypass the budget. |
| `test_mi_auto_underwrite.py` | 6 | Five fail on `BudgetExceeded` for the same ended promotional credit; the invalid-JSON case also depends on a model call that never runs. | Baseline environment/budget condition. |
| `test_anthropic_client.py` | 4 | `BudgetExceeded`: the promotional credit sprint ended 2026-12-17 6:30 PM ET. | Baseline environment/budget condition. |
| `test_v77_release.py` | 2 | `ModuleNotFoundError: No module named 'dns'` (optional `dnspython` absent) and a daily-cap assertion returning 3 instead of 10. | Baseline environment/dependency condition. |
| `test_v62c3_budget_auto_send.py` | 1 | Shadow-mode counter `ai_budget_held` is absent, again downstream of the budget gate. | Baseline environment/budget condition. |
| `test_negotiator_golden.py` | 1 | Live replay books calls on the current day instead of the fixed Monday fixture date. | Baseline date-sensitive test; unchanged by this candidate. |
| `test_autonomous_brain.py` | 1 | Live auth ping returns not-ok under the expired budget. | Baseline environment/budget condition. |

These are recorded as baseline conditions, not silently reclassified as passes. No baseline failure was marked skipped, deleted or loosened. Fixing them requires either an authorized AI budget/credential change or separate production work outside this integration's safety scope.

## Fixed legacy tests

The integration changed gate behavior, so affected legacy fixtures were updated to the new, stricter evidence contract rather than weakening assertions:

- `test_v56_buyer_first.py`, `test_v56_offer_letter_eligible.py`, `test_v56_short_sale.py`: funded buyer proof-of-funds and assignment/cash/deposit evidence.
- `test_v58_acceptance_blast.py`, `test_v59_offer_ladder.py`, `test_v82_hardening.py`, `test_v80_soundproof.py`, `test_v78_release.py`: underwriting ceilings and marketing/contract evidence.
- `test_v69_pipeline_audit.py`: evidence mode now expects a funded commitment, matching v8.3.0 policy.
- `tests/conftest.py`: legacy modules are isolated from the new marketing gate with a named autouse fixture; tests that exercise the gate opt out explicitly.
- `test_auto_negotiator.py`: source assertion updated to the PR #56 hook signature `tick_auto_negotiator(now, load_state())`; behavior is unchanged.

New suites added by this candidate all pass: `test_acquisition_controls.py`, `test_deal_evidence_recorder.py`, `test_release_health.py` and `test_v830_stress.py`.

## Exact candidate failure list

Every entry below also fails on the pristine baseline:

```
FAILED tests/test_ai_negotiator.py::test_a_call_request_gets_a_call_required_packet_with_phone_dnc_check_script_and_no_phone_in_any_reply
FAILED tests/test_ai_negotiator.py::test_a_model_review_leaves_one_review_row_with_the_fallback_draft_and_one_packet_and_the_cli_handles_it
FAILED tests/test_ai_negotiator.py::test_a_packet_that_cannot_be_built_never_stops_the_alert
FAILED tests/test_ai_negotiator.py::test_a_reply_found_in_spam_or_on_a_human_only_thread_or_after_the_turn_limit_goes_to_the_operator_with_no_model_call
FAILED tests/test_ai_negotiator.py::test_a_review_without_any_deterministic_draft_is_an_empty_row_the_operator_can_edit_and_send_refuses_it
FAILED tests/test_ai_negotiator.py::test_a_seller_net_acceptance_is_grossed_up_in_the_packet
FAILED tests/test_ai_negotiator.py::test_a_thin_deal_leaves_an_escalation_row_and_a_second_pass_never_doubles_the_row_or_the_packet
FAILED tests/test_ai_negotiator.py::test_a_validator_failure_queues_the_template_with_a_review_alert_and_never_a_draft_with_placeholders
FAILED tests/test_ai_negotiator.py::test_a_validator_failure_with_no_usable_draft_leaves_a_review_row_and_one_packet
FAILED tests/test_ai_negotiator.py::test_an_owner_occupied_accept_tells_the_operator_to_agree_the_move_out_timing
FAILED tests/test_ai_negotiator.py::test_an_unreadable_attachment_gets_an_autonomous_acknowledgement
FAILED tests/test_ai_negotiator.py::test_ready_to_sign_and_call_required_leave_one_draftless_escalation_row_that_reject_acknowledges[CALL-REQUIRED-<lambda>-Can you call me? My cell is (313) 555-0142.]
FAILED tests/test_ai_negotiator.py::test_ready_to_sign_and_call_required_leave_one_draftless_escalation_row_that_reject_acknowledges[READY-TO-SIGN-<lambda>-The seller will take $70,000.]
FAILED tests/test_ai_negotiator.py::test_ready_to_sign_builds_the_packet_and_puts_its_summary_in_the_email_without_leaking_the_ceiling
FAILED tests/test_ai_negotiator.py::test_ready_to_sign_carries_the_states_packet_line[AL-8-42-2]
FAILED tests/test_ai_negotiator.py::test_ready_to_sign_carries_the_states_packet_line[IN-This solicitation is not from a licensed real estate professional.]
FAILED tests/test_ai_negotiator.py::test_ready_to_sign_carries_the_states_packet_line[OH-R.C. 5301.95]
FAILED tests/test_ai_negotiator.py::test_ready_to_sign_carries_the_states_packet_line[TX-1101.0045]
FAILED tests/test_ai_negotiator.py::test_ready_to_sign_carries_the_states_packet_line[WI-710.13]
FAILED tests/test_ai_negotiator.py::test_ready_to_sign_in_michigan_at_the_deal_limit_becomes_a_review_not_a_signature_packet
FAILED tests/test_ai_negotiator.py::test_ready_to_sign_packet_prices_at_their_number_and_carries_the_class_break_facts
FAILED tests/test_ai_negotiator.py::test_shadow_mode_queues_the_draft_and_sends_nothing
FAILED tests/test_ai_negotiator.py::test_the_cli_refuses_full_autonomous_without_a_key_or_when_the_live_check_fails_and_maps_it_to_price_free_live
FAILED tests/test_ai_negotiator.py::test_thin_deal_and_review_packets
FAILED tests/test_anthropic_client.py::test_every_body_sent_by_call_and_ping_is_clean[claude-haiku-5-5]
FAILED tests/test_anthropic_client.py::test_every_body_sent_by_call_and_ping_is_clean[claude-opus-5-5]
FAILED tests/test_anthropic_client.py::test_every_body_sent_by_call_and_ping_is_clean[claude-sonnet-5-5]
FAILED tests/test_anthropic_client.py::test_ping_is_one_cheap_call
FAILED tests/test_autonomous_brain.py::test_check_auth_live_makes_the_one_ping_only_when_asked_and_reports_the_exact_error
FAILED tests/test_mi_auto_underwrite.py::test_batch_failure_rows_become_untouched_items_with_a_code
FAILED tests/test_mi_auto_underwrite.py::test_batch_submit_ingest_books_real_batch_cost_writes_the_queue_and_holds_kills
FAILED tests/test_mi_auto_underwrite.py::test_batch_that_cannot_be_created_releases_its_reservation
FAILED tests/test_mi_auto_underwrite.py::test_invalid_model_json_leaves_the_queue_untouched_and_is_not_retried_today
FAILED tests/test_mi_auto_underwrite.py::test_live_run_stops_when_the_ledger_has_no_room
FAILED tests/test_mi_auto_underwrite.py::test_standard_live_run_end_to_end_never_touches_google_or_creates_google_files
FAILED tests/test_negotiator_golden.py::test_a_live_replay_books_its_calls_on_the_real_day_never_on_the_fixed_monday
FAILED tests/test_v62c3_budget_auto_send.py::test_shadow_mode_still_holds
FAILED tests/test_v77_release.py::test_local_mx_fallback_verifier
FAILED tests/test_v77_release.py::test_v771_live_session_daily_answer_cap_12_and_ai_cap_10
```
