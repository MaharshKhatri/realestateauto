"""Fail-closed JSON state files: atomic writes with a checksummed backup, and loads that never silently turn a damaged file into "nothing".

Why: the sender's memory (what was sent, who opted out, what bounced) lives in JSON files. The old loader returned the default on any parse error, so a half-written or
hand-broken state file read as "nobody was ever written to and nobody opted out".

Rules:
  * `write_json` writes a temporary file, fsyncs and renames it, then writes `<name>.bak` and `<name>.bak.sha256` (the SHA-256 of exactly those bytes).
  * `load_json` of a damaged file (unreadable JSON, or the wrong shape) moves it to `<name>.corrupt.<UTC time>`, restores the backup ONLY when its checksum matches,
    tells the registered listeners (the runner turns that into a RED push), and raises `StateCorrupt` when there is nothing verified to restore.
  * A missing file is the default (a first run), except for `restore_missing=True` files, where a verified backup means the file was lost, not never written.
  * `salvage(text)` may recover facts that are safe to keep from the damaged text (suppression addresses: keeping one too many only blocks mail).

Standard library only, so the watchdogs can import it.
"""
from __future__ import annotations

import hashlib
import json
import os
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

_listeners: list[Callable[[Path, str], None]] = []


class StateCorrupt(RuntimeError):
    """A state file is damaged and no verified backup exists. The caller must not carry on with an empty default."""

    def __init__(self, path: Path, detail: str):
        super().__init__(f"{path.name} is damaged ({detail}) and has no verified backup")
        self.path = path
        self.detail = detail


def on_corrupt(listener: Callable[[Path, str], None]) -> None:
    """Register a callback `(path, what_happened)` for every damaged file found. A module that is re-imported replaces its own earlier callback."""
    name = (getattr(listener, "__module__", ""), getattr(listener, "__qualname__", ""))
    _listeners[:] = [f for f in _listeners if (getattr(f, "__module__", ""), getattr(f, "__qualname__", "")) != name]
    _listeners.append(listener)


def _tell(path: Path, what: str) -> None:
    for listener in list(_listeners):
        try:
            listener(path, what)
        except Exception:                                       # noqa: BLE001 - an alert that fails must not hide the corruption itself
            pass


def bak_path(path: Path) -> Path:
    return path.with_name(path.name + ".bak")


def sha_path(path: Path) -> Path:
    return path.with_name(path.name + ".bak.sha256")


def _write_bytes(path: Path, blob: bytes) -> None:
    """Atomic: a temporary file of this process and thread (two writers never share it), fsync, rename."""
    tmp = path.with_name(f"{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    try:
        with open(tmp, "wb") as fh:
            fh.write(blob)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass


def write_json(path: Path, data: Any) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    blob = json.dumps(data, indent=1, ensure_ascii=False).encode("utf-8")
    _write_bytes(path, blob)
    _write_bytes(bak_path(path), blob)
    _write_bytes(sha_path(path), hashlib.sha256(blob).hexdigest().encode("ascii"))


def verified_backup(path: Path, validate: Callable[[Any], bool] | None = None) -> bytes | None:
    """The backup's bytes when its checksum matches and it parses (and has the right shape), else None."""
    try:
        blob = bak_path(path).read_bytes()
        want = sha_path(path).read_text(encoding="ascii").strip()
    except (OSError, ValueError):
        return None
    if hashlib.sha256(blob).hexdigest() != want:
        return None
    try:
        data = json.loads(blob.decode("utf-8"))
    except ValueError:
        return None
    if validate is not None and not validate(data):
        return None
    return blob


def quarantine(path: Path, now: datetime | None = None) -> Path | None:
    """Move a damaged file aside (never deleted: the operator may need what is in it)."""
    stamp = (now or datetime.now(timezone.utc)).strftime("%Y%m%dT%H%M%S%f")
    target = path.with_name(f"{path.name}.corrupt.{stamp}")
    try:
        os.replace(path, target)
    except OSError:
        return None
    return target


def load_json(path: Path, default: Any, *, validate: Callable[[Any], bool] | None = None, restore_missing: bool = False,
              salvage: Callable[[str, Any], Any] | None = None) -> Any:
    """See the module docstring. `salvage(damaged_text, restored_data)` returns the data to keep."""
    path = Path(path)
    try:
        blob = path.read_bytes()
    except FileNotFoundError:
        if restore_missing:
            good = verified_backup(path, validate)
            if good is not None:
                _write_bytes(path, good)
                _tell(path, "was missing and was restored from its checksummed backup")
                return json.loads(good.decode("utf-8"))
        return default
    # any other OSError (permissions, a dying disk) propagates: "can't read" is never "empty"
    problem = ""
    try:
        data = json.loads(blob.decode("utf-8"))
        if validate is not None and not validate(data):
            problem = f"wrong shape: {type(data).__name__}"
    except ValueError as exc:
        problem = f"not valid JSON ({type(exc).__name__})"
        data = None
    if not problem:
        return data
    damaged = blob.decode("utf-8", "replace")
    quarantine(path)
    good = verified_backup(path, validate)
    if good is None:
        restored = salvage(damaged, None) if salvage else None
        if restored is not None:
            write_json(path, restored)
            _tell(path, f"was damaged ({problem}); what could be salvaged was kept, the damaged copy is next to it")
            return restored
        _tell(path, f"is damaged ({problem}) and has NO verified backup: nothing will be sent until it is fixed")
        raise StateCorrupt(path, problem)
    restored = json.loads(good.decode("utf-8"))
    if salvage:
        restored = salvage(damaged, restored)
    write_json(path, restored)
    _tell(path, f"was damaged ({problem}) and was restored from its checksummed backup")
    return restored
