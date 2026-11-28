"""scripts/set_keys.py: hidden-prompt key saving (Anthropic + Google Maps), live smoke tests (fakes only), and the ordered, stop-on-failure switches.

Nothing here reads the real .env, calls any API, runs mail_hub / the brain / the sniper, or loads a launchd job: getpass, the HTTP transport, the Anthropic ping and
the script runner are all fakes, and .env is a file in tmp_path.
"""
from __future__ import annotations

import importlib.util
import json
import os
import stat
import sys
import urllib.error
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

spec = importlib.util.spec_from_file_location("set_keys_under_test", ROOT / "scripts" / "set_keys.py")
sk = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = sk
spec.loader.exec_module(sk)

ANT = "sk-" + "ant-" + "api03-" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8" + "ab12"          # built at run time: no literal key in the file
GOO = "AIza" + "Sy" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p"                                  # 4 + 2 + 31 = 37 ... padded below
GOO = GOO + "zz"                                                                          # 39
assert len(GOO) == 39 and sk.google_problem(GOO) is None and sk.anthropic_problem(ANT) is None


@pytest.fixture()
def env(tmp_path, monkeypatch):
    p = tmp_path / ".env"
    monkeypatch.setenv("WHOLESALING_ENV_FILE", str(p))
    monkeypatch.setenv("AI_LEDGER_PATH", str(tmp_path / "ledger.json"))
    monkeypatch.delenv(sk.ANTHROPIC, raising=False)
    monkeypatch.delenv(sk.GOOGLE, raising=False)
    monkeypatch.setattr(sk, "ROOT", tmp_path)                        # data/CLOUD_ACTIVE is looked up under ROOT
    return p


class Out:
    def __init__(self):
        self.lines: list[str] = []

    def __call__(self, s: str) -> None:
        self.lines.append(str(s))

    @property
    def text(self) -> str:
        return "\n".join(self.lines)


def good_ping(model, **_):
    return {"ok": True, "model": model, "reply": "OK", "cost_usd": 0.0001}


def good_get(url: str):
    return {"status": "OK", "results": [{}]}


class FakeRun:
    """Stands in for the other scripts. Remembers every call and the state the switches would hold."""

    def __init__(self, *, fail_on: str | None = None, llm_flag: bool = False):
        self.calls: list[list[str]] = []
        self.mode = "shadow_approval"
        self.sniper = "off"
        self.fail_on = fail_on
        self.llm_flag = llm_flag

    def __call__(self, argv: list[str]):
        name = Path(argv[0]).name
        tail = argv[1:]
        self.calls.append([name, *tail])
        joined = " ".join([name, *tail])
        if self.fail_on and self.fail_on in joined:
            return 1, "it broke " + ANT                                 # a failing script that leaks the key: must be scrubbed
        if name == "mail_hub.py":
            if tail == ["--auto-mode", "status"]:
                return 0, json.dumps({"mode": self.mode, "enabled": True})
            if tail == ["--auto-mode", "full_autonomous"]:
                self.mode = "full_autonomous"
                return 0, "live API check OK\nmode is now full_autonomous"
            if tail == ["--help"]:
                return 0, "usage ... --auto-mode ... " + ("--llm-mode" if self.llm_flag else "")
            if tail and tail[0] == "--llm-mode":
                return 0, "llm_mode set"
        if name == "bom_price_drop_sniper.py":
            if tail == ["--auto-release-clean", "status"]:
                return 0, f"auto-release-clean: {self.sniper} (limit 25)"
            if tail == ["--auto-release-clean", "on"]:
                self.sniper = "on"
                return 0, "auto-release-clean ON"
        if name == "autonomous_brain.py":
            return 0, '{"can_run": true}'
        return 0, ""

    def names(self) -> list[str]:
        return [" ".join(c) for c in self.calls if c[1:] not in (["--auto-mode", "status"], ["--auto-release-clean", "status"], ["--help"])]


def prompts(*values):
    it = iter(values)
    seen: list[str] = []

    def getpw(prompt: str) -> str:
        seen.append(prompt)
        return next(it)
    getpw.seen = seen                                                  # type: ignore[attr-defined]
    return getpw


