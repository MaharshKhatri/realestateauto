#!/usr/bin/env python3
"""Save the Anthropic and Google Maps API keys into .env (chmod 600) from hidden prompts, prove both work, then (only if you say so) switch the autonomy on.

Type the keys at the hidden prompts in YOUR OWN Terminal. Never paste a key into a chat (a key that lands in a chat has to be revoked). Everything else in .env is kept.
A key that is already in .env and has the right shape is skipped unless you pass --replace. Nothing prints a key: only its last four characters, like ...ab12.

    .venv/bin/python scripts/set_keys.py                  # prompt for the missing keys, save, smoke-test both, then ask y/N before each switch
    .venv/bin/python scripts/set_keys.py --enable-all     # same, then switch on (in order, stopping at the first failure) without asking
    .venv/bin/python scripts/set_keys.py --replace        # type both keys again even though .env has them
    .venv/bin/python scripts/set_keys.py --verify         # change nothing: check the saved keys and run the smoke tests
    .venv/bin/python scripts/set_keys.py --status         # which keys exist (masked) and which switches are on; no network, no cost
    .venv/bin/python scripts/set_keys.py --llm-mode MODE  # also set mail_hub.py --llm-mode MODE (skipped with a note when mail_hub does not have that flag yet)

The switches (each prints what it changed and how to undo it; they run only after BOTH smoke tests pass):
    1  mail_hub.py --auto-mode full_autonomous      (undo: mail_hub.py --auto-mode shadow_approval)
    2  autonomous_brain.py --check-auth --live, then --install + --enable on a Mac (on the VM the systemd timer already runs it; undo: --disable)
    3  bom_price_drop_sniper.py --auto-release-clean on   (undo: --auto-release-clean off)
llm_mode stays at its shadow default unless you pass --llm-mode.
"""
from __future__ import annotations

import argparse
import contextlib
import getpass
import json
import os
import platform
import re
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Callable

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from core import mail as _mail  # noqa: E402
from engine import anthropic_client as ac  # noqa: E402

ANTHROPIC = "ANTHROPIC_API_KEY"
GOOGLE = "GOOGLE_MAPS_API_KEY"
GEOCODE_ADDRESS = "1600 Amphitheatre Parkway, Mountain View, CA"           # a fixed, public address
GEOCODE_URL = "https://maps.googleapis.com/maps/api/geocode/json"
STREETVIEW_META_URL = "https://maps.googleapis.com/maps/api/streetview/metadata"

SCRIPTS = ROOT / "scripts"
MAIL_HUB = SCRIPTS / "mail_hub.py"
BRAIN = SCRIPTS / "autonomous_brain.py"
SNIPER = SCRIPTS / "bom_price_drop_sniper.py"


# -- format checks (never echo the input) -------------------------------------------------------------------------------------------------
def anthropic_problem(key: str) -> str | None:
    if not key.startswith("sk-ant-") or len(key) < 40 or re.search(r"\s|['\"]", key):
        return "That does not look like an Anthropic API key (it starts sk-ant- and is at least 40 characters, with no spaces or quotes)."
    return None


def google_problem(key: str) -> str | None:
    if not key.startswith("AIza") or len(key) != 39 or not re.fullmatch(r"[A-Za-z0-9_-]+", key):
        return "That does not look like a Google API key (it starts AIza and is exactly 39 characters of letters, digits, - and _)."
    return None


KEYS: dict[str, dict[str, Any]] = {
    ANTHROPIC: {"label": "Anthropic API key", "hint": "starts sk-ant-", "problem": anthropic_problem},
    GOOGLE: {"label": "Google Maps API key", "hint": "starts AIza, 39 characters", "problem": google_problem},
}


def mask(key: str) -> str:
    """Only ever the last four characters, and nothing at all for a value too short to hide anything."""
    return f"...{key[-4:]}" if len(key) >= 12 else "(too short to show)"


