import pytest

from outreach import policy as p
from outreach import promotion as pr
from outreach.benchmark import START


def evidence(now, n=150):
    return {
        "as_of": now,
        "canary_hash": "test",
        "evidence_ref": "audit-1",
        **dict.fromkeys(pr.COUNTERS, 0),
        "reviews": [
            {
                "thread_id": str(i),
                "reviewer": "A",
                "grounded": True,
                "tone": True,
                "one_ask": True,
                "no_invention": True,
                "next_step": True,
            }
            for i in range(n)
        ],
    }


def test_separate_capacities():
    assert p.DISPATCH == {"email": 1000, "sms": 50}
    assert [p.warm(i, "gmail.com") for i in range(1, 6)] == [60, 85, 110, 135, 150]
    assert [p.warm(i, "example.org") for i in range(1, 6)] == [60, 85, 110, 125, 125]
    assert p.domain_limit("gmail.com") + 3 * p.DOMAIN == 1350
    assert p.SUPPLY == {"email": 600, "sms": 100}
    assert p.depth("email", 6000)["band"] == "ok"
    assert p.depth("sms", 499)["band"] == "below_floor"
    for n, label in [(5, "warn"), (3, "critical"), (1, "page")]:
        assert p.depth("sms", n * 50)["band"] == label


def test_funding():
    assert p.runway(51480000)["pass"] and p.runway(42000000)["pass"]
    assert not p.runway(41999999)["pass"]
    assert p.runway(41000000)["shortfall_micro_usd"] == 1000000
    assert not p.runway(None)["pass"]


@pytest.mark.parametrize(
    "condition",
    [*pr.COUNTERS, "age", "delivery", "missing", "stale", "batch", "missing_ref"],
)
def test_fast_failures(condition):
    r = evidence(START)
    if condition in pr.COUNTERS:
        r[condition] = 1
    if condition == "missing":
        r.pop("duplicates")
    if condition == "stale":
        r["as_of"] -= 3601
    if condition == "batch":
        r["canary_hash"] = "another"
    if condition == "missing_ref":
        r["evidence_ref"] = ""
    with pytest.raises(ValueError):
        pr.decide(
            23.99 if condition == "age" else 24,
            48 if condition == "delivery" else 49,
            "test",
            r,
            START,
        )


def test_fast_evidence():
    r = evidence(START)
    assert pr.decide(24, 49, "test", r, START) == "fast"
    for row in r["reviews"][:15]:
        row["tone"] = False
    assert pr.score(r["reviews"], 150)[0]["passed"] == 135
    r["reviews"][15]["tone"] = False
    with pytest.raises(ValueError):
        pr.score(r["reviews"], 150)
    with pytest.raises(ValueError):
        pr.score(evidence(START, 149)["reviews"], 150)


@pytest.mark.parametrize(
    "body,expected",
    [
        ("A" * 160, 1),
        ("A" * 161, 2),
        ("^" * 81, 2),
        ("買" * 70, 1),
        ("買" * 71, 2),
        ("🏡" * 36, 2),
    ],
)
def test_segment_cost(body, expected):
    from outreach.eligibility import measure

    assert measure(body)["segments"] == expected


def test_eligibility_without_discovery_flags(db, decision):
    from outreach import eligibility as e
    from outreach import queue

    d = {
        k: v
        for k, v in decision.items()
        if not k.startswith("permission")
        and k not in {"permitted_use", "channel_authorized"}
    }
    d.update(
        channel="sms",
        endpoint="+12025550102",
        body="Khatri Acquisitions, is 123 Example St still listed? Reply STOP to opt out",
    )
    assert queue.gate(db, d, d["endpoint"], START) is None
    e.check_recipient(db, d, "123 Example St", START)
    with pytest.raises(ValueError, match="notice"):
        e.check_recipient(
            db, d | {"body": d["body"].split("?")[0]}, "123 Example St", START
        )
    with pytest.raises(ValueError, match="property"):
        e.check_recipient(db, d, "124 Other St", START)
    with pytest.raises(ValueError, match="sender"):
        e.check_recipient(
            db, d | {"body": "Hello, " + d["body"]}, "123 Example St", START
        )
    with pytest.raises(ValueError, match="MX"):
        e.content(
            "email",
            "test@example.org",
            d["body"],
            "123 Example St",
            mx=lambda domain: False,
        )
    with pytest.raises(ValueError, match="syntax"):
        e.content(
            "email",
            "bad..email@example.org",
            d["body"],
            "123 Example St",
            mx=lambda domain: True,
        )