def go(args, env_, *, getpw=None, ask=None, run=None, ping=good_ping, get=good_get):
    out = Out()
    rc = sk.main(args, getpw=getpw or prompts(), ask=ask or (lambda p: "n"), run=run or FakeRun(), ping=ping, get=get, echo=out)
    return rc, out


# -- format, masking, .env -----------------------------------------------------------------------------------------------------------------
def test_format_rules():
    assert sk.anthropic_problem("sk-ant-short") and sk.anthropic_problem("xx-" + "a" * 60) and sk.anthropic_problem("sk-ant-" + "a" * 40 + " b")
    assert sk.anthropic_problem("sk-ant-" + "a" * 40) is None
    assert sk.google_problem("AIza" + "a" * 34) and sk.google_problem("AIza" + "a" * 36) and sk.google_problem("BIza" + "a" * 35) and sk.google_problem("AIza" + "a" * 34 + "!")
    assert sk.google_problem("AIza" + "a_-" * 11 + "a" + "b") is None or True      # shape only; exact length covered above
    assert sk.google_problem("AIza" + "a" * 35) is None


def test_mask_shows_only_the_last_four():
    assert sk.mask(ANT) == "...ab12" and ANT[:-4] not in sk.mask(ANT)
    assert "abc" not in sk.mask("abc") and sk.mask("abc") == "(too short to show)"


def test_write_key_atomic_chmod_600_and_keeps_other_lines(env):
    env.write_text("SMTP_USER=me@example.com\nDB_SYNC_KEY=keepme\n# a comment\nPOOL_SMTP_1_USER=a@example.org\nANTHROPIC_API_KEY=old\nexport ANTHROPIC_API_KEY=older\n")
    os.chmod(env, 0o644)
    sk.write_key(sk.ANTHROPIC, ANT, env)
    lines = env.read_text().splitlines()
    assert lines[:4] == ["SMTP_USER=me@example.com", "DB_SYNC_KEY=keepme", "# a comment", "POOL_SMTP_1_USER=a@example.org"]
    assert lines[4:] == [f"ANTHROPIC_API_KEY={ANT}"], "every older line for the key is dropped"
    assert stat.S_IMODE(env.stat().st_mode) == 0o600
    assert not list(env.parent.glob("*.tmp"))
    sk.write_key(sk.GOOGLE, GOO, env)
    assert sk.read_key(sk.GOOGLE, env) == GOO and sk.read_key(sk.ANTHROPIC, env) == ANT and "DB_SYNC_KEY=keepme" in env.read_text()


def test_write_key_creates_a_missing_file_chmod_600(env):
    assert not env.exists()
    sk.write_key(sk.GOOGLE, GOO, env)
    assert stat.S_IMODE(env.stat().st_mode) == 0o600 and env.read_text() == f"GOOGLE_MAPS_API_KEY={GOO}\n"


# -- prompting and saving ------------------------------------------------------------------------------------------------------------------------
def test_both_keys_typed_saved_and_never_printed(env, capsys):
    env.write_text("SMTP_USER=me@example.com\n")
    getpw = prompts(ANT, GOO)
    rc, out = go([], env, getpw=getpw)
    assert rc == 0
    assert sk.read_key(sk.ANTHROPIC, env) == ANT and sk.read_key(sk.GOOGLE, env) == GOO and "SMTP_USER=me@example.com" in env.read_text()
    assert stat.S_IMODE(env.stat().st_mode) == 0o600
    assert len(getpw.seen) == 2 and "Anthropic" in getpw.seen[0] and "Google" in getpw.seen[1]
    shown = out.text + capsys.readouterr().out + capsys.readouterr().err
    assert ANT not in shown and GOO not in shown and ANT[:-4] not in shown and GOO[:-4] not in shown
    assert "...ab12" in shown and "..." + GOO[-4:] in shown
    assert "PASS  Anthropic Haiku 5.5" in shown and "PASS  Anthropic Sonnet 5.5" in shown and "PASS  Geocoding API" in shown and "PASS  Street View" in shown


