from __future__ import annotations

import sqlite3
import time

import pytest
import requests

from engine import email_verifier as ev


class Resp:
    def __init__(self, data, code=200):
        self._d, self.status_code = data, code

    def json(self):
        return self._d


def setup(monkeypatch, tmp_path, keys=("MEV_API_KEY", "EMAILABLE_API_KEY", "CAMPAIGNKIT_API_KEY")):
    monkeypatch.setattr(ev, "load_dotenv", lambda: None)
    for k in ("MEV_API_KEY", "EMAILABLE_API_KEY", "CAMPAIGNKIT_API_KEY", "MILLIONVERIFIER_API_KEY"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("LEAD_SOURCING_STATE_DIR", str(tmp_path / "state"))      # MillionVerifier's checks are booked here, never in state/
    monkeypatch.setenv("LEAD_SOURCING_DB", str(tmp_path / "state" / "ledger.db"))
    monkeypatch.setattr(ev, "millionverifier_cap", lambda: 5)
    for k in keys:
        monkeypatch.setenv(k, "x")
    return tmp_path / "c.db"


def test_mev_integer_flags(monkeypatch, tmp_path):
    db = setup(monkeypatch, tmp_path)
    monkeypatch.setattr(requests, "get", lambda *a, **k: Resp({"Status": "Valid", "catch_all": 0, "Disposable_Domain": 0}))
    assert ev.verify("a@b.com", db)["verdict"] == ev.SAFE


def test_catch_all_and_invalid(monkeypatch, tmp_path):
    db = setup(monkeypatch, tmp_path)
    monkeypatch.setattr(requests, "get", lambda *a, **k: Resp({"Status": "Valid", "catch_all": 1, "Disposable_Domain": 0}))
    assert ev.verify("a@b.com", db)["verdict"] == ev.CATCH_ALL
    monkeypatch.setattr(requests, "get", lambda *a, **k: Resp({"Status": "Invalid", "catch_all": 0, "Disposable_Domain": "0"}))
    assert ev.verify("c@d.com", db)["verdict"] == ev.INVALID


def test_cache_hit(monkeypatch, tmp_path):
    db = setup(monkeypatch, tmp_path)
    calls = []
    monkeypatch.setattr(requests, "get", lambda *a, **k: calls.append(1) or Resp({"Status": "Valid", "catch_all": 0, "Disposable_Domain": 0}))
    ev.verify("a@b.com", db)
    r = ev.verify("A@b.com", db)
    assert r["cached"] and len(calls) == 1


def test_fallback_to_emailable(monkeypatch, tmp_path):
    db = setup(monkeypatch, tmp_path)

    def get(url, **k):
        if "myemailverifier" in url:
            return Resp({}, 429)
        return Resp({"state": "deliverable", "accept_all": False, "disposable": False})
    monkeypatch.setattr(requests, "get", get)
    r = ev.verify("a@b.com", db)
    assert (r["verdict"], r["provider"]) == (ev.SAFE, "emailable")


def test_fallback_to_campaignkit(monkeypatch, tmp_path):
    db = setup(monkeypatch, tmp_path)
    monkeypatch.setattr(requests, "get", lambda *a, **k: (_ for _ in ()).throw(requests.Timeout()))
    monkeypatch.setattr(requests, "post", lambda *a, **k: Resp({"results": [{"classifier": "valid", "score": 10, "description": []}]}))
    assert ev.verify("a@b.com", db)["provider"] == "campaignkit"


def test_exhausted_provider_falls_through_even_if_balance_cache_is_read_only(monkeypatch, tmp_path):
    from engine import free_lead_sourcing as fls
    db = setup(monkeypatch, tmp_path)
    def readonly(*args):
        raise sqlite3.OperationalError("read only")
    monkeypatch.setattr(fls, "_store", readonly)
    monkeypatch.setenv("EMAIL_VERIFY_ORDER", "myemailverifier,campaignkit,emailable")
    monkeypatch.setattr(requests, "get", lambda *a, **kw: Resp({}, 402))
    monkeypatch.setattr(requests, "post", lambda *a, **kw: Resp({"results":[{"classifier":"valid","score":10}]}))
    assert ev.verify("buyer@example.test", db)["provider"] == "campaignkit"


def test_fail_closed_and_not_cached(monkeypatch, tmp_path):
    db = setup(monkeypatch, tmp_path)
    boom = lambda *a, **k: (_ for _ in ()).throw(requests.ConnectionError())  # noqa: E731
    monkeypatch.setattr(requests, "get", boom)
    monkeypatch.setattr(requests, "post", boom)
    assert ev.verify("a@b.com", db)["verdict"] == ev.FAIL_CLOSED
    monkeypatch.setattr(requests, "get", lambda *a, **k: Resp({"Status": "Valid", "catch_all": 0, "Disposable_Domain": 0}))
    assert ev.verify("a@b.com", db)["verdict"] == ev.SAFE


# -- MillionVerifier, the fourth provider (2026-12-03) ---------------------------------------------------------------------------------
MV_KEY = "mvkey-SECRET-9999"
ALL_KEYS = ("MEV_API_KEY", "EMAILABLE_API_KEY", "CAMPAIGNKIT_API_KEY", "MILLIONVERIFIER_API_KEY")


def test_the_providers_keep_their_order_with_millionverifier_fourth():
    assert [(name, env) for name, env, _fn in ev.PROVIDERS] == [
        ("myemailverifier", "MEV_API_KEY"), ("emailable", "EMAILABLE_API_KEY"), ("campaignkit", "CAMPAIGNKIT_API_KEY"),
        ("millionverifier", "MILLIONVERIFIER_API_KEY")]


@pytest.mark.parametrize("body,verdict", [
    ({"result": "ok", "quality": "good"}, ev.SAFE), ({"result": "catch_all"}, ev.CATCH_ALL), ({"result": "unknown"}, ev.CATCH_ALL),
    ({"result": "invalid"}, ev.INVALID), ({"result": "disposable"}, ev.INVALID), ({"result": " OK "}, ev.SAFE)])
def test_millionverifier_results_map_to_the_four_verdicts(body, verdict):
    assert ev.classify_millionverifier(body) == verdict


@pytest.mark.parametrize("body", [{"result": "error", "error": "Insufficient credits", "credits": 0},
                                  {"result": "ok", "error": "Invalid API key"}, {"result": "pending"}, {}])
def test_a_millionverifier_error_or_an_unknown_result_falls_through(body):
    with pytest.raises(ev.ProviderError):
        ev.classify_millionverifier(body)


def mv_web(asked, *, balance=12, verify=None):
    """MEV refuses (429), Emailable times out, MillionVerifier answers its balance and the check."""
    def get(url, **k):
        asked.append(url.split("://", 1)[1])
        if "myemailverifier" in url:
            return Resp({}, 429)
        if "emailable" in url:
            raise requests.Timeout()
        if url.endswith("/credits"):
            return Resp({"credits": balance, "bulk_credits": 0, "renewing_credits": 0, "plan": 4})
        return Resp(verify or {"result": "ok", "quality": "good", "credits": 41})
    return get


def mv_used():
    from engine import free_lead_sourcing as fls
    return fls.used("millionverifier")


def test_millionverifier_answers_only_after_the_first_three_fail_and_is_cached(monkeypatch, tmp_path):
    db = setup(monkeypatch, tmp_path, keys=ALL_KEYS)
    asked: list[str] = []
    monkeypatch.setattr(requests, "get", mv_web(asked))
    monkeypatch.setattr(requests, "post", lambda *a, **k: Resp({}, 500))
    r = ev.verify("quinn.sample@example.com", db)
    assert (r["verdict"], r["provider"], r["cached"]) == (ev.SAFE, "millionverifier", False)
    assert asked == ["api.myemailverifier.com/api/validate_single.php", "api.emailable.com/v1/verify",
                     "api.millionverifier.com/api/v3/credits", "api.millionverifier.com/api/v3/"]
    assert mv_used() == 1                                              # the check was booked in the shared ledger
    monkeypatch.setattr(requests, "get", lambda *a, **k: (_ for _ in ()).throw(AssertionError("cached answers ask no one")))
    assert ev.verify("Quinn.Sample@example.com", db)["cached"] is True


def test_millionverifier_is_asked_only_with_a_balance_and_within_the_months_checks(monkeypatch, tmp_path):
    db = setup(monkeypatch, tmp_path, keys=("MILLIONVERIFIER_API_KEY",))
    asked: list[str] = []
    monkeypatch.setattr(requests, "get", mv_web(asked, balance=0))
    assert ev.verify("quinn.sample@example.com", db)["verdict"] == ev.FAIL_CLOSED
    assert ev.verify("robin.tester@example.com", db)["verdict"] == ev.FAIL_CLOSED
    assert asked == ["api.millionverifier.com/api/v3/credits"] and mv_used() == 0     # one balance read for the hour, no check
    monkeypatch.setattr(ev, "MV_BALANCE_DAYS", 0)                       # the hour is over: the balance is read again
    monkeypatch.setattr(ev, "millionverifier_cap", lambda: 1)
    asked.clear()
    monkeypatch.setattr(requests, "get", mv_web(asked, balance=12))
    assert ev.verify("quinn.sample@example.com", db)["provider"] == "millionverifier"
    assert ev.verify("robin.tester@example.com", db)["verdict"] == ev.FAIL_CLOSED    # this month's one check is spent
    assert asked.count("api.millionverifier.com/api/v3/") == 1 and mv_used() == 1


def test_millionverifier_is_skipped_when_the_ledger_cannot_book_the_check(monkeypatch, tmp_path):
    db = setup(monkeypatch, tmp_path, keys=("MILLIONVERIFIER_API_KEY",))
    (tmp_path / "not-a-db").mkdir()
    monkeypatch.setenv("LEAD_SOURCING_DB", str(tmp_path / "not-a-db"))   # a folder: nothing can be claimed
    asked: list[str] = []
    monkeypatch.setattr(requests, "get", mv_web(asked))
    assert ev.verify("quinn.sample@example.com", db)["verdict"] == ev.FAIL_CLOSED
    assert "api.millionverifier.com/api/v3/" not in asked


def test_millionverifier_without_credits_fails_closed_and_is_not_cached(monkeypatch, tmp_path):
    db = setup(monkeypatch, tmp_path, keys=("MILLIONVERIFIER_API_KEY",))
    monkeypatch.setattr(requests, "get", lambda *a, **k: Resp({"result": "error", "resultcode": 4, "error": "Insufficient credits", "credits": 0}))
    assert ev.verify("quinn.sample@example.com", db) == {"email": "quinn.sample@example.com", "verdict": ev.FAIL_CLOSED, "provider": None,
                                                         "cached": False}
    monkeypatch.setattr(requests, "get", lambda *a, **k: Resp({"result": "catch_all"}))
    assert ev.verify("quinn.sample@example.com", db)["verdict"] == ev.FAIL_CLOSED
    ev.note_balance("millionverifier", "x", 20)                # a top-up on the configured test credential
    assert ev.verify("quinn.sample@example.com", db)["verdict"] == ev.CATCH_ALL


def test_the_millionverifier_key_in_its_url_never_leaks_from_a_network_error(monkeypatch, tmp_path):
    db = setup(monkeypatch, tmp_path, keys=())
    monkeypatch.setenv("MILLIONVERIFIER_API_KEY", MV_KEY)
    boom = requests.ConnectionError(f"HTTPSConnectionPool: Max retries with url: /api/v3/?api={MV_KEY}&email=x")
    monkeypatch.setattr(requests, "get", lambda *a, **k: (_ for _ in ()).throw(boom))
    assert MV_KEY not in repr(ev.verify("quinn.sample@example.com", db))
    with pytest.raises(ev.ProviderError) as caught:
        ev._millionverifier("quinn.sample@example.com", MV_KEY)
    exc = caught.value
    assert MV_KEY not in f"{exc!s}{exc!r}" and exc.__cause__ is None and exc.__suppress_context__ is True


def test_remaining_credits_returns_only_the_number_and_never_raises(monkeypatch, tmp_path):
    setup(monkeypatch, tmp_path, keys=())
    monkeypatch.setenv("MILLIONVERIFIER_API_KEY", MV_KEY)
    monkeypatch.setenv("EMAILABLE_API_KEY", "emailable-SECRET-8888")
    seen = []

    def get(url, params=None, **k):
        seen.append((url, params))
        if "millionverifier" in url:
            return Resp({"credits": 12, "bulk_credits": 0, "renewing_credits": 0, "plan": 4})
        return Resp({"owner_email": "owner@example.com", "available_credits": 131})
    monkeypatch.setattr(requests, "get", get)
    assert ev.remaining_credits("millionverifier") == 12.0 and ev.remaining_credits("emailable") == 131.0
    assert seen == [("https://api.millionverifier.com/api/v3/credits", {"api": MV_KEY}),
                    ("https://api.emailable.com/v1/account", {"api_key": "emailable-SECRET-8888"})]
    assert ev.remaining_credits("campaignkit") is None and ev.remaining_credits("nobody") is None
    monkeypatch.setattr(requests, "get", lambda *a, **k: Resp({"error": "Invalid API key", "credits": 0}))
    assert ev.remaining_credits("millionverifier") is None
    monkeypatch.setattr(requests, "get", lambda *a, **k: (_ for _ in ()).throw(requests.ConnectionError(f"api={MV_KEY}")))
    assert ev.remaining_credits("millionverifier") is None
    monkeypatch.delenv("MILLIONVERIFIER_API_KEY")
    monkeypatch.setattr(requests, "get", lambda *a, **k: (_ for _ in ()).throw(AssertionError("no key: no request")))
    assert ev.remaining_credits("millionverifier") is None


# -- patient checks (2026-12-03): Emailable's 249, MyEmailVerifier's "could not tell", the raw-status cache -------------------------------
MEV_UNKNOWN = {"Status": "Unknown", "catch_all": 0, "Disposable_Domain": 0}
DELIVERABLE = {"state": "deliverable", "accept_all": False, "disposable": False}


class Web:
    """Scripted answers per provider ("mev", "emailable", "campaignkit", "mv", "mv_credits"): each a list served in order, the last one
    repeating; an exception in the list is raised. Every request is recorded as (provider, params)."""

    def __init__(self, **answers):
        self.answers = {k: list(v) for k, v in answers.items()}
        self.asked: list[tuple[str, dict]] = []

    def _serve(self, who, params):
        self.asked.append((who, dict(params or {})))
        queue = self.answers.get(who)
        if not queue:
            raise AssertionError(f"{who} was not expected to be asked")
        out = queue.pop(0) if len(queue) > 1 else queue[0]
        if isinstance(out, BaseException):
            raise out
        return out

    def get(self, url, params=None, **k):
        who = ("mev" if "myemailverifier" in url else "emailable" if "emailable" in url else
               "mv_credits" if url.endswith("/credits") else "mv" if "millionverifier" in url else "other")
        return self._serve(who, params)

    def post(self, url, json=None, **k):
        return self._serve("campaignkit", json)

    def who(self) -> list[str]:
        return [w for w, _ in self.asked]


def serve(monkeypatch, web: Web) -> Web:
    monkeypatch.setattr(requests, "get", web.get)
    monkeypatch.setattr(requests, "post", web.post)
    return web


def slept(monkeypatch) -> list[float]:
    waits: list[float] = []
    monkeypatch.setattr(ev, "SLEEP", waits.append)
    return waits


def cache_row(db, email):
    """(verdict, provider, checked_at, raw_status) as the cache keeps them: the verdict row from `verified` (its four columns) and the raw
    status from `verified_raw`, only when that row belongs to this very answer (the same provider and checked_at), else None."""
    con = sqlite3.connect(db)
    try:
        row = con.execute("SELECT verdict, provider, checked_at FROM verified WHERE email=?", (email,)).fetchone()
        if row is None:
            return None
        raw = con.execute("SELECT raw_status FROM verified_raw WHERE email=? AND provider=? AND checked_at=?", (email, row[1], row[2])).fetchone()
        return (*row, raw[0] if raw else None)
    finally:
        con.close()


def columns(db, table="verified"):
    con = sqlite3.connect(db)
    try:
        return [r[1] for r in con.execute(f"PRAGMA table_info({table})")]
    finally:
        con.close()


# The statements the sender ran before raw statuses were kept (HEAD c3c6354, engine/email_verifier.verify): a daemon still running that
# code (between a code-only sync and its restart, or after a rollback) opens and writes the same cache file BY POSITION.
OLD_CREATE = "CREATE TABLE IF NOT EXISTS verified (email TEXT PRIMARY KEY, verdict TEXT, provider TEXT, checked_at REAL)"
OLD_INSERT = "INSERT OR REPLACE INTO verified VALUES (?,?,?,?)"


def old_sender_writes(db, email, verdict, provider, at):
    con = sqlite3.connect(db)
    try:
        con.execute(OLD_CREATE)
        con.execute(OLD_INSERT, (email, verdict, provider, at))
        con.commit()
    finally:
        con.close()


def test_a_patient_check_asks_emailable_again_after_a_249_and_takes_its_answer(monkeypatch, tmp_path):
    db = setup(monkeypatch, tmp_path, keys=("EMAILABLE_API_KEY", "CAMPAIGNKIT_API_KEY"))
    waits = slept(monkeypatch)
    web = serve(monkeypatch, Web(emailable=[Resp({}, 249), Resp(DELIVERABLE)]))
    r = ev.verify("quinn.sample@example.com", db, patient=True)
    assert (r["verdict"], r["provider"], r["cached"]) == (ev.SAFE, "emailable", False)
    assert web.who() == ["emailable", "emailable"] and waits == [15.0]
    assert cache_row(db, "quinn.sample@example.com")[3] == "deliverable"


def test_a_plain_check_falls_through_on_a_249_exactly_as_before(monkeypatch, tmp_path):
    db = setup(monkeypatch, tmp_path, keys=("EMAILABLE_API_KEY", "CAMPAIGNKIT_API_KEY"))
    waits = slept(monkeypatch)
    web = serve(monkeypatch, Web(emailable=[Resp({}, 249), Resp(DELIVERABLE)],
                                 campaignkit=[Resp({"results": [{"classifier": "risky", "score": 7, "description": ["catchAll"]}]})]))
    r = ev.verify("quinn.sample@example.com", db)
    assert (r["verdict"], r["provider"], r["cached"]) == (ev.CATCH_ALL, "campaignkit", False)
    assert web.who() == ["emailable", "campaignkit"] and waits == []                 # one try, no wait: the send path is never slowed


def test_two_more_249s_wait_15_then_30_seconds_and_then_fall_through(monkeypatch, tmp_path):
    db = setup(monkeypatch, tmp_path, keys=("EMAILABLE_API_KEY", "CAMPAIGNKIT_API_KEY"))
    waits = slept(monkeypatch)
    web = serve(monkeypatch, Web(emailable=[Resp({}, 249)],
                                 campaignkit=[Resp({"results": [{"classifier": "valid", "score": 10, "description": []}]})]))
    r = ev.verify("quinn.sample@example.com", db, patient=True)
    assert (r["verdict"], r["provider"]) == (ev.SAFE, "campaignkit")
    assert web.who() == ["emailable"] * 3 + ["campaignkit"] and waits == [15.0, 30.0]


@pytest.mark.parametrize("status", ["Unknown", "Grey-listed", "greylisted", "Catch All"])
def test_a_plain_check_never_asks_a_second_provider_after_an_mev_catch_all(monkeypatch, tmp_path, status):
    db = setup(monkeypatch, tmp_path, keys=ALL_KEYS)
    web = serve(monkeypatch, Web(mev=[Resp({"Status": status, "catch_all": 0, "Disposable_Domain": 0})]))
    r = ev.verify("quinn.sample@example.com", db)
    assert (r["verdict"], r["provider"], r["cached"]) == (ev.CATCH_ALL, "myemailverifier", False) and web.who() == ["mev"]


def test_mev_unknown_then_emailable_deliverable_is_safe_only_when_patient(monkeypatch, tmp_path):
    db = setup(monkeypatch, tmp_path, keys=ALL_KEYS)
    web = serve(monkeypatch, Web(mev=[Resp(MEV_UNKNOWN)], emailable=[Resp(DELIVERABLE)]))
    plain = ev.verify("quinn.sample@example.com", db)
    assert (plain["verdict"], plain["provider"]) == (ev.CATCH_ALL, "myemailverifier") and web.who() == ["mev"]
    patient = ev.verify("robin.tester@example.com", db, patient=True)
    assert (patient["verdict"], patient["provider"], patient["cached"]) == (ev.SAFE, "emailable", False)
    assert web.who() == ["mev", "mev", "emailable"]
    assert cache_row(db, "quinn.sample@example.com")[1:4:2] == ("myemailverifier", "unknown")
    assert cache_row(db, "robin.tester@example.com")[1:4:2] == ("emailable", "deliverable")


def test_a_cached_mev_unknown_is_asked_about_once_by_a_patient_check(monkeypatch, tmp_path):
    """The live sender's plain check cached MyEmailVerifier's "unknown": the next patient check asks the others (never MEV again) and
    caches what they say; from then on it is an ordinary cache hit."""
    db = setup(monkeypatch, tmp_path, keys=ALL_KEYS)
    web = serve(monkeypatch, Web(mev=[Resp(MEV_UNKNOWN)], emailable=[Resp(DELIVERABLE)]))
    assert ev.verify("quinn.sample@example.com", db)["verdict"] == ev.CATCH_ALL
    r = ev.verify("quinn.sample@example.com", db, patient=True)
    assert (r["verdict"], r["provider"], r["cached"]) == (ev.SAFE, "emailable", False) and web.who() == ["mev", "emailable"]
    again = ev.verify("quinn.sample@example.com", db, patient=True)
    assert (again["verdict"], again["cached"]) == (ev.SAFE, True) and web.who() == ["mev", "emailable"]
    assert ev.verify("quinn.sample@example.com", db) == {"email": "quinn.sample@example.com", "verdict": ev.SAFE, "provider": "emailable",
                                                         "cached": True}


def test_with_no_second_opinion_an_mev_unknown_stays_catch_all_and_is_never_asked_about_again(monkeypatch, tmp_path):
    db = setup(monkeypatch, tmp_path, keys=("MEV_API_KEY", "EMAILABLE_API_KEY", "CAMPAIGNKIT_API_KEY"))
    web = serve(monkeypatch, Web(mev=[Resp({"Status": "Grey-listed", "catch_all": 0, "Disposable_Domain": 0})],
                                 emailable=[Resp({"state": "unknown", "accept_all": None, "disposable": False})],
                                 campaignkit=[Resp({}, 500)]))
    assert ev.verify("quinn.sample@example.com", db)["verdict"] == ev.CATCH_ALL                  # the sender's plain check
    stamp = cache_row(db, "quinn.sample@example.com")[2]
    r = ev.verify("quinn.sample@example.com", db, patient=True)
    assert (r["verdict"], r["provider"], r["cached"]) == (ev.CATCH_ALL, "myemailverifier", False)
    assert web.who() == ["mev", "emailable", "campaignkit"]                    # Emailable could not tell either: no second opinion
    assert cache_row(db, "quinn.sample@example.com")[1:] == ("myemailverifier", stamp, "grey-listed (rechecked)")   # its age kept
    assert ev.verify("quinn.sample@example.com", db, patient=True)["cached"] is True and len(web.asked) == 3          # once only


def test_a_fresh_patient_check_whose_second_provider_only_errors_is_cached_unmarked_and_asked_again_later(monkeypatch, tmp_path):
    """A provider that times out gave no second opinion: MEV's "could not tell" is cached as it is (CATCH_ALL, never safe), unmarked,
    so the next patient check asks the others again, once, and takes a real answer."""
    db = setup(monkeypatch, tmp_path, keys=("MEV_API_KEY", "EMAILABLE_API_KEY"))
    web = serve(monkeypatch, Web(mev=[Resp(MEV_UNKNOWN)], emailable=[requests.Timeout(), Resp(DELIVERABLE)]))
    r = ev.verify("quinn.sample@example.com", db, patient=True)
    assert (r["verdict"], r["provider"]) == (ev.CATCH_ALL, "myemailverifier") and web.who() == ["mev", "emailable"]
    assert cache_row(db, "quinn.sample@example.com")[1:4:2] == ("myemailverifier", "unknown")      # no "(rechecked)": nobody answered
    assert ev.verify("quinn.sample@example.com", db)["cached"] is True and len(web.asked) == 2      # the sender's plain check: a cache hit
    again = ev.verify("quinn.sample@example.com", db, patient=True)
    assert (again["verdict"], again["provider"], again["cached"]) == (ev.SAFE, "emailable", False)
    assert web.who() == ["mev", "emailable", "emailable"]                                         # MEV is never asked twice


@pytest.mark.parametrize("outage", [requests.ConnectionError("blip"), requests.Timeout(), Resp({}, 500), Resp({}, 429)])
def test_a_cached_mev_unknown_rechecked_while_the_others_only_error_is_left_as_it_was(monkeypatch, tmp_path, outage):
    """The reviewer's case: the sender's plain check cached MEV's "unknown"; a patient check runs during an Emailable / CampaignKit outage.
    Nobody answered, so the row stays exactly as it was (no "(rechecked)", its age kept) and the next patient check asks again."""
    db = setup(monkeypatch, tmp_path, keys=("MEV_API_KEY", "EMAILABLE_API_KEY", "CAMPAIGNKIT_API_KEY"))
    web = serve(monkeypatch, Web(mev=[Resp(MEV_UNKNOWN)], emailable=[outage, Resp(DELIVERABLE)], campaignkit=[outage, Resp({}, 500)]))
    assert ev.verify("quinn.sample@example.com", db)["verdict"] == ev.CATCH_ALL
    row = cache_row(db, "quinn.sample@example.com")
    assert row[1:4:2] == ("myemailverifier", "unknown")
    r = ev.verify("quinn.sample@example.com", db, patient=True)
    assert (r["verdict"], r["provider"]) == (ev.CATCH_ALL, "myemailverifier") and web.who() == ["mev", "emailable", "campaignkit"]
    assert cache_row(db, "quinn.sample@example.com") == row                                       # untouched: still "unknown", same age
    after = ev.verify("quinn.sample@example.com", db, patient=True)                               # the outage is over
    assert (after["verdict"], after["provider"], after["cached"]) == (ev.SAFE, "emailable", False)
    assert web.who() == ["mev", "emailable", "campaignkit", "emailable"]


def test_a_millionverifier_check_that_errors_is_no_second_opinion_either(monkeypatch, tmp_path):
    """MillionVerifier is claimed before it is asked (the ledger counts it); an error from it is still no answer, so the row isn't marked."""
    db = setup(monkeypatch, tmp_path, keys=("MEV_API_KEY", "MILLIONVERIFIER_API_KEY"))
    web = serve(monkeypatch, Web(mev=[Resp(MEV_UNKNOWN)], mv_credits=[Resp({"credits": 12})], mv=[Resp({}, 500)]))
    assert ev.verify("quinn.sample@example.com", db)["verdict"] == ev.CATCH_ALL
    row = cache_row(db, "quinn.sample@example.com")
    r = ev.verify("quinn.sample@example.com", db, patient=True)
    assert (r["verdict"], r["provider"]) == (ev.CATCH_ALL, "myemailverifier") and mv_used() == 1
    assert web.who()[-1] == "mv" and cache_row(db, "quinn.sample@example.com") == row


def test_a_cached_mev_unknown_with_nobody_else_to_ask_is_left_for_a_later_check(monkeypatch, tmp_path):
    db = setup(monkeypatch, tmp_path, keys=("MEV_API_KEY",))
    web = serve(monkeypatch, Web(mev=[Resp(MEV_UNKNOWN)]))
    r = ev.verify("quinn.sample@example.com", db, patient=True)                 # nobody after MEV: its answer stands, unmarked
    assert (r["verdict"], r["provider"], r["cached"]) == (ev.CATCH_ALL, "myemailverifier", False)
    row = cache_row(db, "quinn.sample@example.com")
    assert row[3] == "unknown"
    again = ev.verify("quinn.sample@example.com", db, patient=True)
    assert (again["verdict"], again["cached"]) == (ev.CATCH_ALL, True) and web.who() == ["mev"] and cache_row(db, "quinn.sample@example.com") == row
    monkeypatch.setenv("EMAILABLE_API_KEY", "x")                                # a second provider appears: now it is asked, once
    web.answers["emailable"] = [Resp(DELIVERABLE)]
    assert ev.verify("quinn.sample@example.com", db, patient=True)["verdict"] == ev.SAFE and web.who() == ["mev", "emailable"]


@pytest.mark.parametrize("second,verdict,provider,raw", [
    ({"state": "deliverable", "accept_all": True, "disposable": False}, ev.CATCH_ALL, "emailable", "accept_all"),
    ({"state": "risky", "accept_all": False, "disposable": False}, ev.CATCH_ALL, "emailable", "risky"),
    ({"state": "undeliverable", "accept_all": False, "disposable": False}, ev.INVALID, "emailable", "undeliverable")])
def test_a_second_providers_own_answer_decides_and_its_catch_all_is_never_overruled(monkeypatch, tmp_path, second, verdict, provider, raw):
    db = setup(monkeypatch, tmp_path, keys=ALL_KEYS)
    web = serve(monkeypatch, Web(mev=[Resp(MEV_UNKNOWN)], emailable=[Resp(second)],
                                 campaignkit=[Resp({"results": [{"classifier": "valid", "score": 10, "description": []}]})]))
    r = ev.verify("quinn.sample@example.com", db, patient=True)
    assert (r["verdict"], r["provider"]) == (verdict, provider) and web.who() == ["mev", "emailable"]     # CampaignKit never asked
    assert cache_row(db, "quinn.sample@example.com")[3] == raw


def test_a_real_mev_catch_all_is_never_asked_about_again_even_patiently(monkeypatch, tmp_path):
    db = setup(monkeypatch, tmp_path, keys=ALL_KEYS)
    web = serve(monkeypatch, Web(mev=[Resp({"Status": "Unknown", "catch_all": 1, "Disposable_Domain": 0})]))
    r = ev.verify("quinn.sample@example.com", db, patient=True)
    assert (r["verdict"], r["provider"]) == (ev.CATCH_ALL, "myemailverifier") and web.who() == ["mev"]
    assert cache_row(db, "quinn.sample@example.com")[3] == "catch all"
    assert ev.verify("quinn.sample@example.com", db, patient=True)["cached"] is True and web.who() == ["mev"]


def test_millionverifier_in_a_patient_cascade_is_claimed_before_it_is_asked(monkeypatch, tmp_path):
    db = setup(monkeypatch, tmp_path, keys=ALL_KEYS)
    web = serve(monkeypatch, Web(mev=[Resp(MEV_UNKNOWN)], emailable=[requests.Timeout()], campaignkit=[Resp({}, 500)],
                                 mv_credits=[Resp({"credits": 12})], mv=[Resp({"result": "ok", "quality": "good"})]))
    claimed_before: list[int] = []
    real = ev._millionverifier
    monkeypatch.setattr(ev, "PROVIDERS", ev.PROVIDERS[:3] + [("millionverifier", "MILLIONVERIFIER_API_KEY",
                                                              lambda email, key: claimed_before.append(mv_used()) or real(email, key))])
    r = ev.verify("quinn.sample@example.com", db, patient=True)
    assert (r["verdict"], r["provider"]) == (ev.SAFE, "millionverifier") and claimed_before == [1] and mv_used() == 1
    assert web.who() == ["mev", "emailable", "campaignkit", "mv_credits", "mv"]


def test_fail_closed_is_never_cached_patiently_either(monkeypatch, tmp_path):
    db = setup(monkeypatch, tmp_path, keys=ALL_KEYS)
    waits = slept(monkeypatch)
    serve(monkeypatch, Web(mev=[requests.ConnectionError()], emailable=[Resp({}, 249)], campaignkit=[requests.Timeout()],
                           mv_credits=[Resp({"credits": 0})]))
    assert ev.verify("quinn.sample@example.com", db, patient=True) == {"email": "quinn.sample@example.com", "verdict": ev.FAIL_CLOSED,
                                                                       "provider": None, "cached": False}
    assert waits == [15.0, 30.0] and cache_row(db, "quinn.sample@example.com") is None


def test_an_old_four_column_cache_is_read_as_it_is_and_never_altered(monkeypatch, tmp_path):
    db = setup(monkeypatch, tmp_path, keys=("EMAILABLE_API_KEY",))
    now = time.time()
    old_sender_writes(db, "quinn.sample@example.com", ev.SAFE, "emailable", now)
    old_sender_writes(db, "robin.tester@example.com", ev.CATCH_ALL, "myemailverifier", now)
    web = serve(monkeypatch, Web(emailable=[Resp(DELIVERABLE)]))
    assert ev.verify("quinn.sample@example.com", db) == {"email": "quinn.sample@example.com", "verdict": ev.SAFE, "provider": "emailable",
                                                         "cached": True}
    # an old catch-all row has no raw status: it is not known to be a "could not tell", so even a patient check keeps it
    assert ev.verify("robin.tester@example.com", db, patient=True)["cached"] is True and web.asked == []
    assert columns(db) == ["email", "verdict", "provider", "checked_at"]                          # never ALTERed
    assert columns(db, "verified_raw") == ["email", "provider", "checked_at", "raw_status"]       # the raw statuses live beside it
    assert cache_row(db, "quinn.sample@example.com")[3] is None
    ev._db(db).close()                                                            # idempotent: a second open adds nothing, raises nothing
    assert ev.verify("sam.example@example.com", db)["provider"] == "emailable"
    assert cache_row(db, "sam.example@example.com")[3] == "deliverable"
    assert columns(db) == ["email", "verdict", "provider", "checked_at"]


def test_an_older_sender_still_writes_by_position_after_this_code_touched_the_cache(monkeypatch, tmp_path):
    """The reviewer's case: a code-only sync ships this file while the old daemon keeps running; a hook started from the new code on disk
    verifies an address (so it creates / opens the cache), then the old daemon's own check writes its four values by position. That
    write must still work (it used to fail with "table verified has 5 columns but 4 values were supplied", after a paid check)."""
    db = setup(monkeypatch, tmp_path, keys=("MEV_API_KEY", "EMAILABLE_API_KEY"))
    web = serve(monkeypatch, Web(mev=[Resp(MEV_UNKNOWN)], emailable=[Resp(DELIVERABLE)]))
    assert ev.verify("quinn.sample@example.com", db)["verdict"] == ev.CATCH_ALL          # the new code: verified + verified_raw
    assert cache_row(db, "quinn.sample@example.com")[3] == "unknown"
    old_sender_writes(db, "robin.tester@example.com", ev.SAFE, "emailable", time.time())  # the old daemon's write: no error
    old_sender_writes(db, "quinn.sample@example.com", ev.CATCH_ALL, "myemailverifier", time.time() + 1)   # it re-checks quinn too
    assert columns(db) == ["email", "verdict", "provider", "checked_at"]
    assert ev.verify("robin.tester@example.com", db) == {"email": "robin.tester@example.com", "verdict": ev.SAFE, "provider": "emailable",
                                                         "cached": True}
    # the old daemon replaced quinn's answer: the raw status on record belongs to the older one, so the row reads as having none (a plain
    # cached catch-all, never re-asked), never as the "unknown" of an answer that is gone
    assert cache_row(db, "quinn.sample@example.com")[3] is None
    assert ev.verify("quinn.sample@example.com", db, patient=True)["cached"] is True and web.who() == ["mev"]


def test_a_cache_an_earlier_build_gave_a_fifth_column_keeps_it_and_still_works(monkeypatch, tmp_path):
    """A cache an earlier, uncommitted build of this module ALTERed (raw_status as a fifth column of `verified`) is never altered back (a
    process running that build may still be writing it by name): its raw statuses are still read, and this code writes the four columns
    by name."""
    db = setup(monkeypatch, tmp_path, keys=("EMAILABLE_API_KEY",))
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE verified (email TEXT PRIMARY KEY, verdict TEXT, provider TEXT, checked_at REAL, raw_status TEXT)")
    con.execute("INSERT INTO verified VALUES (?,?,?,?,?)", ("quinn.sample@example.com", ev.CATCH_ALL, "myemailverifier", time.time(), "unknown"))
    con.commit()
    con.close()
    web = serve(monkeypatch, Web(emailable=[Resp(DELIVERABLE)]))
    assert ev.verify("quinn.sample@example.com", db)["cached"] is True and web.asked == []
    r = ev.verify("quinn.sample@example.com", db, patient=True)                    # its "unknown" is read: asked about once
    assert (r["verdict"], r["provider"], r["cached"]) == (ev.SAFE, "emailable", False) and web.who() == ["emailable"]
    assert cache_row(db, "quinn.sample@example.com")[1:4:2] == ("emailable", "deliverable")
    assert columns(db) == ["email", "verdict", "provider", "checked_at", "raw_status"]
    con = sqlite3.connect(db)
    con.execute("INSERT OR REPLACE INTO verified (email, verdict, provider, checked_at, raw_status) VALUES (?,?,?,?,?)",
                ("robin.tester@example.com", ev.SAFE, "emailable", time.time(), "deliverable"))      # that build's own write, by name
    con.commit()
    con.close()
    assert ev.verify("robin.tester@example.com", db, patient=True)["cached"] is True and web.who() == ["emailable"]


def test_a_cache_that_cannot_be_written_still_returns_the_answer_and_never_raises(monkeypatch, tmp_path):
    """A provider answered (a paid check, perhaps): a cache write that fails (read-only, locked, full disk) costs the caching, never the
    answer, and never an exception out of verify()."""
    db = setup(monkeypatch, tmp_path, keys=("EMAILABLE_API_KEY",))
    ev._db(db).close()                                                            # the cache exists with both tables
    real_db = ev._db
    monkeypatch.setattr(ev, "_db", lambda path: sqlite3.connect(f"file:{path}?mode=ro", uri=True))
    serve(monkeypatch, Web(emailable=[Resp(DELIVERABLE)]))
    for patient in (False, True):
        assert ev.verify("quinn.sample@example.com", db, patient=patient) == {"email": "quinn.sample@example.com", "verdict": ev.SAFE,
                                                                              "provider": "emailable", "cached": False}
    monkeypatch.setattr(ev, "_db", real_db)
    assert cache_row(db, "quinn.sample@example.com") is None


def test_no_key_ever_leaks_from_any_providers_network_error(monkeypatch, tmp_path):
    db = setup(monkeypatch, tmp_path, keys=())
    secrets = {"MEV_API_KEY": "mev-SECRET-1111", "EMAILABLE_API_KEY": "emailable-SECRET-2222", "CAMPAIGNKIT_API_KEY": "ck-SECRET-3333"}
    for env, value in secrets.items():
        monkeypatch.setenv(env, value)

    def boom(url, params=None, **k):
        raise requests.ConnectionError(f"Max retries exceeded with url: {url}?{params} {k.get('headers')}")
    monkeypatch.setattr(requests, "get", boom)
    monkeypatch.setattr(requests, "post", boom)
    for patient in (False, True):
        assert not any(s in repr(ev.verify("quinn.sample@example.com", db, patient=patient)) for s in secrets.values())
    for fn, key in ((ev._mev, secrets["MEV_API_KEY"]), (ev._emailable, secrets["EMAILABLE_API_KEY"]),
                    (ev._campaignkit, secrets["CAMPAIGNKIT_API_KEY"])):
        with pytest.raises(ev.ProviderError) as caught:
            fn("quinn.sample@example.com", key)
        exc = caught.value
        assert key not in f"{exc!s}{exc!r}" and exc.__cause__ is None and exc.__suppress_context__ is True


@pytest.mark.parametrize("fn,body,raw", [
    (ev.mev_raw, {"Status": "Valid", "catch_all": 0, "Disposable_Domain": 0}, "valid"),
    (ev.mev_raw, {"Status": "Unknown", "catch_all": "0", "Disposable_Domain": "0"}, "unknown"),
    (ev.mev_raw, {"Status": "Grey-listed"}, "grey-listed"),
    (ev.mev_raw, {"Status": "Valid", "catch_all": 1}, "catch all"),
    (ev.mev_raw, {"Status": "Unknown", "catch_all": "true"}, "catch all"),
    (ev.mev_raw, {"Status": "Valid", "Disposable_Domain": 1}, "disposable"),
    (ev.mev_raw, {"Status": "Invalid", "catch_all": 1}, "invalid"),
    (ev.emailable_raw, {"state": "deliverable", "accept_all": False}, "deliverable"),
    (ev.emailable_raw, {"state": "deliverable", "accept_all": True}, "accept_all"),
    (ev.emailable_raw, {"state": "unknown", "accept_all": None}, "unknown"),
    (ev.emailable_raw, {"state": "undeliverable", "accept_all": True}, "undeliverable"),
    (ev.campaignkit_raw, {"results": [{"result": {"classifier": "risky", "description": ["catchAll"]}}]}, "catchall"),
    (ev.campaignkit_raw, {"results": [{"classifier": "valid", "score": 10}]}, "valid"),
    (ev.millionverifier_raw, {"result": " Unknown "}, "unknown")])
def test_each_answer_keeps_the_providers_own_status_word(fn, body, raw):
    assert fn(body) == raw


def test_only_a_cached_myemailverifier_unknown_is_asked_about_again(monkeypatch, tmp_path):
    """Emailable's own "unknown" (or anything another provider cached) is an ordinary cache hit, patiently too: the re-check is for
    MyEmailVerifier's could-not-tell answers only."""
    db = setup(monkeypatch, tmp_path, keys=ALL_KEYS)
    web = serve(monkeypatch, Web(mev=[Resp({}, 429)], emailable=[Resp({"state": "unknown", "accept_all": None, "disposable": False})]))
    assert ev.verify("quinn.sample@example.com", db)["provider"] == "emailable"
    assert cache_row(db, "quinn.sample@example.com")[1:4:2] == ("emailable", "unknown")
    r = ev.verify("quinn.sample@example.com", db, patient=True)
    assert (r["verdict"], r["provider"], r["cached"]) == (ev.CATCH_ALL, "emailable", True) and web.who() == ["mev", "emailable"]
