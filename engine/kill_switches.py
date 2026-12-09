"""Kill switches, read from the environment on EVERY call. Off = log a skip reason and send nothing.

    METRO_BLAST_ENABLED   metro buyer blasts (staging in anthropic_dispo_brain and sending in desk_dispatch). v6.0: ON unless the
                          environment says off (0 / false / no / off).
    AUTO_LOI_ENABLED      automatic written offer letters (engine/offer_letter: enqueue, dispatch, send_pending). v6.0: an explicit value
                          in the environment wins (off always wins). Unset = automatic: it turns ON by itself after 24 live hours in which
                          the self-audit blocked no number (engine/offer_ladder.self_audit reports every audit here), and turns OFF with an
                          [AUTO-LOI] alert the moment any draft states a number above the ceiling. A trip stays until the operator re-arms
                          it (`python -m engine.kill_switches --rearm`), even when the environment says on.

State for the automatic switch: state/auto_loi.json {live_since, last_block_at, last_block, tripped_at, tripped_why}.

Turn one on with a line in .env (or the service environment), e.g. METRO_BLAST_ENABLED=1, and restart the runner so the process
environment holds it; this module never caches the value.
"""
from __future__ import annotations

import logging
import os
from datetime import datetime, timedelta, timezone

SWITCHES = ("METRO_BLAST_ENABLED", "AUTO_LOI_ENABLED")
_ON = {"1", "true", "yes", "on"}
_OFF = {"0", "false", "no", "off"}
DEFAULT_ON = {"METRO_BLAST_ENABLED"}
AUTO = {"AUTO_LOI_ENABLED"}
AUTO_AFTER = timedelta(hours=24)
TRACK = True                         # tests that pin the v5.9 default (off) turn the automatic switch off (conftest)


def _raw(name: str) -> str:
    return str(os.environ.get(name, "")).strip().lower()


def _path():
    from engine import desk_state
    return desk_state.directory() / "auto_loi.json"


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _auto_state() -> dict:
    from engine import desk_state
    return desk_state.read(_path(), {})


def _parse(stamp) -> datetime | None:
    try:
        d = datetime.fromisoformat(str(stamp))
    except ValueError:
        return None
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


def auto_loi_on(now: datetime | None = None) -> bool:
    """The automatic AUTO_LOI rule: never while tripped; on once 24 live hours passed with no blocked number."""
    if not TRACK:
        return False
    now = now or _now()
    try:
        from engine import desk_state
        with desk_state.edit(_path(), {}) as st:
            if st.get("tripped_at"):
                return False
            st.setdefault("live_since", now.isoformat())
            since = _parse(st["live_since"]) or now
    except Exception:                                                # noqa: BLE001 - unreadable = off (fail closed)
        return False
    return now - since >= AUTO_AFTER


def enabled(name: str, now: datetime | None = None) -> bool:
    raw = _raw(name)
    if raw in _OFF:
        return False
    if name in AUTO:
        if TRACK and _auto_state().get("tripped_at"):
            return False
        if raw in _ON:
            return True
        return auto_loi_on(now)
    if raw in _ON:
        return True
    return name in DEFAULT_ON


_NUMBER_BLOCK = ("states ", "re-sends ")


def note_audit(problems: list[str], now: datetime | None = None) -> None:
    """Called by every self-audit. A blocked number restarts AUTO_LOI's 24-hour clock; a number above the ceiling trips it off with an
    [AUTO-LOI] alert. Never raises."""
    if not TRACK or not problems:
        return
    blocked = [p for p in problems if p.startswith(_NUMBER_BLOCK)]
    if not blocked:
        return
    now = now or _now()
    over = [p for p in blocked if "above the ceiling" in p]
    try:
        from engine import desk_state
        with desk_state.edit(_path(), {}) as st:
            st.update(live_since=now.isoformat(), last_block_at=now.isoformat(), last_block=blocked[0][:160])
            newly = bool(over) and not st.get("tripped_at")
            if newly:
                st.update(tripped_at=now.isoformat(), tripped_why=over[0][:160])
    except Exception:                                                # noqa: BLE001
        logging.getLogger(__name__).warning("auto-LOI state unwritable", exc_info=True)
        return
    if newly:
        try:
            from engine import desk_alerts
            desk_alerts.emit("AUTO-LOI", "turned OFF: a draft stated a number above the ceiling",
                             f"The self-audit caught a draft that {over[0]}. The draft was not sent. Automatic offer letters are OFF until you "
                             "re-arm them: python -m engine.kill_switches --rearm (they then wait 24 clean hours before turning on again).")
        except Exception:                                            # noqa: BLE001
            pass


def rearm(now: datetime | None = None) -> None:
    from engine import desk_state
    now = now or _now()
    with desk_state.edit(_path(), {}) as st:
        st.pop("tripped_at", None)
        st.pop("tripped_why", None)
        st["live_since"] = now.isoformat()


def allow(name: str, what: str, logger: logging.Logger | None = None) -> bool:
    """True when the switch is on; otherwise log '<what> skipped: <NAME> is off' and return False."""
    if enabled(name):
        return True
    (logger or logging.getLogger(__name__)).info("%s skipped: %s is off", what, name)
    return False


def status() -> dict[str, bool]:
    return {name: enabled(name) for name in SWITCHES}


def main(argv: list[str] | None = None) -> int:
    import argparse
    import json
    ap = argparse.ArgumentParser(description="Kill switches (METRO_BLAST_ENABLED, AUTO_LOI_ENABLED)")
    ap.add_argument("--rearm", action="store_true", help="clear an AUTO_LOI trip (it waits 24 clean hours again)")
    a = ap.parse_args(argv)
    if a.rearm:
        rearm()
    print(json.dumps({**status(), "auto_loi": _auto_state()}, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
