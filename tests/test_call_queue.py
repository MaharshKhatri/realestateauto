import json
from dataclasses import asdict
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from engine.call_queue import (
    QUEUE_CAP,
    CallCandidate,
    CallQueueStore,
    CallReason,
    DealMath,
    NotificationRouter,
    Tier,
    render_daily_call_sheet,
)

NOW = datetime(2026, 12, 3, 13, 0, tzinfo=UTC)  # 08:00 ET


def deal_math() -> DealMath:
    return DealMath(
        arv=Decimal(285000),
        repairs=Decimal(62000),
        buyer_costs=Decimal(8000),
        target_assignment_fee=Decimal(10000),
        seller_price=Decimal(149900),
    )


def router_for(tmp_path):
    pushes = []
    digests = []
    store = CallQueueStore(tmp_path, clock=lambda: NOW)
    router = NotificationRouter(
        queue_store=store,
        push_now=pushes.append,
        digest_sink=digests.append,
        clock=lambda: NOW,
    )
    return router, store, pushes, digests


def competing_event(**overrides):
    event = {
        "event_id": "evt-competing-1",
        "type": "agent_reply",
        "deal_id": "synthetic-deal-001",
        "property_address": "123 Example St, Columbus, OH 43215",
        "contact_name": "Alex Agent",
        "phone": "(614) 555-0101",
        "competing_offer_deadline": (NOW + timedelta(hours=23)).isoformat(),
        "estimated_fee": "12000",
        "probability_of_close": "0.60",
        "deal_math": asdict(deal_math()),
        "script_context": {
            "offer": "$119,500.00",
            "max_allowable_offer": "$119,500.00",
            "close_date": "January 15, 2027",
        },
    }
    event.update(overrides)
    return event


def test_tier_one_is_a_closed_set(tmp_path):
    router, _, pushes, digests = router_for(tmp_path)
    assert router.route({"type": "system_down", "message": "worker down"}).tier == Tier.TIER_1_PUSH_NOW
    assert router.route({"type": "disk_critical", "message": "disk 97%"}).tier == Tier.TIER_1_PUSH_NOW
    assert router.route({"type": "emd_kill_switch_day7_8", "business_day": 6}).tier == Tier.TIER_3_AUTONOMOUS_DIGEST
    assert router.route({"type": "emd_kill_switch_day7_8", "business_day": 7}).tier == Tier.TIER_1_PUSH_NOW
    assert router.route({"type": "emd_kill_switch_day7_8"}).tier == Tier.TIER_3_AUTONOMOUS_DIGEST
    assert len(pushes) == 3
    assert digests[-1]["reason"] == "invalid_emd_business_day"


def test_routine_reply_and_call_now_never_push_or_queue(tmp_path):
    router, store, pushes, digests = router_for(tmp_path)
    for kind in ("routine_reply", "call_now", "attachment", "price_cut"):
        result = router.route({"type": kind, "event_id": kind})
        assert result.tier == Tier.TIER_3_AUTONOMOUS_DIGEST
    assert pushes == []
    assert len(digests) == 4
    assert store.load_queue()["count"] == 0


def test_competing_offer_under_24_hours_queues_with_ev_and_script(tmp_path):
    router, store, pushes, digests = router_for(tmp_path)
    result = router.route(competing_event())
    assert result.tier == Tier.TIER_2_DAILY_CALL_QUEUE
    assert result.expected_value == Decimal("14400.00")
    assert pushes == []
    assert digests == []
    queue = store.load_queue()
    assert queue["count"] == 1
    item = queue["items"][0]
    assert item["phone"] == "+16145550101"
    assert item["deal_math"]["buyer_ceiling"] == "129500.00"
    assert item["deal_math"]["max_allowable_offer"] == "119500.00"

    sheet = render_daily_call_sheet("2026-12-03", state_dir=tmp_path)
    assert "+16145550101" in sheet
    assert "$119,500.00" in sheet
    assert "competing_offer_fast_close" in sheet
    assert "09:00–09:12 ET" in sheet
    assert (tmp_path / "daily_call_sheet_2026-12-03.md").exists()


