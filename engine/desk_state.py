"""Private, process-safe production state shared by the national desk."""
from __future__ import annotations

import contextlib
import fcntl
import json
import os
import sqlite3
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def directory():
    return Path(os.environ.get("NATIONAL_AUTOPILOT_STATE_DIR") or os.environ.get("DESK_STATE_DIR") or ROOT / "state")


def read(path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return default


@contextlib.contextmanager
def lock(path, *, blocking=True):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with open(path, "a+", opener=lambda name, flags: os.open(name, flags, 0o600)) as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB))
        except BlockingIOError:
            yield False
            return
        try:
            yield True
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


def atomic(path, content):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as handle:
        tmp = Path(handle.name)
        try:
            handle.write(content if isinstance(content, bytes) else content.encode("utf-8"))
            handle.flush()
            os.fsync(handle.fileno())
        except BaseException:
            tmp.unlink(missing_ok=True)
            raise
    try:
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


@contextlib.contextmanager
def edit(path, default, *, lock_path=None):
    with lock(lock_path or path.with_name("." + path.name + ".lock")):
        value = read(path, default)
        yield value
        atomic(path, json.dumps(value, ensure_ascii=False, indent=1, allow_nan=False) + "\n")


@contextlib.contextmanager
def database(name, schema="", *, root=None):
    path = (root or directory()) / name
    from engine import sqlite_safe
    sqlite_safe.ensure_private(path)                             # v7.3: never os.close() a descriptor to a live database (drops our locks)
    con = sqlite3.connect(path, timeout=30)
    con.row_factory = sqlite3.Row
    try:
        con.execute("PRAGMA busy_timeout=30000")                 # v7.3: 30 s for every shared state database
        con.execute("PRAGMA synchronous=NORMAL")                 # durable in WAL against a process kill; the WAL is set just below
        # A simultaneous first PRAGMA journal_mode cannot wait on another reader's upgrade.
        with lock(path.with_name("." + path.name + ".init.lock")):
            if con.execute("PRAGMA journal_mode").fetchone()[0].lower() != "wal":
                con.execute("PRAGMA journal_mode=WAL")
            if schema:
                con.executescript(schema)
        with con:
            yield con
    finally:
        con.close()