# -- .env ---------------------------------------------------------------------------------------------------------------------------------
def env_path() -> Path:
    return Path(os.environ.get("WHOLESALING_ENV_FILE") or ROOT / ".env")


def _line_re(name: str) -> re.Pattern[str]:
    return re.compile(r"\s*(?:export\s+)?" + re.escape(name) + r"\s*=\s*(.*?)\s*$")


def read_key(name: str, env: Path) -> str:
    """The value saved in the .env FILE (the environment is not consulted: 'present' means saved)."""
    value = ""
    with contextlib.suppress(OSError):
        for line in env.read_text(encoding="utf-8").splitlines():
            m = _line_re(name).match(line)
            if m:
                value = m.group(1).strip().strip("'\"")
    return value


def write_key(name: str, key: str, env: Path) -> None:
    """Atomic: a new file created chmod 600 from the start, every other line kept as it was, any older line for this name dropped."""
    lines = env.read_text(encoding="utf-8").splitlines() if env.exists() else []
    kept = [ln for ln in lines if not _line_re(name).match(ln)]
    kept.append(f"{name}={key}")
    tmp = env.with_name(env.name + ".tmp")
    with contextlib.suppress(FileNotFoundError):
        tmp.unlink()
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write("\n".join(kept) + "\n")
    os.chmod(tmp, 0o600)
    os.replace(tmp, env)
    os.chmod(env, 0o600)


def scrub(text: str, extra: tuple[str, ...] = ()) -> str:
    """Remove every key shape and every known key value from text before it is printed."""
    out = text
    for secret in extra:
        if secret and len(secret) >= 8:
            out = out.replace(secret, "***")
    out = re.sub(r"sk-ant-[A-Za-z0-9_-]{8,}", "sk-ant-***", out)
    out = re.sub(r"AIza[A-Za-z0-9_-]{20,}", "AIza***", out)
    out = re.sub(r"(key=)[A-Za-z0-9_-]{8,}", r"\1***", out)
    return out


def known_secrets(env: Path) -> tuple[str, ...]:
    return tuple(v for v in (read_key(ANTHROPIC, env), read_key(GOOGLE, env), os.environ.get(ANTHROPIC, ""), os.environ.get(GOOGLE, "")) if v)


# -- Google smoke test ----------------------------------------------------------------------------------------------------------------------
HTTP_GET = Callable[[str], dict[str, Any]]


def http_get_json(url: str, *, timeout: float = 20.0) -> dict[str, Any]:
    req = urllib.request.Request(url, headers={"User-Agent": "wholesale-set-keys/1.0"})
    with urllib.request.urlopen(req, timeout=timeout, context=_mail.ssl_context()) as resp:     # noqa: S310 - fixed https URL
        return json.loads(resp.read().decode("utf-8"))


def google_fix(api: str, status: str, message: str) -> str:
    """The exact human fix for a refused Google call (the console labels are from memory: 'check on the Google Cloud page')."""
    low = (message or "").lower()
    if "billing" in low:
        return (f"Billing is not enabled on the Google Cloud project that owns this key (the {api} needs it). Console -> Billing -> link a billing account to that project "
                f"(Maps APIs need one; Google's monthly free usage credit is theirs to state, check it on the pricing page). Then wait a few minutes and run --verify.")
    if "not been used" in low or "not enabled" in low or "not authorized to use this api" in low or "is not activated" in low:
        return (f"The {api} is not enabled for the key's project. Console -> APIs & Services -> Library -> search '{api}' -> Enable "
                f"(same project that owns the key). Then run --verify.")
    if "restrict" in low or "referer" in low or "ip address" in low:
        return ("The key has an application or API restriction that blocks this call. Console -> APIs & Services -> Credentials -> your key -> "
                f"Application restrictions: None (or this machine's IP) and API restrictions: allow '{api}'. Then run --verify.")
    if "invalid" in low or status == "REQUEST_DENIED":
        return (f"Google refused the key ({status}). Check it was copied whole (Console -> APIs & Services -> Credentials), that the {api} is enabled "
                f"(Library -> '{api}' -> Enable) and that billing is enabled on the project. Then run --verify.")
    return f"Google answered {status}. Check the {api} is enabled and billing is on for the key's project (Console -> APIs & Services -> Library)."