def test_deadline_outside_24_hours_stays_autonomous(tmp_path):
    router, store, _, digests = router_for(tmp_path)
    event = competing_event(
        competing_offer_deadline=(NOW + timedelta(hours=25)).isoformat()
    )
    result = router.route(event)
    assert result.tier == Tier.TIER_3_AUTONOMOUS_DIGEST
    assert store.load_queue()["count"] == 0
    assert digests


def test_dedupe_by_canonical_deal_and_phone(tmp_path):
    router, store, _, _ = router_for(tmp_path)
    router.route(competing_event())
    router.route(
        competing_event(
            event_id="evt-competing-2",
            phone="+1 614-555-0101",
            notes="Second observation of the same deadline",
        )
    )
    queue = store.load_queue()
    assert queue["count"] == 1
    ledger = json.loads((tmp_path / "call_candidates.json").read_text())
    assert len(ledger["candidates"]) == 1
    assert "Second observation" in ledger["candidates"][0]["notes"]


def test_queue_is_hard_capped_at_top_25_by_ev(tmp_path):
    store = CallQueueStore(tmp_path, clock=lambda: NOW)
    for index in range(30):
        candidate = CallCandidate(
            deal_id=f"synthetic-{index:02d}",
            phone=f"+1614555{index:04d}",
            contact_name=f"Contact {index}",
            property_address=f"{index} Example Ave, Columbus, OH",
            reason=CallReason.PHONE_REQUESTED,
            estimated_fee=Decimal(1000 + index),
            probability_of_close=Decimal("0.50"),
            deal_math=deal_math(),
            created_at=NOW,
        )
        store.enqueue(candidate)
    queue = store.load_queue()
    assert queue["cap"] == QUEUE_CAP == 25
    assert queue["count"] == 25
    assert queue["eligible_count"] == 30
    assert queue["overflow_count"] == 5
    fees = [Decimal(item["estimated_fee"]) for item in queue["items"]]
    assert fees == sorted(fees, reverse=True)
    assert min(fees) == Decimal(1005)
    assert len(queue["items"]) == 25


def test_mark_completed_removes_candidate_from_recompiled_queue(tmp_path):
    router, store, _, _ = router_for(tmp_path)
    result = router.route(competing_event())
    store.mark_completed(result.dedupe_key, outcome="terms accepted")
    assert store.load_queue()["count"] == 0
    ledger = json.loads((tmp_path / "call_candidates.json").read_text())
    assert ledger["candidates"][0]["status"] == "completed"


def test_cap_cannot_be_raised_by_configuration(tmp_path):
    small_store = CallQueueStore(tmp_path / "small", cap=3)
    assert small_store.cap == 3
    with pytest.raises(ValueError):
        CallQueueStore(tmp_path, cap=50)


def test_event_type_only_triggers_are_supported(tmp_path):
    router, store, _, _ = router_for(tmp_path)
    base = {
        "deal_id": "type-trigger-deal",
        "property_address": "55 Type Trigger Rd, Columbus, OH",
        "phone": "+16145550999",
        "contact_name": "Type Trigger",
        "estimated_fee": "9000",
        "probability_of_close": "0.5",
        "deal_math": asdict(deal_math()),
    }
    phone_result = router.route({**base, "type": "counterparty_phone_requested"})
    assert phone_result.tier == Tier.TIER_2_DAILY_CALL_QUEUE
    access_result = router.route(
        {
            **base,
            "type": "agent_requires_verbal_walkthrough",
            "active_buyer_id": "synthetic-buyer-1",
            "deal_id": "type-trigger-access",
        }
    )
    assert access_result.tier == Tier.TIER_2_DAILY_CALL_QUEUE
    title_result = router.route(
        {
            **base,
            "type": "emd_wire_bottleneck",
            "deal_id": "type-trigger-title",
        }
    )
    assert title_result.tier == Tier.TIER_2_DAILY_CALL_QUEUE
    assert store.load_queue()["count"] == 3


