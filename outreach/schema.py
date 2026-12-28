"""Additive managed state. All DDL runs under migration.locked in the host database."""

TABLES = {
    "outreach_mailbox": """box TEXT PRIMARY KEY CHECK(box!='primary'), address TEXT UNIQUE NOT NULL,
 domain TEXT NOT NULL, enabled INTEGER NOT NULL DEFAULT 0 CHECK(enabled IN (0,1)),
 seeded INTEGER NOT NULL, initial INTEGER NOT NULL, paused TEXT, halved INTEGER DEFAULT 0""",
    "outreach_audit": """seq INTEGER PRIMARY KEY, at INTEGER NOT NULL, kind TEXT NOT NULL, ref TEXT NOT NULL, detail TEXT NOT NULL""",
    "outreach_quality": """id INTEGER PRIMARY KEY CHECK(id=1), path TEXT NOT NULL,
 approved_at INTEGER NOT NULL, due INTEGER, scores TEXT NOT NULL, reviews TEXT NOT NULL""",
    "outreach_dispatch": """job_key TEXT PRIMARY KEY, channel TEXT NOT NULL, box TEXT NOT NULL,
 domain TEXT NOT NULL, recipient_domain TEXT NOT NULL, day TEXT NOT NULL, at INTEGER NOT NULL,
 next_at INTEGER NOT NULL, segments INTEGER NOT NULL CHECK(segments IN (0,1)), UNIQUE(box,at)""",
    "outreach_feed": """job_key TEXT PRIMARY KEY, channel TEXT NOT NULL CHECK(channel IN ('email','sms')),
 due INTEGER NOT NULL, payload TEXT NOT NULL, fingerprint TEXT NOT NULL,
 status TEXT NOT NULL DEFAULT 'pending', lease INTEGER, last_reason TEXT,
 excluded TEXT, changed INTEGER NOT NULL""",
    "outreach_event": """event_key TEXT PRIMARY KEY, origin TEXT NOT NULL, source_id TEXT NOT NULL,
 kind TEXT NOT NULL, payload TEXT NOT NULL, at INTEGER NOT NULL, UNIQUE(origin,source_id)""",
    "outreach_cursor": """stream TEXT PRIMARY KEY, position INTEGER NOT NULL""",
    "outreach_feedback": """event_key TEXT PRIMARY KEY, job_key TEXT, box TEXT NOT NULL,
 kind TEXT NOT NULL, at INTEGER NOT NULL, UNIQUE(job_key,kind)""",
    "outreach_segment": """job_key TEXT PRIMARY KEY, characters INTEGER NOT NULL, units INTEGER NOT NULL, encoding TEXT NOT NULL,
 segments INTEGER NOT NULL, accepted INTEGER NOT NULL, at INTEGER NOT NULL""",
    "outreach_reconcile": """job_key TEXT PRIMARY KEY, since INTEGER NOT NULL, last_checked INTEGER,
 result TEXT, escalated INTEGER DEFAULT 0, resolved INTEGER DEFAULT 0""",
}
INDEXES = {
    "outreach_due": "outreach_feed(status,channel,due)",
    "outreach_slots": "outreach_dispatch(day,channel,at)",
    "outreach_dom": "outreach_dispatch(domain,at)",
    "outreach_recipient": "outreach_dispatch(recipient_domain,at)",
    "outreach_history": "outreach_audit(kind,ref,seq)",
    "outreach_health": "outreach_feedback(box,at)",
}


def install(con):
    for name, ddl in TABLES.items():
        con.exec_driver_sql(f"CREATE TABLE IF NOT EXISTS {name} ({ddl})")
        actual = con.exec_driver_sql(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name=?", (name,)
        ).scalar()
        if actual.split("(", 1)[1] != ddl + ")":
            raise ValueError("unexpected managed schema " + name)
    for name, ddl in INDEXES.items():
        con.exec_driver_sql(f"CREATE INDEX IF NOT EXISTS {name} ON {ddl}")


def uninstall(con):
    for name in TABLES:
        if con.exec_driver_sql(f"SELECT 1 FROM {name} LIMIT 1").first():
            raise ValueError("managed history exists")
    for name in reversed(TABLES):
        con.exec_driver_sql(f"DROP TABLE {name}")