def google_smoke(key: str, get: HTTP_GET = http_get_json) -> list[dict[str, Any]]:
    """One Geocoding call and one Street View Metadata call (free). Status fields only: never the key, never an address back."""
    checks: list[dict[str, Any]] = []
    calls = (("Geocoding API", GEOCODE_URL, {"address": GEOCODE_ADDRESS, "key": key}, ("results",)),
             ("Street View Static API (metadata)", STREETVIEW_META_URL, {"location": GEOCODE_ADDRESS, "key": key}, ()))
    for api, url, params, _ in calls:
        row: dict[str, Any] = {"api": api, "ok": False, "status": "", "fix": ""}
        try:
            data = get(url + "?" + urllib.parse.urlencode(params))
            status = str(data.get("status") or "")
            msg = str(data.get("error_message") or "")
            row["status"] = status
            if status == "OK":
                row["ok"] = True
            else:
                row["fix"] = google_fix(api.split(" (")[0], status, msg)
                if msg:
                    row["message"] = scrub(msg[:160], (key,))
        except urllib.error.HTTPError as exc:
            row["status"] = f"HTTP {exc.code}"
            row["fix"] = google_fix(api.split(" (")[0], "REQUEST_DENIED" if exc.code in (400, 401, 403) else f"HTTP {exc.code}", "")
        except Exception as exc:                                          # noqa: BLE001 - network down, bad JSON, timeout: say which kind, not the URL
            row["status"] = f"error: {type(exc).__name__}"
            row["fix"] = "Could not reach Google from this machine (network, proxy or timeout). Try again; nothing was changed."
        checks.append(row)
    return checks


# -- Anthropic smoke test -----------------------------------------------------------------------------------------------------------------
def anthropic_smoke(ping: Callable[..., dict[str, Any]] | None = None) -> list[dict[str, Any]]:
    ping = ping or ac.ping
    out: list[dict[str, Any]] = []
    for label, model in (("Haiku 5.5", ac.HAIKU), ("Sonnet 5.5", ac.SONNET)):
        row: dict[str, Any] = {"api": f"Anthropic {label}", "ok": False, "status": "", "fix": ""}
        try:
            res = ping(model)
            row.update(ok=True, status="OK", cost_usd=res.get("cost_usd"), reply=str(res.get("reply", ""))[:20])
        except ac.ApiError as exc:
            row["status"] = f"{exc.status} {exc.kind or 'error'}".strip()
            row["message"] = scrub(str(exc)[:160])
            row["fix"] = ("The key was refused or the account has no credit: check it at console.anthropic.com (API keys, Billing)." if exc.status in (401, 403, 402)
                          else "The call failed (" + (exc.kind or "error") + "). Run --verify again in a minute; nothing was changed.")
        except Exception as exc:                                          # noqa: BLE001
            row["status"] = f"error: {type(exc).__name__}"
            row["fix"] = "Unexpected failure; nothing was changed."
        out.append(row)
    return out


def smoke_tests(env: Path, *, ping: Callable[..., dict[str, Any]] | None = None, get: HTTP_GET = http_get_json, only: str = "both") -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    if only in ("both", "anthropic"):
        if read_key(ANTHROPIC, env) or ac.has_key():
            rows += anthropic_smoke(ping)
        else:
            rows.append({"api": "Anthropic", "ok": False, "status": "no key", "fix": "Run set_keys.py to type the Anthropic key."})
    if only in ("both", "google"):
        g = read_key(GOOGLE, env) or os.environ.get(GOOGLE, "")
        if g:
            rows += google_smoke(g, get)
        else:
            rows.append({"api": "Google Maps", "ok": False, "status": "no key", "fix": "Run set_keys.py to type the Google Maps key."})
    return rows


