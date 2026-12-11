"""Kill switches, read from the environment on EVERY call. Off = log a skip reason and send nothing.

    METRO_BLAST_ENABLED   metro buyer blasts (staging in anthropic_dispo_brain and sending in desk_dispatch). v6.0: ON unless the
                          environment says off (0 / false / no / off).
    AUTO_LOI_ENABLED      automatic written offer letters (engine/offer_letter: enqueue, dispatch, send_pending). v6.0: an explicit value
                          in the environment wins (off always wins). Unset = automatic: it turns ON by itself after 24 live hours in which
                          the self-audit blocked no number (engine/offer_ladder.self_audit reports every audit here), and turns OFF with an
                          [AUTO-LOI] alert the moment any draft states a number above the ceiling. v7.1: a first trip re-arms itself 48 h
                          after the last above-ceiling draft (AUTO_LOI_SELF_REARM, default on; the operator does not act on alerts); a second
                          trip within 7 days of a self re-arm stays until `python -m engine.kill_switches --rearm`. Only a number above the
                          ceiling restarts the 24-hour clock (AUTO_LOI_CLOCK_RESET_ALL=1 restores "every blocked number"). The letter is a
                          non-binding LOI and every one still passes the self-audit.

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


def _flag(name: str, default: bool) -> bool:
    raw = str(os.environ.get(name, "")).strip().lower()
    return default if not raw else raw in _ON


SELF_REARM = _flag("AUTO_LOI_SELF_REARM", True)   # v7.1: a first trip re-arms itself after REARM_AFTER with no number above the ceiling
REARM_AFTER = timedelta(hours=48)
STICKY_WITHIN = timedelta(days=7)                 # a second trip within 7 days of a self re-arm stays until --rearm
CLOCK_RESET_ALL = _flag("AUTO_LOI_CLOCK_RESET_ALL", False)  # v7.1: only a number above the ceiling restarts the clock (False);
                                                            # True = every blocked number does (pre-v7.1)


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


def _maybe_self_rearm(st: dict, now: datetime) -> bool:
    """Clear a non-sticky trip REARM_AFTER after the last number above the ceiling. Mutates st; True when it re-armed."""
    if not (SELF_REARM and st.get("tripped_at")) or st.get("sticky"):
        return False
    last = _parse(st.get("last_over_at") or st.get("tripped_at"))
    if last is None or now - last < REARM_AFTER:
        return False
    st["self_rearmed_at"] = now.isoformat()
    st["previous_trip"] = st.get("tripped_why", "")
    st.pop("tripped_at", None)
    st.pop("tripped_why", None)
    st["live_since"] = (now - AUTO_AFTER).isoformat()   # REARM_AFTER already covered the clean hours: on at once
    return True


def _check_rearm(now: datetime) -> None:
    if not (TRACK and SELF_REARM):
        return
    rearmed = False
    try:
        from engine import desk_state
        with desk_state.edit(_path(), {}) as st:
            rearmed = _maybe_self_rearm(st, now)
    except Exception:                                                # noqa: BLE001 - unreadable = stays as it was (fail closed)
        return
    if rearmed:
        try:
            from engine import desk_alerts
            desk_alerts.emit("AUTO-LOI", "re-armed by itself",
                             f"No draft stated a number above the ceiling for {int(REARM_AFTER.total_seconds() // 3600)} hours, so automatic "
                             "offer letters are ON again (every letter still passes the self-audit). Another trip within 7 days stays OFF "
                             "until: python -m engine.kill_switches --rearm")
        except Exception:                                            # noqa: BLE001
            pass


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
        if TRACK:
            _check_rearm(now or _now())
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
            st.update(last_block_at=now.isoformat(), last_block=blocked[0][:160])
            if over or CLOCK_RESET_ALL:
                st["live_since"] = now.isoformat()
            if over:
                st["last_over_at"] = now.isoformat()
            newly = bool(over) and not st.get("tripped_at")
            if newly:
                st.update(tripped_at=now.isoformat(), tripped_why=over[0][:160])
                prior = _parse(st.get("self_rearmed_at"))
                if prior is not None and now - prior < STICKY_WITHIN:
                    st["sticky"] = True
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
        st.pop("sticky", None)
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
