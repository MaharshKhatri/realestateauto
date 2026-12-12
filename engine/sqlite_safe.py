"""v7.3: create a shared SQLite file without ever opening a raw file descriptor to it.

On Linux, POSIX advisory locks belong to the process, and closing ANY descriptor to a file drops every lock the process holds on it
(sqlite.org/howtocorrupt.html, section 2.2.1). desk_state.database() and ComplianceLedger.__init__ ran os.close(os.open(db)) on every call,
so one thread opening the ledger silently unlocked another thread's write: the SMS ledger went "malformed" twice on Dec 11-12. Here the
file is created by sqlite3 itself (which keeps its own descriptors) and only chmod'ed (by path, no descriptor) when it is new."""
from __future__ import annotations

import contextlib
import os
import sqlite3
from pathlib import Path

BUSY_MS = 30000


def ensure_private(path: str | Path) -> None:
    """Make sure the database file exists with mode 600. Never opens a file descriptor to an existing file."""
    path = Path(path)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if path.exists():
        return
    con = sqlite3.connect(path, timeout=BUSY_MS / 1000)
    con.close()
    with contextlib.suppress(OSError):
        os.chmod(path, 0o600)


def tune(con: sqlite3.Connection) -> sqlite3.Connection:
    """One connection recipe for every shared database: 30 s busy wait, WAL, synchronous=NORMAL."""
    con.execute(f"PRAGMA busy_timeout={BUSY_MS}")
    if str(con.execute("PRAGMA journal_mode").fetchone()[0]).lower() != "wal":
        con.execute("PRAGMA journal_mode=WAL")
    con.execute("PRAGMA synchronous=NORMAL")
    return con