def print_checks(rows: list[dict[str, Any]], echo: Callable[[str], None]) -> bool:
    for r in rows:
        extra = f"  ${r['cost_usd']}" if r.get("cost_usd") is not None else ""
        echo(f"  {'PASS' if r['ok'] else 'FAIL'}  {r['api']}: {r['status']}{extra}")
        if not r["ok"]:
            if r.get("message"):
                echo(f"        google says: {r['message']}")
            if r.get("fix"):
                echo(f"        FIX: {r['fix']}")
    return all(r["ok"] for r in rows)


# -- running the other scripts --------------------------------------------------------------------------------------------------------------
Runner = Callable[[list[str]], "tuple[int, str]"]


def run_script(argv: list[str]) -> tuple[int, str]:
    res = subprocess.run([sys.executable, *argv], capture_output=True, text=True, cwd=str(ROOT), timeout=300)
    return res.returncode, (res.stdout or "") + (res.stderr or "")


def _json_in(text: str) -> dict[str, Any]:
    with contextlib.suppress(ValueError):
        start = text.index("{")
        return json.loads(text[start:text.rindex("}") + 1])
    return {}


def switch_state(run: Runner) -> dict[str, str]:
    """What each switch is right now (read only: these three subcommands change nothing and call no API)."""
    state: dict[str, str] = {}
    rc, out = run([str(MAIL_HUB), "--auto-mode", "status"])
    j = _json_in(out)
    state["reply_engine_mode"] = str(j.get("mode", "unknown")) if rc == 0 else "unknown"
    if "llm_mode" in j:
        state["llm_mode"] = str(j["llm_mode"])
    rc, out = run([str(SNIPER), "--auto-release-clean", "status"])
    state["sniper_auto_release_clean"] = ("on" if re.search(r"auto-release-clean:\s*on", out) else "off") if rc == 0 else "unknown"
    return state


def mail_hub_has_flag(run: Runner, flag: str) -> bool:
    rc, out = run([str(MAIL_HUB), "--help"])
    return rc == 0 and flag in out


def cloud_owns_state() -> bool:
    return (ROOT / "data" / "CLOUD_ACTIVE").exists()


# -- the switches ----------------------------------------------------------------------------------------------------------------------------
class StepFailed(Exception):
    pass


def _do(run: Runner, argv: list[str], secrets: tuple[str, ...], echo: Callable[[str], None]) -> str:
    echo(f"    $ {Path(argv[0]).name} {' '.join(argv[1:])}")
    rc, out = run(argv)
    for line in scrub(out, secrets).strip().splitlines()[-12:]:
        echo(f"      {line}")
    if rc != 0:
        raise StepFailed(f"{Path(argv[0]).name} {' '.join(argv[1:])} exited {rc}")
    return out


def step_auto_mode(run: Runner, secrets: tuple[str, ...], echo: Callable[[str], None]) -> None:
    before = switch_state(run).get("reply_engine_mode", "unknown")
    _do(run, [str(MAIL_HUB), "--auto-mode", "full_autonomous"], secrets, echo)
    after = switch_state(run).get("reply_engine_mode", "unknown")
    echo(f"    CHANGED: reply engine mode {before} -> {after}")
    echo(f"    UNDO:    .venv/bin/python scripts/mail_hub.py --auto-mode {before if before not in ('unknown', 'full_autonomous') else 'shadow_approval'}")


def step_llm_mode(run: Runner, mode: str, secrets: tuple[str, ...], echo: Callable[[str], None]) -> None:
    if not mail_hub_has_flag(run, "--llm-mode"):
        echo("    SKIPPED: this mail_hub.py has no --llm-mode flag yet (nothing changed). Run set_keys.py --llm-mode again after it is added.")
        return
    before = switch_state(run).get("llm_mode", "unknown")
    _do(run, [str(MAIL_HUB), "--llm-mode", mode], secrets, echo)
    echo(f"    CHANGED: llm_mode {before} -> {mode}")
    echo(f"    UNDO:    .venv/bin/python scripts/mail_hub.py --llm-mode {before if before != 'unknown' else '<the previous mode, see mail_hub.py --auto-mode status>'}")


