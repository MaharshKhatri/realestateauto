"""v5.6 kill switches: read from the environment on EVERY call, default OFF. Off = log a skip reason and send nothing.

    METRO_BLAST_ENABLED   metro buyer blasts (staging in anthropic_dispo_brain and sending in desk_dispatch)
    AUTO_LOI_ENABLED      automatic written offer letters (engine/offer_letter: enqueue, dispatch, send_pending)

Turn one on with a line in .env (or the service environment), e.g. METRO_BLAST_ENABLED=1, and restart the runner so the process
environment holds it; this module never caches the value.
"""
from __future__ import annotations

import logging
import os

SWITCHES = ("METRO_BLAST_ENABLED", "AUTO_LOI_ENABLED")
_ON = {"1", "true", "yes", "on"}


def enabled(name: str) -> bool:
    return str(os.environ.get(name, "")).strip().lower() in _ON


def allow(name: str, what: str, logger: logging.Logger | None = None) -> bool:
    """True when the switch is on; otherwise log '<what> skipped: <NAME> is off' and return False."""
    if enabled(name):
        return True
    (logger or logging.getLogger(__name__)).info("%s skipped: %s is off", what, name)
    return False


def status() -> dict[str, bool]:
    return {name: enabled(name) for name in SWITCHES}