def test_future_candidate_does_not_overwrite_active_sheet(tmp_path):
    router, store, _, _ = router_for(tmp_path)
    router.route(competing_event())
    tomorrow = (NOW + timedelta(days=1)).date().isoformat()
    future = competing_event(
        event_id="future-candidate",
        deal_id="future-deal",
        phone="+16145550888",
        queue_date=tomorrow,
    )
    router.route(future)
    assert store.load_queue()["date"] == "2026-12-03"
    assert store.load_queue()["count"] == 1
    tomorrow_queue = store.compile_daily_queue(tomorrow)
    assert tomorrow_queue["date"] == tomorrow
    # Today's uncompleted candidate carries forward alongside the future one.
    assert tomorrow_queue["count"] == 2
    assert {item["deal_id"] for item in tomorrow_queue["items"]} == {
        "synthetic-deal-001",
        "future-deal",
    }


def test_push_sink_revalidates_emd_business_day(tmp_path):
    from scripts.autonomy_hooks import make_ntfy_push_sink

    published = []
    sink = make_ntfy_push_sink(lambda **payload: published.append(payload))
    sink({"type": "system_down", "title": "down", "message": "worker"})
    assert len(published) == 1
    with pytest.raises(PermissionError):
        sink(
            {
                "type": "emd_kill_switch_day7_8",
                "title": "bad",
                "message": "bad",
                "data": {"business_day": 6},
            }
        )
    with pytest.raises(PermissionError):
        sink(
            {
                "type": "emd_kill_switch_day7_8",
                "title": "missing day",
                "message": "bad",
                "data": {},
            }
        )
    with pytest.raises(PermissionError):
        sink({"type": "routine_reply", "title": "bad", "message": "bad"})


def test_legacy_labels_do_not_gain_privileges():
    from scripts.autonomy_hooks import normalize_legacy_event

    call_now = normalize_legacy_event({"type": "[CALL-NOW]", "deal_id": "x"})
    assert call_now["type"] == "legacy_call_now"
    assert call_now["legacy_type"] == "[CALL-NOW]"
    emd = normalize_legacy_event(
        {"type": "emd_kill_switch", "business_day": 8}
    )
    assert emd["type"] == "emd_kill_switch_day7_8"
    early_emd = normalize_legacy_event(
        {"type": "emd_kill_switch", "business_day": 5}
    )
    assert early_emd["type"] == "emd_kill_switch"


def test_max_offer_override_can_lower_but_not_raise_formula():
    formula = DealMath(
        arv=Decimal(285000),
        repairs=Decimal(62000),
        buyer_costs=Decimal(8000),
        target_assignment_fee=Decimal(10000),
        max_offer_override=Decimal(200000),
    )
    assert formula.max_allowable_offer == Decimal("119500.00")
    lowered = DealMath(
        arv=Decimal(285000),
        repairs=Decimal(62000),
        buyer_costs=Decimal(8000),
        target_assignment_fee=Decimal(10000),
        max_offer_override=Decimal(110000),
    )
    assert lowered.max_allowable_offer == Decimal("110000.00")
    no_arv = DealMath(max_offer_override=Decimal(80000))
    assert no_arv.max_allowable_offer == Decimal("80000.00")