def step_brain(run: Runner, secrets: tuple[str, ...], echo: Callable[[str], None], *, system: str | None = None, cloud_owned: bool | None = None) -> None:
    system = system or platform.system()
    cloud_owned = cloud_owns_state() if cloud_owned is None else cloud_owned
    _do(run, [str(BRAIN), "--check-auth", "--live"], secrets, echo)
    if system == "Darwin" and not cloud_owned:
        _do(run, [str(BRAIN), "--install"], secrets, echo)
        _do(run, [str(BRAIN), "--enable"], secrets, echo)
        echo("    CHANGED: the Mac's launchd job com.khatri.wholesale.brain is installed and loaded (one tick every 15 minutes)")
        echo("    UNDO:    .venv/bin/python scripts/autonomous_brain.py --disable")
    elif system == "Darwin":
        echo("    NOT ENABLED on this Mac: data/CLOUD_ACTIVE exists, so the VM owns the state and its systemd timer runs the brain (a Mac job would double it).")
        echo("    The live key check above passed; nothing was changed.")
    else:
        echo("    NOT A LAUNCHD MACHINE: the systemd timer wholesale-brain.timer runs the brain tick here. The live key check above passed; nothing was changed.")
        echo("    UNDO (if you ever want it off):  sudo systemctl disable --now wholesale-brain.timer")


def step_sniper(run: Runner, secrets: tuple[str, ...], echo: Callable[[str], None]) -> None:
    before = switch_state(run).get("sniper_auto_release_clean", "unknown")
    _do(run, [str(SNIPER), "--auto-release-clean", "on"], secrets, echo)
    after = switch_state(run).get("sniper_auto_release_clean", "unknown")
    echo(f"    CHANGED: sniper auto-release-clean {before} -> {after} (the daemon then releases only clean, gated openers on weekdays)")
    echo("    UNDO:    .venv/bin/python scripts/bom_price_drop_sniper.py --auto-release-clean off")


def enable_steps(args: argparse.Namespace, run: Runner, secrets: tuple[str, ...], echo: Callable[[str], None], ask: Callable[[str], str]) -> int:
    """Run the switches in order; stop at the first failure. Each needs --enable-all or an explicit 'y'."""
    plan: list[tuple[str, str, Callable[[], None]]] = [
        ("1", "switch the reply engine to full_autonomous (Claude answers agent replies; code owns every number and stop)", lambda: step_auto_mode(run, secrets, echo)),
    ]
    if args.llm_mode:
        plan.append(("1b", f"set llm_mode to {args.llm_mode}", lambda: step_llm_mode(run, args.llm_mode, secrets, echo)))
    plan += [
        ("2", "check the brain's key live and turn its schedule on", lambda: step_brain(run, secrets, echo)),
        ("3", "turn the sniper's auto-release-clean on", lambda: step_sniper(run, secrets, echo)),
    ]
    for num, text, action in plan:
        explicit = args.enable_all or (num == "1b")                     # passing --llm-mode is the operator's explicit ask
        if not explicit:
            answer = ask(f"  [{num}] {text}? [y/N] ").strip().lower()
            if answer not in ("y", "yes"):
                echo(f"  [{num}] skipped (left as it was)")
                continue
        echo(f"  [{num}] {text}")
        try:
            action()
        except StepFailed as exc:
            echo(f"  STOPPED at step {num}: {scrub(str(exc), secrets)}. Later steps were not run. Fix it, then run set_keys.py again.")
            return 1
    return 0


# -- main ---------------------------------------------------------------------------------------------------------------------------------
def _stdin_ask(prompt: str) -> str:
    if not sys.stdin.isatty():
        return "n"
    return input(prompt)