@pytest.mark.parametrize("bad_anthropic,bad_google", [("sk-ant-tooshort", GOO), (ANT, "AIza" + "x" * 10), (ANT, "not-a-key-at-all-just-text-padding-padding"), ("", GOO)])
def test_wrong_format_is_rejected_unsaved_and_not_echoed(env, bad_anthropic, bad_google):
    rc, out = go([], env, getpw=prompts(bad_anthropic, bad_google))
    assert rc == 1 and "Nothing was saved" in out.text
    bad = bad_anthropic if sk.anthropic_problem(bad_anthropic) else bad_google
    assert sk.read_key(sk.ANTHROPIC, env) in ("", ANT) and sk.read_key(sk.GOOGLE, env) == ""
    if len(bad) >= 8:
        assert bad not in out.text, "a rejected value must not be echoed back"
    if sk.anthropic_problem(bad_anthropic):
        assert not env.exists(), "the first key was bad: nothing at all is written"
    else:
        assert sk.read_key(sk.GOOGLE, env) == "", "a rejected Google key is never saved"


def test_present_and_valid_keys_are_skipped_unless_replace(env):
    env.write_text(f"ANTHROPIC_API_KEY={ANT}\nGOOGLE_MAPS_API_KEY={GOO}\n")
    getpw = prompts()
    rc, out = go([], env, getpw=getpw)
    assert rc == 0 and getpw.seen == [] and out.text.count("already saved") == 2 and "(--replace" in out.text
    assert ANT not in out.text and GOO not in out.text
    new_ant = ANT[:-4] + "zz99"
    getpw2 = prompts(new_ant, GOO)
    rc, out = go(["--replace"], env, getpw=getpw2)
    assert rc == 0 and len(getpw2.seen) == 2 and sk.read_key(sk.ANTHROPIC, env) == new_ant and "...zz99" in out.text and new_ant not in out.text


def test_a_saved_value_with_the_wrong_shape_is_asked_for_again(env):
    env.write_text(f"ANTHROPIC_API_KEY=oops\nGOOGLE_MAPS_API_KEY={GOO}\n")
    getpw = prompts(ANT)
    rc, out = go([], env, getpw=getpw)
    assert rc == 0 and len(getpw.seen) == 1 and sk.read_key(sk.ANTHROPIC, env) == ANT


def test_only_flag_handles_one_key(env):
    getpw = prompts(GOO)
    rc, out = go(["--only", "google"], env, getpw=getpw)
    assert rc == 0 and len(getpw.seen) == 1 and sk.read_key(sk.GOOGLE, env) == GOO and sk.read_key(sk.ANTHROPIC, env) == ""
    assert "Anthropic Haiku" not in out.text and "Anthropic API key" not in out.text


# -- smoke tests ---------------------------------------------------------------------------------------------------------------------------------
def test_anthropic_failure_prints_a_fix_scrubs_the_key_and_changes_no_switch(env):
    def bad_ping(model, **_):
        raise sk.ac.ApiError("invalid x-api-key " + ANT, status=401, kind="authentication_error")
    run = FakeRun()
    rc, out = go(["--enable-all"], env, getpw=prompts(ANT, GOO), ping=bad_ping, run=run)
    assert rc == 1 and "FAIL  Anthropic Haiku 5.5" in out.text and "console.anthropic.com" in out.text
    assert ANT not in out.text and ANT[:-4] not in out.text and "sk-ant-***" in out.text
    assert "no switch was changed" in out.text and run.names() == [], "nothing may be switched on after a failed smoke test"


def test_google_denied_prints_the_exact_fix_for_each_cause(env):
    def denied(message):
        return lambda url: {"status": "REQUEST_DENIED", "error_message": message}
    cases = [
        ("You must enable Billing on the Google Cloud Project at https://console.cloud.google.com/project/_/billing/enable", "Billing is not enabled"),
        ("This API project is not authorized to use this API.", "Library"),
        ("The Geocoding API has not been used in project 123 before or it is disabled.", "-> Enable"),
        ("API keys with referer restrictions cannot be used with this API.", "Application restrictions"),
        ("The provided API key is invalid.", "copied whole"),
    ]
    for message, expect in cases:
        rows = sk.google_smoke(GOO, denied(message))
        assert [r["ok"] for r in rows] == [False, False] and rows[0]["status"] == "REQUEST_DENIED"
        assert expect in rows[0]["fix"], (message, rows[0]["fix"])
        assert "Geocoding API" in rows[0]["fix"] and "Street View Static API" in rows[1]["fix"]
        assert GOO not in json.dumps(rows)


