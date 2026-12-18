"""v8.2.13: an operator-only list that existed and then went missing refuses every automated send (it used to read as "nobody
protected"). A list that never existed is still empty, and {} empties it on purpose."""
import json

import pytest


@pytest.fixture
def lock(tmp_path, monkeypatch):
    from engine import send_lockdown
    monkeypatch.setenv("WHOLESALE_OPERATOR_ONLY", str(tmp_path / "operator_only.json"))
    monkeypatch.setenv("HAND_HANDLED_LOCK", "on")
    monkeypatch.setattr(send_lockdown, "ledger_hand_contacts", lambda fresh=False: frozenset())
    send_lockdown.reset()
    return send_lockdown, tmp_path / "operator_only.json"


def test_a_list_that_never_existed_is_empty(lock):
    sl, path = lock
    assert sl.load_operator_only() == {"emails": set(), "phones": set(), "domains": set()}
    assert sl.hand_reason("5550107777") == ""


def test_a_deleted_list_fails_closed_after_an_edit(lock):
    sl, path = lock
    sl.edit_operator_only("add", "5550107777")
    assert sl.hand_reason("5550107777")
    path.unlink()
    with pytest.raises(sl.OperatorOnlyUnreadable):
        sl.load_operator_only()
    assert sl.hand_reason("5550109999")                   # every automated send refused, not only the listed number


def test_a_moved_list_fails_closed_after_a_read(lock):
    sl, path = lock
    path.write_text(json.dumps({"phones": ["5550107777"]}), encoding="utf-8")
    sl.load_operator_only()
    path.rename(path.with_name("elsewhere.json"))
    with pytest.raises(sl.OperatorOnlyUnreadable):
        sl.load_operator_only()


def test_an_empty_object_empties_it_on_purpose(lock):
    sl, path = lock
    sl.edit_operator_only("add", "5550107777")
    path.write_text("{}", encoding="utf-8")
    assert sl.hand_reason("5550107777") == ""


def test_switch_off_restores_missing_means_empty(lock, monkeypatch):
    sl, path = lock
    sl.edit_operator_only("add", "5550107777")
    path.unlink()
    monkeypatch.setattr(sl, "MISSING_FAILS_CLOSED", False)
    assert sl.load_operator_only()["phones"] == set()