def show_status(env: Path, run: Runner, echo: Callable[[str], None]) -> None:
    echo("keys (.env):")
    for name, meta in KEYS.items():
        v = read_key(name, env)
        shape = "ok" if v and not meta["problem"](v) else ("BAD FORMAT" if v else "missing")
        echo(f"  {name:<20} {mask(v) if v else '-':<22} {shape}")
    with contextlib.suppress(OSError):
        echo(f"  .env mode: {oct(env.stat().st_mode & 0o777)[2:]}")
    echo("switches:")
    for k, v in switch_state(run).items():
        echo(f"  {k:<28} {v}")
    echo("  brain schedule              " + ("systemd timer on the VM / launchd on the Mac (see deploy/README.md)" if cloud_owns_state() else "launchd job on the Mac when enabled"))


def main(argv: list[str] | None = None, *, getpw: Callable[[str], str] = getpass.getpass, ask: Callable[[str], str] = _stdin_ask, run: Runner = run_script,
         ping: Callable[..., dict[str, Any]] | None = None, get: HTTP_GET = http_get_json, echo: Callable[[str], None] = print) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--replace", action="store_true", help="type the keys again even if .env already has valid ones")
    ap.add_argument("--verify", action="store_true", help="change nothing: check the saved keys and run the smoke tests")
    ap.add_argument("--status", action="store_true", help="which keys exist (masked) and which switches are on; no network")
    ap.add_argument("--enable-all", action="store_true", help="after both smoke tests pass, run every switch in order without asking")
    ap.add_argument("--llm-mode", metavar="MODE", help="also run mail_hub.py --llm-mode MODE (only if mail_hub has the flag)")
    ap.add_argument("--only", choices=("anthropic", "google"), help="handle just one key")
    args = ap.parse_args(argv)
    env = env_path()

    if args.status:
        show_status(env, run, echo)
        return 0

    names = [n for n in KEYS if not args.only or (args.only == "anthropic") == (n == ANTHROPIC)]
    if not args.verify:
        for name in names:
            meta = KEYS[name]
            have = read_key(name, env)
            if have and not meta["problem"](have) and not args.replace:
                echo(f"{meta['label']}: already saved ({mask(have)}), skipped (--replace to type a new one)")
                os.environ.setdefault(name, have)
                continue
            if have and meta["problem"](have):
                echo(f"{meta['label']}: the saved value has the wrong shape ({mask(have)}); type it again")
            key = getpw(f"Paste the {meta['label']} (hidden, {meta['hint']}): ").strip()
            problem = meta["problem"](key)
            if problem:
                echo(f"{problem} Nothing was saved.")
                return 1
            write_key(name, key, env)
            os.environ[name] = key
            echo(f"{meta['label']}: saved {mask(key)} to {env.name} (chmod 600)")
    else:
        for name in names:
            v = read_key(name, env)
            if not v or KEYS[name]["problem"](v):
                echo(f"{KEYS[name]['label']}: {'missing' if not v else 'wrong shape'} in {env.name}. Run set_keys.py (without --verify) to type it.")
                return 1

    echo("smoke tests (Anthropic ~$0.0001 each, Google Geocoding + Street View metadata):")
    rows = smoke_tests(env, ping=ping, get=get, only=args.only or "both")
    if not print_checks(rows, echo):
        echo("At least one check failed: no switch was changed.")
        return 1
    echo("All smoke tests passed.")
    if args.verify:
        return 0

    secrets = known_secrets(env)
    if not (args.enable_all or args.llm_mode or sys.stdin.isatty() or ask is not _stdin_ask):
        echo("Next (not run; there is no terminal to ask): set_keys.py --enable-all   or answer the y/N prompts in your own Terminal.")
        return 0
    echo("switches:")
    rc = enable_steps(args, run, secrets, echo, ask)
    if rc == 0:
        echo("Done. Check any time with: .venv/bin/python scripts/set_keys.py --status")
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