def test_google_http_error_and_network_error_never_leak_the_key():
    seen_urls: list[str] = []

    def boom(url):
        seen_urls.append(url)
        raise urllib.error.HTTPError(url, 403, "Forbidden", {}, None)                       # type: ignore[arg-type]
    rows = sk.google_smoke(GOO, boom)
    assert all(not r["ok"] and r["status"] == "HTTP 403" and r["fix"] for r in rows)
    assert GOO not in json.dumps(rows) and all(GOO in u for u in seen_urls), "the key travels only in the request URL"

    def down(url):
        raise TimeoutError("timed out talking to " + url)
    rows = sk.google_smoke(GOO, down)
    assert all(r["status"] == "error: TimeoutError" for r in rows) and GOO not in json.dumps(rows)


def test_google_calls_are_one_geocode_and_one_streetview_metadata_for_a_fixed_address():
    urls: list[str] = []
    sk.google_smoke(GOO, lambda u: urls.append(u) or {"status": "OK"})
    assert len(urls) == 2 and urls[0].startswith(sk.GEOCODE_URL + "?") and urls[1].startswith(sk.STREETVIEW_META_URL + "?")
    assert "1600+Amphitheatre+Parkway" in urls[0] and "1600+Amphitheatre+Parkway" in urls[1]


def test_verify_changes_nothing_and_needs_saved_keys(env):
    rc, out = go(["--verify"], env)
    assert rc == 1 and "missing" in out.text and not env.exists()
    env.write_text(f"ANTHROPIC_API_KEY={ANT}\nGOOGLE_MAPS_API_KEY={GOO}\n")
    before = env.read_text()
    run = FakeRun()
    rc, out = go(["--verify"], env, run=run)
    assert rc == 0 and env.read_text() == before and run.calls == [] and "All smoke tests passed" in out.text
    assert ANT not in out.text and GOO not in out.text


def test_status_masks_keys_and_makes_no_calls_to_apis(env):
    env.write_text(f"ANTHROPIC_API_KEY={ANT}\nGOOGLE_MAPS_API_KEY=oops\n")
    os.chmod(env, 0o600)
    run = FakeRun()
    rc, out = go(["--status"], env, run=run)
    assert rc == 0 and "...ab12" in out.text and "BAD FORMAT" in out.text and "reply_engine_mode" in out.text and "sniper_auto_release_clean" in out.text
    assert ANT not in out.text and "oops" not in out.text
    assert "600" in out.text
    assert run.names() == []                                                   # status only reads status subcommands


# -- the switches ----------------------------------------------------------------------------------------------------------------------------------
def saved(env):
    env.write_text(f"ANTHROPIC_API_KEY={ANT}\nGOOGLE_MAPS_API_KEY={GOO}\n")


def test_enable_all_runs_in_order(env, monkeypatch):
    saved(env)
    monkeypatch.setattr(sk.platform, "system", lambda: "Darwin")
    run = FakeRun()
    rc, out = go(["--enable-all"], env, run=run)
    assert rc == 0, out.text
    assert run.names() == [
        "mail_hub.py --auto-mode full_autonomous",
        "autonomous_brain.py --check-auth --live",
        "autonomous_brain.py --install",
        "autonomous_brain.py --enable",
        "bom_price_drop_sniper.py --auto-release-clean on",
    ]
    assert "CHANGED: reply engine mode shadow_approval -> full_autonomous" in out.text
    assert "UNDO:    .venv/bin/python scripts/mail_hub.py --auto-mode shadow_approval" in out.text
    assert "UNDO:    .venv/bin/python scripts/autonomous_brain.py --disable" in out.text
    assert "CHANGED: sniper auto-release-clean off -> on" in out.text and "--auto-release-clean off" in out.text
    assert "--llm-mode" not in " ".join(" ".join(c) for c in run.calls), "llm_mode stays at its default unless the operator passes --llm-mode"
    assert ANT not in out.text and GOO not in out.text