def test_script_context_cannot_override_canonical_math_or_deadline(tmp_path):
    router, _, _, _ = router_for(tmp_path)
    event = competing_event(
        script_context={
            "sender_name": "Avery Stone",
            "sender_legal_name": "Northline Residential Partners LLC",
            "close_date": "January 15, 2027",
            "offer": "$999,999",
            "max_allowable_offer": "$999,999",
            "competing_deadline": "a stale deadline",
        }
    )
    router.route(event)
    sheet = render_daily_call_sheet("2026-12-03", state_dir=tmp_path)
    assert "$999,999" not in sheet
    assert "a stale deadline" not in sheet
    assert "$119,500.00" in sheet
    assert "Script input required: offer" not in sheet
    assert "Script input required: max_allowable_offer" not in sheet


def test_refusal_and_phone_insistence_aliases_are_factual_triggers(tmp_path):
    router, store, _, _ = router_for(tmp_path)
    base = {
        "deal_id": "alias-deal-1",
        "property_address": "10 Alias Rd, Columbus, OH",
        "phone": "+16145550111",
        "contact_name": "Alias Contact",
        "deal_math": asdict(deal_math()),
    }
    assert router.route({**base, "type": "reply", "refuses_email": True}).tier == Tier.TIER_2_DAILY_CALL_QUEUE
    assert (
        router.route(
            {
                **base,
                "deal_id": "alias-deal-2",
                "type": "reply",
                "counterparty_insists_phone": True,
            }
        ).tier
        == Tier.TIER_2_DAILY_CALL_QUEUE
    )
    assert store.load_queue()["count"] == 2


def test_jsonl_digest_sink_is_durable_and_append_only(tmp_path):
    from scripts.autonomy_hooks import make_jsonl_digest_sink

    path = tmp_path / "digest" / "tier3.jsonl"
    sink = make_jsonl_digest_sink(path)
    sink({"event": "first", "sequence": 1})
    sink({"event": "second", "sequence": 2})
    rows = [json.loads(line) for line in path.read_text().splitlines()]
    assert [row["sequence"] for row in rows] == [1, 2]


def test_completed_candidate_is_not_reopened_by_duplicate_event(tmp_path):
    router, store, _, _ = router_for(tmp_path)
    result = router.route(competing_event())
    store.mark_completed(result.dedupe_key, outcome="seller accepted")
    router.route(
        competing_event(
            event_id="evt-after-completion",
            notes="Duplicate delivery after completion",
        )
    )
    ledger = json.loads((tmp_path / "call_candidates.json").read_text())
    assert len(ledger["candidates"]) == 1
    assert ledger["candidates"][0]["status"] == "completed"
    assert store.load_queue()["count"] == 0


def test_expired_competing_offer_is_not_carried_into_next_call_block(tmp_path):
    router, store, _, _ = router_for(tmp_path)
    router.route(competing_event())
    tomorrow = NOW + timedelta(days=1)
    queue = store.compile_daily_queue("2026-12-04", now=tomorrow)
    assert queue["count"] == 0
    assert queue["eligible_count"] == 0


def test_string_missing_fact_and_unknown_script_key_are_safe(tmp_path):
    router, store, _, digests = router_for(tmp_path)
    event = competing_event(missing_facts="One exact missing fact")
    router.route(event)
    item = store.load_queue()["items"][0]
    assert "One exact missing fact" in item["missing_facts"]
    assert list(item["missing_facts"]).count("One exact missing fact") == 1
    result = router.route(competing_event(script_key="not_a_real_script"))
    assert result.tier == Tier.TIER_3_AUTONOMOUS_DIGEST
    assert "call_candidate_rejected" in result.reason
    assert digests[-1]["error"]


def test_negative_offer_inputs_are_rejected():
    with pytest.raises(ValueError):
        DealMath(arv=Decimal(200000), seller_price=Decimal(-1))
    with pytest.raises(ValueError):
        DealMath(arv=Decimal(200000), offer=Decimal(-1))


def test_non_finite_decimal_values_fall_back_safely():
    from engine.call_queue import money

    assert DealMath(arv="NaN").arv == Decimal(0)
    assert DealMath(arv="Infinity").arv == Decimal(0)
    assert money("NaN") == "$0.00"
