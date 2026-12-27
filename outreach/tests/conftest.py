import socket
from contextlib import closing

import pytest

from outreach.benchmark import START
from outreach.store import open_store


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    def denied(*args, **kwargs):
        raise AssertionError("External network in offline test")

    monkeypatch.setattr(socket, "create_connection", denied)
    monkeypatch.setattr(socket, "getaddrinfo", denied)


@pytest.fixture
def db(tmp_path):
    with closing(open_store(tmp_path / "test.db", create=True)) as conn:
        yield conn


@pytest.fixture
def params():
    return {
        "mailboxes": [
            {
                "id": "primary" if i == 0 else "pool" + str(i),
                "address": f"sender{i}@example.invalid",
                "historical_daily_cap": 0 if i == 0 else 26,
                "operator_hold": i == 0,
            }
            for i in range(11)
        ],
        "telnyx": {
            "number": "+12025550199",
            "profile_id": "00000000-0000-4000-8000-000000000123",
            "public_key": "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA=",
            "webhook": "https://example.invalid/hooks",
            "name": "fixture",
            "reported_balance_cents": 100,
            "monthly_cap_cents": None,
        },
    }


@pytest.fixture
def decision():
    end = START + 86400 * 60
    return {
        "id": "case1",
        "revision": 1,
        "endpoint": "test@example.invalid",
        "channel": "email",
        "party": "a",
        "property_id": "unit-A",
        "thread": "thread1",
        "transaction": "t1",
        "role": "seller",
        "source": "fixture",
        "market": "Toledo",
        "evidence": "f1",
        "zone": "America/New_York",
        "purpose": "nonbinding_inquiry",
        "permission_evidence": "p1",
        "verification_evidence": "v1",
        "identity_verified": True,
        "business_reviewed": True,
        "permitted_use": True,
        "contact_verified": True,
        "restrictions_checked": True,
        "dnc_clean": True,
        "channel_authorized": True,
        "restrictions": [],
        "open_conflicts": [],
        "approval": "reviewed",
        "created": START,
        "expires": end,
        "permission_until": end,
        "verification_until": end,
        "dnc_until": end,
        "identity_conflict": False,
        "organization": "fixture llc",
        "related_parties": [],
        "mailbox": "pool1",
    }