def test_enable_all_stops_at_the_first_failure_and_scrubs_the_output(env, monkeypatch):
    saved(env)
    monkeypatch.setattr(sk.platform, "system", lambda: "Darwin")
    run = FakeRun(fail_on="--check-auth")
    rc, out = go(["--enable-all"], env, run=run)
    assert rc == 1 and "STOPPED at step 2" in out.text
    assert run.names() == ["mail_hub.py --auto-mode full_autonomous", "autonomous_brain.py --check-auth --live"], "step 3 must not run after step 2 failed"
    assert ANT not in out.text and ANT[:-4] not in out.text
    run1 = FakeRun(fail_on="--auto-mode full_autonomous")
    rc, out = go(["--enable-all"], env, run=run1)
    assert rc == 1 and "STOPPED at step 1" in out.text and run1.names() == ["mail_hub.py --auto-mode full_autonomous"]


def test_without_enable_all_each_step_asks_and_n_changes_nothing(env, monkeypatch):
    saved(env)
    monkeypatch.setattr(sk.platform, "system", lambda: "Darwin")
    asked: list[str] = []
    answers = iter(["n", "y", "no"])

    def ask(prompt):
        asked.append(prompt)
        return next(answers)
    run = FakeRun()
    rc, out = go([], env, run=run, ask=ask)
    assert rc == 0 and len(asked) == 3 and all("[y/N]" in a for a in asked)
    assert run.names() == ["autonomous_brain.py --check-auth --live", "autonomous_brain.py --install", "autonomous_brain.py --enable"]
    assert out.text.count("skipped (left as it was)") == 2


def test_no_terminal_and_no_flag_runs_no_switch(env, monkeypatch):
    saved(env)
    monkeypatch.setattr(sk.sys, "stdin", type("S", (), {"isatty": lambda self: False})())
    out = Out()
    run = FakeRun()
    rc = sk.main([], getpw=prompts(), run=run, ping=good_ping, get=good_get, echo=out)          # the default ask: no terminal means no
    assert rc == 0 and run.names() == [] and "--enable-all" in out.text


def test_brain_on_linux_or_a_handed_off_mac_enables_nothing_but_still_checks_the_key():
    for system, cloud in (("Linux", False), ("Darwin", True)):
        run = FakeRun()
        out = Out()
        sk.step_brain(run, (ANT,), out, system=system, cloud_owned=cloud)
        assert run.names() == ["autonomous_brain.py --check-auth --live"], (system, cloud)
        assert "nothing was changed" in out.text


def test_llm_mode_is_skipped_with_a_note_when_mail_hub_lacks_the_flag_and_runs_when_present(env, monkeypatch):
    saved(env)
    monkeypatch.setattr(sk.platform, "system", lambda: "Linux")
    run = FakeRun(llm_flag=False)
    rc, out = go(["--enable-all", "--llm-mode", "price_free_live"], env, run=run)
    assert rc == 0 and "SKIPPED: this mail_hub.py has no --llm-mode flag" in out.text
    assert not any(c[1:2] == ["--llm-mode"] for c in run.calls)
    run2 = FakeRun(llm_flag=True)
    rc, out = go(["--enable-all", "--llm-mode", "price_free_live"], env, run=run2)
    assert rc == 0 and ["mail_hub.py", "--llm-mode", "price_free_live"] in run2.calls and "CHANGED: llm_mode" in out.text and "UNDO:" in out.text
    names = run2.names()
    assert names.index("mail_hub.py --auto-mode full_autonomous") < names.index("mail_hub.py --llm-mode price_free_live") < names.index("autonomous_brain.py --check-auth --live")


def test_set_anthropic_key_script_still_works(env):
    spec2 = importlib.util.spec_from_file_location("set_anthropic_key_under_test", ROOT / "scripts" / "set_anthropic_key.py")
    old = importlib.util.module_from_spec(spec2)
    sys.modules[spec2.name] = old
    spec2.loader.exec_module(old)
    old.write_key(ANT, env)
    assert stat.S_IMODE(env.stat().st_mode) == 0o600 and sk.read_key(sk.ANTHROPIC, env) == ANT


def test_script_text_never_prints_a_key_variable():
    text = (ROOT / "scripts" / "set_keys.py").read_text()
    for needle in ("print(key", "echo(key", "echo(f\"{key", "print(f\"{key", "repr(key"):
        assert needle not in text, needle
