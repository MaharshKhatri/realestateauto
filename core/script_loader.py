"""Thread-safe loading of the scripts/ modules (national_autopilot, bom_price_drop_sniper, ...) from engine code.

v5.6 (Dec 8 "Worker cycle failed (AttributeError)"): the SMS service runs its cold, retry and refill workers in threads. Each
module's own `_na()` used `sys.modules.get("national_autopilot")` as a fast path, and Python puts a module in sys.modules BEFORE
its code has run, so a second thread got the half-imported module and died on `na.load_state` ("partially initialized
module ... has no attribute 'load_state'"). Here a module is returned from sys.modules only once it has finished
initializing; otherwise importlib.import_module waits on that module's own import lock (the same thread re-entering a
circular import still gets the partial module, as before). sys.path is changed under one lock, so one thread never removes
scripts/ while another is importing from it.
"""
from __future__ import annotations

import importlib
import sys
import threading
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = str(ROOT / "scripts")
_PATH_LOCK = threading.RLock()


def initialized(mod: Any) -> bool:
    spec = getattr(mod, "__spec__", None)
    return mod is not None and not getattr(spec, "_initializing", False)


def load(name: str) -> Any:
    """The scripts/ module `name`, fully imported (blocks while another thread is still importing it)."""
    mod = sys.modules.get(name)
    if initialized(mod):
        return mod
    if mod is not None:                              # another thread (or this one, re-entering) is importing it right now:
        return importlib.import_module(name)         # wait on Python's own per-module import lock, no sys.path change needed
    with _PATH_LOCK:
        added = SCRIPTS not in sys.path
        if added:
            sys.path.insert(0, SCRIPTS)
        try:
            return importlib.import_module(name)
        finally:
            if added:
                try:
                    sys.path.remove(SCRIPTS)
                except ValueError:
                    pass
