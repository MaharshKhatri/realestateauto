"""The desk without the Mac (learned 2026-11-03: the operator can't keep a laptop plugged in and open).

GitHub Actions (.github/workflows/desk.yml) runs the desk every 15 minutes on GitHub's servers, which reach Gmail
directly (SMTP 465 / IMAP 993). Three repository secrets turn it on: SMTP_USER, SMTP_APP_PASSWORD and DESK_KEY (any
long random string). Nothing else is needed from the operator.

State between runs:
* The working copy (database + operator settings + the calendar sign-in) lives in the Actions cache as ONE file,
  `data/cloud/state.enc`, AES-256-GCM under a key derived from DESK_KEY. The repository is public: the cache is never
  readable without that secret, and no run prints anything but counts (logs are public too).
* Every evening the run e-mails itself an encrypted backup (to its own Gmail Sent folder). If the cache is ever lost,
  the next run restores the newest backup.

The handoff from the Mac (no command, no file to move):
1. The first cloud run finds no state and e-mails itself "[njw-cloud] ready for the handoff" with its public key
   (X25519, derived from DESK_KEY; the private half never leaves the run).
2. The Mac's autopilot daemon sees that message in Sent (read-only IMAP), packs its database + settings + calendar
   sign-in, seals them to that public key (only the cloud can open them), mails them to itself in parts under Gmail's
   size limit, and goes idle (it keeps only self-update and the config hand-over).
3. The next cloud run opens the bundle and takes over. Later calendar sign-ins on the Mac reach the cloud the same way
   ("config" bundles).
"""
from __future__ import annotations

import base64
import email
import hashlib
import imaplib
import io
import json
import logging
import os
import re
import secrets
import smtplib
import time as _time
import sqlite3
import subprocess
import sys
import tarfile
import tempfile
from datetime import date, datetime, timedelta
from email.message import EmailMessage
from email import policy
from pathlib import Path
from typing import Any

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey, X25519PublicKey
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

log = logging.getLogger(__name__)

ROOT = Path(__file__).resolve().parent.parent
STATE_DIR = ROOT / "data" / "cloud"
# 2026-11-15 (the operator: value the 2,673 tri-state listings so the comp audit and openers can reach them): a night
# value run that leaves this many unvalued listings writes VALUE_MORE, and desk.yml starts another value run instead of
# night.yml while the next one still ends before the 5:17 AM refresh (last start 3:45 AM)
VALUE_MORE = STATE_DIR / "value_more"
VALUE_MORE_MIN_LEFT = 50
DAY_VALUE_CAP, DAY_VALUE_MINUTES = 8, 2.0      # unvalued listings priced in every daytime run (was 4 in 1 minute)
REVALUE_MINUTES = 35                          # task `revalue`: the flagged-comps backlog, live, fixers first
FLAG = ROOT / "data" / "runtime_cloud.json"          # on the Mac: the desk now runs in the cloud
SUBJECT_READY = "[njw-cloud] ready for the handoff"
SUBJECT_BUNDLE = "[njw-bundle]"
PART_BYTES = 12_000_000                              # x 4/3 for base64 = 16 MB, under Gmail's 25 MB per message
MAGIC_SEAL, MAGIC_LOCK = b"NJWS1", b"NJWL1"
# What a bundle may carry, and nothing else (no .env: the cloud has its own secrets).
DB_NAME = "wholesaling.db"
CONFIG_FILES = ("config/settings.local.yaml", "config/token.json", "config/credentials.json")
_SUBJECT = re.compile(r"\[njw-bundle\] (db|config) (\d{8}T\d{6}) (\d+)/(\d+)")


class CloudError(RuntimeError):
    pass


# -- keys --------------------------------------------------------------------------------------------------------
def _hkdf(secret: bytes, info: bytes) -> bytes:
    return HKDF(algorithm=hashes.SHA256(), length=32, salt=b"njw-cloud-desk", info=info).derive(secret)


def private_key(desk_key: str) -> X25519PrivateKey:
    return X25519PrivateKey.from_private_bytes(_hkdf(desk_key.encode(), b"handoff x25519"))


def public_line(r: dict[str, Any]) -> dict[str, Any]:
    """What the (public) run log may print: scalars, plus `item_status`, the per-item list of "index:action:ok|err=Class/code"
    strings (no street, name or e-mail). Everything else (lists of ids, text) stays out."""
    return {k: v for k, v in r.items() if isinstance(v, (int, float, str, bool))
            or (k == "item_status" and isinstance(v, list) and all(isinstance(x, str) for x in v))}


def public_hex(desk_key: str) -> str:
    return private_key(desk_key).public_key().public_bytes(serialization.Encoding.Raw,
                                                           serialization.PublicFormat.Raw).hex()


def seal(data: bytes, public_key_hex: str) -> bytes:
    """Encrypt to the cloud's public key: only the holder of DESK_KEY can open it (ephemeral X25519 + AES-256-GCM)."""
    eph = X25519PrivateKey.generate()
    eph_pub = eph.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    key = _hkdf(eph.exchange(X25519PublicKey.from_public_bytes(bytes.fromhex(public_key_hex))), b"seal")
    nonce = secrets.token_bytes(12)
    head = MAGIC_SEAL + eph_pub + nonce
    return head + AESGCM(key).encrypt(nonce, data, head)


def unseal(blob: bytes, desk_key: str) -> bytes:
    if not blob.startswith(MAGIC_SEAL):
        raise CloudError("not a sealed bundle")
    eph_pub, nonce = blob[5:37], blob[37:49]
    key = _hkdf(private_key(desk_key).exchange(X25519PublicKey.from_public_bytes(eph_pub)), b"seal")
    return AESGCM(key).decrypt(nonce, blob[49:], blob[:49])


def lock(data: bytes, desk_key: str) -> bytes:
    nonce = secrets.token_bytes(12)
    return MAGIC_LOCK + nonce + AESGCM(_hkdf(desk_key.encode(), b"cache")).encrypt(nonce, data, MAGIC_LOCK)


def unlock(blob: bytes, desk_key: str) -> bytes:
    if not blob.startswith(MAGIC_LOCK):
        raise CloudError("not a locked state file")
    return AESGCM(_hkdf(desk_key.encode(), b"cache")).decrypt(blob[5:17], blob[17:], MAGIC_LOCK)


# -- bundles -----------------------------------------------------------------------------------------------------
def make_bundle(root: Path = ROOT, *, db: bool = True, preset: int = 6) -> bytes:
    """tar.xz of a consistent database copy (VACUUM INTO, safe while it's in use) + the operator's local config."""
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:xz", preset=preset) as tar, tempfile.TemporaryDirectory() as tmp:
        if db:
            src = root / DB_NAME
            if not src.is_file():
                raise CloudError(f"no database at {src}")
            copy = Path(tmp) / DB_NAME
            con = sqlite3.connect(str(src), timeout=120)
            try:
                con.execute("VACUUM INTO ?", (str(copy),))
            finally:
                con.close()
            tar.add(copy, arcname=DB_NAME)
        for name in CONFIG_FILES:
            p = root / name
            if p.is_file():
                tar.add(p, arcname=name)
    return buf.getvalue()


def apply_bundle(data: bytes, root: Path = ROOT, *, db: bool = True) -> list[str]:
    """Write the bundle's files into place. Only the known names are accepted (no paths from outside)."""
    allowed = set(CONFIG_FILES) | ({DB_NAME} if db else set())
    written = []
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:xz") as tar:
        for m in tar.getmembers():
            if not m.isfile() or m.name not in allowed:
                continue
            f = tar.extractfile(m)
            if f is None:
                continue
            dest = root / m.name
            dest.parent.mkdir(parents=True, exist_ok=True)
            tmp = dest.with_name(dest.name + ".incoming")
            body = f.read()
            if m.name == "config/settings.local.yaml" and dest.is_file():
                body = _keep_desk_settings(dest.read_text(), body)
            tmp.write_bytes(body)
            os.replace(tmp, dest)
            if m.name == "config/token.json":
                dest.chmod(0o600)
            written.append(m.name)
    return written


def _keep_desk_settings(current: str, incoming: bytes) -> bytes:
    """A config bundle from the Mac brings its settings.local.yaml (a new calendar sign-in), but the operator details
    changed on the desk from a chat note stay (2026-11-06: the Mac's re-connect put the old phone back into every
    script and e-mail). Those keys are listed under cloud_desk.operator_keys; everything else comes from the Mac."""
    import yaml
    from engine.operator_setup import HEADER
    try:
        old = yaml.safe_load(current) or {}
        new = yaml.safe_load(incoming.decode("utf-8")) or {}
    except (yaml.YAMLError, UnicodeDecodeError):
        return incoming
    if not isinstance(old, dict) or not isinstance(new, dict):
        return incoming
    keep = old.get("cloud_desk") if isinstance(old.get("cloud_desk"), dict) else {}
    keys = [k for k in (keep.get("operator_keys") or []) if k in OPERATOR_FIELDS]
    old_op = old.get("operator") if isinstance(old.get("operator"), dict) else {}
    if not keys or not any(k in old_op for k in keys):
        return incoming
    op = new.get("operator") if isinstance(new.get("operator"), dict) else {}
    for k in keys:
        if k in old_op:
            op[k] = old_op[k]
    new["operator"], new["cloud_desk"] = op, keep
    return (HEADER + yaml.safe_dump(new, sort_keys=False, allow_unicode=True)).encode("utf-8")


# -- Gmail as the courier ----------------------------------------------------------------------------------------
def _smtp(smtp_factory: Any = None) -> Any:
    from engine import agent_outreach as ao
    return (smtp_factory or ao.smtp_connection)()


def _send_self(user: str, password: str, subject: str, body: str, attachment: bytes | None = None,
               filename: str = "part.bin", smtp_factory: Any = None) -> None:
    from core.mail import clean_app_password
    msg = EmailMessage()
    from core.mail import sender_address
    msg["From"], msg["To"], msg["Subject"] = sender_address(user), user, subject
    msg.set_content(body)
    if attachment is not None:
        msg.add_attachment(attachment, maintype="application", subtype="octet-stream", filename=filename)
    with _smtp(smtp_factory) as smtp:
        smtp.login(user, clean_app_password(password))
        smtp.send_message(msg)


def _send_self_files(user: str, password: str, subject: str, body: str, files: list[Path],
                     smtp_factory: Any = None) -> None:
    """A note to the operator's own inbox with PDFs attached (the weekly deal digests)."""
    from core.mail import clean_app_password
    msg = EmailMessage()
    from core.mail import sender_address
    msg["From"], msg["To"], msg["Subject"] = sender_address(user), user, subject
    msg.set_content(body)
    for f in files:
        if Path(f).suffix.lower() == ".html":
            msg.add_attachment(Path(f).read_bytes(), maintype="text", subtype="html", filename=Path(f).name)
        else:
            msg.add_attachment(Path(f).read_bytes(), maintype="application", subtype="pdf", filename=Path(f).name)
    with _smtp(smtp_factory) as smtp:
        smtp.login(user, clean_app_password(password))
        smtp.send_message(msg)


SUBJECT_DIGEST = "[njw-digest]"


def send_digests(user: str, password: str, *, now: datetime | None = None, smtp_factory: Any = None,
                 out_dir: Path | None = None, per_mail: int = 10, digests: bool = True) -> dict[str, int]:
    """Task `digest` (2026-11-09 pivot): one-page Weekly Deal Digests for the named flippers and the top multi-buy
    LLCs (engine/deal_desk.py), mailed to the operator's own inbox in batches as "[njw-digest] <date> i/n". The
    operator forwards each PDF to the buyer it names. Counts only come back (the run log is public)."""
    import tempfile
    from db.database import session_scope
    from engine import deal_desk
    from engine import gmail_autopilot as gm
    day = gm.now_eastern(now).date()
    with tempfile.TemporaryDirectory() as tmp:
        folder = Path(out_dir or tmp)
        with session_scope() as s:
            if digests:
                pairs = deal_desk.write_all(s, folder, today=day)
            else:
                pairs = [(d, folder / "-") for d in deal_desk.build_digests(
                    s, deal_desk.select_buyers(s, today=day), day)]
            deal_desk.seed_prospects(s, [d for d, _ in pairs])
            agents = deal_desk.flipper_agents(s, 50, today=day)
            stages = deal_desk.pipeline_counts(s)
        batches = [pairs[i:i + per_mail] for i in range(0, len(pairs), per_mail)] if digests else []
        for i, batch in enumerate(batches, 1):
            _send_self_files(user, password, f"{SUBJECT_DIGEST} {day:%Y-%m-%d} {i}/{len(batches)}",
                             deal_desk.summary_text(batch), [p for _, p in batch], smtp_factory)
        csv_path = folder / f"flipper_connected_agents_{day:%Y%m%d}.csv"
        csv_path.write_bytes(deal_desk.agents_csv(agents))
        _send_self_files(user, password, f"[njw-agents] {day:%Y-%m-%d} top {len(agents)} flipper-connected agents",
                         "Listing agents closest to the flippers (score: +5 per flip resale they list, +0.5 per active "
                         "cash-buyer family in the town for each fixer listing, capped at 12, +3 if they already wrote back to you).\n"
                         "Pipeline: " + ", ".join(f"{k} {v}" for k, v in stages.items()), [csv_path], smtp_factory)
    return {"digests": len(pairs), "digest_rows": sum(len(d.rows) for d, _ in pairs), "digest_mails": len(batches),
            "flipper_agents": len(agents), **{f"prospects_{k}": v for k, v in stages.items()}}


def send_bundle(user: str, password: str, sealed: bytes, kind: str, *, now: datetime | None = None,
                smtp_factory: Any = None) -> int:
    stamp = (now or datetime.now()).strftime("%Y%m%dT%H%M%S")
    digest = hashlib.sha256(sealed).hexdigest()
    parts = [sealed[i:i + PART_BYTES] for i in range(0, len(sealed), PART_BYTES)] or [b""]
    for i, part in enumerate(parts, 1):
        _send_self(user, password, f"{SUBJECT_BUNDLE} {kind} {stamp} {i}/{len(parts)}",
                   "Encrypted deal-desk bundle (it opens only in your cloud desk). Keep it: it is also a backup.\n"
                   f"sha256={digest}\nbytes={len(sealed)}\n", part, f"njw-{kind}-{stamp}-{i}.bin", smtp_factory)
    return len(parts)


def _sent_subjects(user: str, password: str, days: int) -> tuple[Any, list[tuple[int, str]]]:
    from engine import gmail_autopilot as gm
    mb = gm.Mailbox(user, password, mailbox="\\Sent")
    mb.__enter__()
    since = date.today() - timedelta(days=days)
    uids = mb.search(0, since)
    out = []
    for uid, raw in mb.headers(uids).items():
        head = gm.parse_headers(raw, uid, mb.uidvalidity)
        out.append((uid, head.subject or ""))
    return mb, out


def ready_key(user: str, password: str, days: int = 30) -> str | None:
    """The cloud's public key from its newest "ready for the handoff" message, if there is one."""
    mb, subjects = _sent_subjects(user, password, days)
    try:
        for uid, subject in sorted(subjects, reverse=True):
            if subject.startswith(SUBJECT_READY):
                m = re.search(r"public_key=([0-9a-f]{64})", _body_text(mb.message(uid)))
                if m:
                    return m.group(1)
        return None
    finally:
        mb.__exit__(None, None, None)


def post_ready(user: str, password: str, desk_key: str, *, smtp_factory: Any = None) -> None:
    _send_self(user, password, SUBJECT_READY,
               "Your cloud deal desk is set up and waiting for the database from your Mac.\n"
               "Nothing to do: the next time your Mac is open, it hands everything over by itself and goes quiet.\n\n"
               f"public_key={public_hex(desk_key)}\n", smtp_factory=smtp_factory)


def _body_text(raw: bytes) -> str:
    msg = email.message_from_bytes(raw, policy=policy.default)
    part = msg.get_body(preferencelist=("plain",))
    return part.get_content() if part is not None else ""


def _attachment(raw: bytes) -> bytes:
    msg = email.message_from_bytes(raw, policy=policy.default)
    for part in msg.iter_attachments():
        return part.get_payload(decode=True) or b""
    return b""


def latest_bundle(user: str, password: str, kind: str, *, newer_than: str | None = None,
                  days: int = 30) -> tuple[str, bytes] | None:
    """(stamp, sealed bytes) of the newest complete bundle of this kind in Sent, checked against its SHA-256."""
    mb, subjects = _sent_subjects(user, password, days)
    try:
        sets: dict[str, dict[int, int]] = {}
        totals: dict[str, int] = {}
        for uid, subject in subjects:
            m = _SUBJECT.search(subject)
            if m and m.group(1) == kind:
                stamp, i, n = m.group(2), int(m.group(3)), int(m.group(4))
                sets.setdefault(stamp, {})[i] = uid
                totals[stamp] = n
        for stamp in sorted(sets, reverse=True):
            if newer_than and stamp <= newer_than:
                return None
            parts = sets[stamp]
            if set(parts) != set(range(1, totals[stamp] + 1)):
                continue                                  # still arriving, or a part is missing: try an older one
            raws = [mb.message(parts[i]) for i in range(1, totals[stamp] + 1)]
            want = re.search(r"sha256=([0-9a-f]{64})", _body_text(raws[0]))
            blob = b"".join(_attachment(r) for r in raws)
            if want and hashlib.sha256(blob).hexdigest() == want.group(1):
                return stamp, blob
            log.warning("cloud desk: bundle %s %s failed its checksum", kind, stamp)
        return None
    finally:
        mb.__exit__(None, None, None)


# -- the Mac side ------------------------------------------------------------------------------------------------
def mac_handoff(*, root: Path = ROOT, now: datetime | None = None, smtp_factory: Any = None) -> dict[str, Any]:
    """Called by the Mac's daemon. "local": keep running the desk here; "handed_off" / "idle": the cloud runs it."""
    from engine import gmail_autopilot as gm
    flag = root / FLAG.relative_to(ROOT)
    creds = gm.credentials()
    if not creds:
        return {"state": "local", "reason": "no Gmail credentials"}
    user, pw = creds
    token = root / "config" / "token.json"
    if flag.exists():
        info = json.loads(flag.read_text())
        mtime = token.stat().st_mtime if token.exists() else 0
        if mtime > float(info.get("token_mtime") or 0):
            # A new calendar sign-in on the Mac (setup-calendar): pass it to the cloud.
            send_bundle(user, pw, seal(make_bundle(root, db=False), info["public_key"]), "config", now=now,
                        smtp_factory=smtp_factory)
            info["token_mtime"] = mtime
            flag.write_text(json.dumps(info))
            return {"state": "idle", "sent": "config"}
        return {"state": "idle"}
    pub = ready_key(user, pw)
    if not pub:
        return {"state": "local"}
    parts = send_bundle(user, pw, seal(make_bundle(root, db=True), pub), "db", now=now, smtp_factory=smtp_factory)
    flag.parent.mkdir(parents=True, exist_ok=True)
    flag.write_text(json.dumps({"public_key": pub, "handed_off_at": (now or datetime.now()).isoformat(timespec="seconds"),
                                "parts": parts, "token_mtime": token.stat().st_mtime if token.exists() else 0}))
    return {"state": "handed_off", "parts": parts}


# -- the cloud side ----------------------------------------------------------------------------------------------
def _env() -> tuple[str, str, str] | None:
    user, pw, key = (os.environ.get(k, "").strip() for k in ("SMTP_USER", "SMTP_APP_PASSWORD", "DESK_KEY"))
    return (user, pw, key) if user and pw and len(key) >= 16 else None


def _state_get(key: str) -> Any:
    from db.database import session_scope
    from db.models import SwarmState
    with session_scope() as s:
        row = s.get(SwarmState, "cloud_desk")
        return (row.value_json or {}).get(key) if row else None


def _state_set(**values: Any) -> None:
    from db.database import session_scope
    from db.models import SwarmState
    with session_scope() as s:
        row = s.get(SwarmState, "cloud_desk")
        if row is None:
            row = SwarmState(key="cloud_desk", value_json={})
            s.add(row)
        row.value_json = {**(row.value_json or {}), **values}


def cloud_run(task: str = "run", *, root: Path = ROOT, now: datetime | None = None, smtp_factory: Any = None,
              approve_id: int | None = None, lead_id: int | None = None, note: str | None = None) -> dict[str, Any]:
    """One GitHub Actions run. Returns counts only (the run log is public)."""
    env = _env()
    if env is None:
        return {"state": "not_configured"}
    user, pw, desk_key = env
    state = root / STATE_DIR.relative_to(ROOT) / "state.enc"
    # The public key is safe to print: a Claude chat seals its notes to it (see open_note).
    out: dict[str, Any] = {"state": "ok", "pub": public_hex(desk_key)}
    if state.exists():
        apply_bundle(unlock(state.read_bytes(), desk_key), root)
    if not (root / DB_NAME).exists():
        got = latest_bundle(user, pw, "db")
        if got is None:
            if not ready_key(user, pw):
                post_ready(user, pw, desk_key, smtp_factory=smtp_factory)
                return {"state": "waiting_for_handoff", "ready_posted": True}
            return {"state": "waiting_for_handoff"}
        apply_bundle(unseal(got[1], desk_key), root)
        out["restored"] = got[0]
    _reload(root)
    from db.database import init_db
    init_db()
    try:
        cfg = latest_bundle(user, pw, "config", newer_than=_state_get("config_stamp"))
    except (OSError, imaplib.IMAP4.error) as exc:
        # Gmail dropped the line while looking for a config bundle from the Mac (2026-11-05: three runs failed with
        # TimeoutError / "abort" here, before any work). It's looked for again on the next run.
        cfg = None
        out["config_check"] = type(exc).__name__
    if cfg is not None:
        apply_bundle(unseal(cfg[1], desk_key), root, db=False)
        _state_set(config_stamp=cfg[0])
        _reload(root)
        out["config"] = cfg[0]
        if (root / "config" / "token.json").exists():
            # A new calendar sign-in from the Mac: the 7-day 🔑 reminder counts from now, not from the old one.
            from db.database import session_scope
            from engine import gcal_sync
            with session_scope() as s:
                gcal_sync.note_reconnected(s, gm_now(now))
    try:
        out.update(_work(task, approve_id=approve_id, lead_id=lead_id, now=now, smtp_factory=smtp_factory, user=user,
                         pw=pw, desk_key=desk_key, root=root, note=note))
    finally:
        state.parent.mkdir(parents=True, exist_ok=True)
        state.write_bytes(lock(make_bundle(root, db=True, preset=1), desk_key))     # fast: it's rewritten every run
    return out


def calendar_code(error: str) -> str:
    """A calendar sync error as a short code that is safe for the public run log (no Google message text, no event
    ids): busy-429 / busy-403 (Google's limits), offline-TimeoutError, auth (sign in again), error-400, error."""
    e = error or ""
    m = re.search(r"Google is busy \((\d{3})\)", e)
    if m:
        return "busy-" + m.group(1)
    m = re.search(r"can't reach Google \((\w+)\)", e)
    if m:
        return "offline-" + m.group(1)
    if "sign-in expired" in e or "refused the request" in e or "setup-calendar" in e:
        return "auth"
    m = re.search(r"Google said (\d{3})", e)
    return "error-" + m.group(1) if m else "error"


def gm_now(now: datetime | None) -> datetime:
    from engine.gmail_autopilot import now_eastern
    return now_eastern(now)


# -- notes from the operator's Claude chat -------------------------------------------------------------------------
def seal_note(items: list[dict[str, Any]] | dict[str, Any], public_key_hex: str) -> str:
    """What a Claude chat sends after the operator's calls: JSON sealed to the desk's public key, base64 for the
    workflow input. The public run page shows only ciphertext, and only repository writers can dispatch a run."""
    data = json.dumps(items if isinstance(items, list) else [items], separators=(",", ":")).encode()
    if len(data) > 12_000:                       # a workflow input holds 65,535 characters: big notes travel compressed
        import zlib
        data = b"Z1" + zlib.compress(data, 9)
    return base64.b64encode(seal(data, public_key_hex)).decode()


def open_note(blob: str, desk_key: str) -> list[dict[str, Any]]:
    raw = unseal(base64.b64decode(blob), desk_key)
    if raw.startswith(b"Z1"):                    # compressed by seal_note (JSON never starts with "Z")
        import zlib
        raw = zlib.decompress(raw[2:])
    data = json.loads(raw)
    return data if isinstance(data, list) else [data]


OPERATOR_FIELDS = ("phone", "name", "company_name", "mailing_address", "intro")


def set_operator(values: dict[str, Any]) -> dict[str, str]:
    """Change the operator's own details on the desk (a new business phone, 2026-11-04). Only the known fields; the
    phone must be a 10-digit US number and is stored as (xxx) xxx-xxxx, like My Setup."""
    from engine import operator_setup
    clean: dict[str, str] = {}
    for key, value in values.items():
        if key not in OPERATOR_FIELDS or value is None or not str(value).strip():
            continue
        text = re.sub(r"\s+", " ", str(value)).strip()
        if key == "phone":
            d = operator_setup._digits(text)
            if len(d) != 10:
                raise ValueError("phone must have 10 digits")
            text = f"({d[:3]}) {d[3:6]}-{d[6:]}"
        clean[key] = text
    for key, text in clean.items():
        operator_setup.save_preference("operator", key, text)
    if clean:
        # Remembered, so a later config bundle from the Mac (its own, older settings.local.yaml) doesn't undo them.
        from core.config import settings
        had = list((settings().get("cloud_desk") or {}).get("operator_keys") or [])
        operator_setup.save_preference("cloud_desk", "operator_keys", sorted(set(had) | set(clean)))
    return clean


def fallback_code(reason: str) -> str:
    """A short public code for why the desk wrote no number (the reason text itself can name a price)."""
    r = reason.lower()
    for code, words in (("old_comps", ("comparable sales are old", "old comps")), ("no_sqft", ("living area",)),
                        ("hold", ("hold", "pre-flight")), ("retail", ("retail", "move-in")),
                        ("frfpa", ("frfpa", "occupancy", "82%")), ("sent_above_final", ("already", "above")),
                        ("not_underwritten", ("not underwritten", "no valuation")), ("verdict", ("verdict", "skip"))):
        if any(w in r for w in words):
            return code
    return "other"


def rotation_fresh(hours: float = 6) -> bool:
    """A rotation harvest moved the cursor in the last `hours` (swarm_state stale_rotation "at", UTC)."""
    from agents.scrapers.stale_listing_distress_agent import ROTATION_KEY
    from db.database import session_scope
    from db.models import SwarmState, utcnow
    with session_scope() as s:
        st = s.get(SwarmState, ROTATION_KEY)
        at = ((st.value_json or {}) if st else {}).get("at")
    if not at:
        return False
    try:
        when = datetime.fromisoformat(str(at)).replace(tzinfo=None)
    except ValueError:
        return False
    return (utcnow() - when).total_seconds() < hours * 3600


def apply_note(blob: str, desk_key: str, *, now: datetime | None = None, smtp_factory: Any = None) -> dict[str, Any]:
    """Each item names a lead and what the operator said or wants, applied through the normal gates:

    - "reply": text for the agent, sent in their Gmail thread with the signature, mailing address and opt-out
      (`send_custom_reply`); "price" attaches the 1-page offer at that price (refused above the walk-away unless
      "over_walkaway", which only the operator decides, e.g. when the stored valuation is for the wrong parcel);
    - "call": a call outcome (NO_ANSWER, LEFT_VM, SPOKE_WARM_FOLLOWUP, SPOKE_NEEDS_OFFER, SPOKE_NOT_INTERESTED, ...)
      with "notes" and "followup_at" (Eastern, ISO), logged with `crm.log_call` after any reply, so its follow-up
      (the next call on the calendar) wins; "followup_at" with no "call" sets the lead's next touch after the reply
      (a check-in date the agent agreed to);
    - "agent_phone": a better number for the listing agent (a cell the office gave out), saved on the agent's card
      ("agent_name" with it: the office named a different person, saved as her own contact);
    - "code" (+ "result", "notes", "date"): a call-sheet result, resolved on that day's frozen sheet;
    - "street" in place of "lead": the lead found by its street ("25 Specimen Blvd Ave"), a unique match only;
    - "agent_email" (+ "agent_name"): the person now handling the listing (an agent's "contact Geri, I've CC'd her"),
      saved as the lead's listing-agent e-mail; a "reply" in the same item goes to that address in the thread;
    - "operator" (no "lead"): the operator's own details for every e-mail, LOI, script and voicemail line, e.g.
      {"operator": {"phone": "9085550100"}} (validated like My Setup, saved in the desk's settings.local.yaml).
    - "sqft" / "beds" / "baths": facts the agent gave (an e-mail, a call), saved on the property, and the house is
      re-valued live, so an "agree to nothing (the living area isn't on record)" row can get a real number;
    - "close_replies": a short reason; every reply still waiting on the lead is closed (dismissed) with it, so the
      desk sends nothing more on it (the operator or Claude settled it: a call, a polite no, a "sharing with the
      sellers"); "channel" (call / email) is how the "call" outcome was heard;
    - "dead": a short reason ("seller_passed", "hard_pass"): the deal is over: the lead goes DEAD, its follow-up is
      cleared, it is human-only (deal_locks.mark_dead: nothing automatic ever goes to that agent about it, and
      agent_outreach.deliver refuses any e-mail on it), every waiting reply is closed with the reason and the lead's
      notes get "dead: <reason>" (run log: dead_marked);
    - "quiet_checkback_days": N (1-365): every waiting reply is closed with no e-mail and the next touch is N days out
      at 10:00 Eastern (run log: quiet_checkbacks);
    - "price": "firm" / "final" / "sent" with "{price}" in the reply: the desk's own locked number is written in and
      the LOI attached at it (`offer_math.note_price`); a house that may not get a number in writing (HOLD, no living
      area, old comps, retail, FRFPA, offered above today's final) is refused and nothing is sent;
    - "cold_guard": "reset" (no "lead"): start the bounce count over (engine/cold_guard.reset);
    - "unbounce": "<e-mail>" or a list (no "lead"): a bounce logged by mistake (a delivery-delay notice) is undone
      (agent_outreach.unbounce: off the bounced list and the cold-mail count, a target it closed reopened);
    - "uncount_bounce": "<e-mail>" or a list (no "lead"): a soft failure (dead server, full inbox) logged before
      2026-11-14 leaves the cold-mail bounce count; the address stays off every list (cold_guard.unlog_bounce);
    - "vip_agent": "<e-mail>" (+ "remove"): a VIP pocket-listing agent (engine/vip_agents.py);
    - "anthropic_key": "<key>" (no "lead"): the Claude API key for the batch burner (engine/ai_batch.py), stored only
      in the encrypted desk state;
    - "daniels_law" + "done" (no "lead"): the operator looked at that Daniel's Law request; "suppress_address" /
      "suppress_phone": a home address / phone the request named that the parser missed (source daniels_law);
    - "prospect" (no "lead"): a flipper's public business contacts / pitch stage for the Deal Desk pipeline
      ({"entity", "stage", "email", "website", "phone", "linkedin", "source", "notes", "next_touch", "fee"}).
    Counts only come back: the run log is public."""
    try:
        items = open_note(blob, desk_key)
    except Exception:                              # noqa: BLE001 - a bad note is reported, never printed
        return {"note_error": "unreadable"}
    items, held = hold_scheduled(items, now)
    out = apply_items(items, now=now, smtp_factory=smtp_factory) if items else {"note_done": 0}
    if held:
        out["note_scheduled"] = held
    return out


SCHEDULE_KEY = "scheduled_notes"


def _not_before(value: Any) -> datetime | None:
    """A note item's "not_before" (ISO; naive = Eastern) as naive Eastern, or None."""
    from engine.gmail_autopilot import now_eastern
    try:
        t = datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None
    return now_eastern(t).replace(tzinfo=None) if t.tzinfo else t


def hold_scheduled(items: list[Any], now: datetime | None = None) -> tuple[list[Any], int]:
    """Items with a future "not_before" wait in the encrypted desk state (swarm_state `scheduled_notes`) for the first
    desk run after that time (operator 2026-11-17: replies written at 2 AM go out at 8 AM, laptop open or not).
    Returns the items to apply now and how many were held."""
    from db.database import session_scope
    from db.models import SwarmState, utcnow
    from engine.gmail_autopilot import now_eastern
    t = now_eastern(now).replace(tzinfo=None)
    rest, later = [], []
    for i in items:
        wanted = isinstance(i, dict) and bool(i.get("not_before"))
        nb = _not_before(i.get("not_before")) if wanted else None
        if wanted and nb is None:
            # 2026-11-19 audit (M-P1-14): a "not_before" that doesn't parse ("tomorrow 8am") used to be dropped and the item
            # applied NOW, which is the opposite of what was asked (a 2 AM reply going out at 2 AM). It is rejected instead:
            # apply_items reports it as an item error and nothing in it runs.
            rest.append({"_reject": "not_before"})
        elif nb is not None and nb > t:
            later.append(i)
        else:
            rest.append({k: v for k, v in i.items() if k != "not_before"} if isinstance(i, dict) else i)
    if later:
        with session_scope() as s:
            row = s.get(SwarmState, SCHEDULE_KEY)
            if row is None:
                row = SwarmState(key=SCHEDULE_KEY, value_json={})
                s.add(row)
            queue = list((row.value_json or {}).get("items") or [])
            queue += [{"item": i, "queued_et": t.isoformat(timespec="seconds"),
                       "queued_utc": utcnow().isoformat(timespec="seconds")} for i in later]
            row.value_json = {"items": queue}
    return rest, len(later)


def _already_written(session: Any, item: dict[str, Any], queued_et: datetime, queued_utc: datetime) -> bool:
    """We wrote to this agent / prospect after the item was queued (the desk or the operator got there first)."""
    from sqlalchemy import select
    from db.models import FirmOutbox, Interaction
    from engine import agent_outreach as ao
    from engine import gmail_autopilot as gm
    if item.get("lead") or item.get("street"):
        try:
            lead_id = int(item["lead"]) if item.get("lead") else gm.resolve_lead(session, str(item["street"]))
        except Exception:                          # noqa: BLE001 - unresolvable: apply_items reports it
            return False
        return session.scalar(select(Interaction.id).where(
            Interaction.lead_id == lead_id, Interaction.occurred_at > queued_et,
            Interaction.outcome.in_(ao.TOUCH_OUTCOMES)).limit(1)) is not None
    ref = str(item.get("firm_reply") or "")
    if "@" in ref:
        return session.scalar(select(FirmOutbox.id).where(
            FirmOutbox.to_email == ref.strip().lower(), FirmOutbox.status == "sent",
            FirmOutbox.sent_at > queued_utc).limit(1)) is not None
    return False


def run_scheduled(now: datetime | None = None, smtp_factory: Any = None) -> dict[str, Any]:
    """Apply the held note items whose time has come (each desk run inside send hours, before the inbox step, so they
    go out ahead of the desk's own answers). An item whose agent / prospect already got an e-mail from us after it was
    queued is dropped (`scheduled_skipped`), never sent on top. Counts only."""
    from db.database import session_scope
    from db.models import SwarmState
    from engine.gmail_autopilot import now_eastern
    t = now_eastern(now).replace(tzinfo=None)
    with session_scope() as s:
        row = s.get(SwarmState, SCHEDULE_KEY)
        queue = list((row.value_json or {}).get("items") or []) if row is not None else []
        if not queue:
            return {}
        due, keep, skipped, dropped = [], [], 0, []
        for e in queue:
            item = dict(e.get("item") or {})
            nb = _not_before(item.get("not_before"))
            if nb is not None and nb > t:
                keep.append(e)
                continue
            qe = datetime.fromisoformat(e["queued_et"])
            qu = datetime.fromisoformat(e["queued_utc"])
            if _already_written(s, item, qe, qu):
                skipped += 1
                dropped.append(e)
                continue
            due.append(e)
    # 2026-11-18: each due item is applied on its own and leaves the queue only when it went through; a failed one
    # stays (up to 3 tries). A resend is impossible: `_already_written` drops an item whose agent / prospect already
    # got an e-mail from us after it was queued.
    out: dict[str, Any] = {}
    applied = failed = 0
    retry: list[dict[str, Any]] = []
    for e in due:
        item = {k: v for k, v in dict(e.get("item") or {}).items() if k != "not_before"}
        try:
            r = apply_items([item], now=now, smtp_factory=smtp_factory)
            ok = not r.get("note_errors") and not r.get("note_error") and int(r.get("note_done") or 0) > 0
        except Exception as exc:                   # noqa: BLE001 - kept for the next run, reported by name
            r, ok = {"note_error": type(exc).__name__}, False
        for k, v in r.items():
            if isinstance(v, int) and not isinstance(v, bool):
                key = f"scheduled_{k}" if k.startswith("note_") else k
                out[key] = int(out.get(key) or 0) + v
        if ok:
            applied += 1
        else:
            failed += 1
            tries = int(e.get("tries") or 0) + 1
            if tries < 3:
                retry.append({**e, "tries": tries})
    with session_scope() as s:
        row = s.get(SwarmState, SCHEDULE_KEY)
        current = list((row.value_json or {}).get("items") or []) if row is not None else []
        handled = {json.dumps(e.get("item"), sort_keys=True) for e in due + dropped}
        rest = [e for e in current if json.dumps(e.get("item"), sort_keys=True) not in handled]
        if row is not None:
            row.value_json = {"items": rest + retry}
    out["scheduled_applied"] = applied
    if failed:
        out["scheduled_failed"] = failed
    if skipped:
        out["scheduled_skipped"] = skipped
    waiting = len(keep) + len(retry)
    if waiting:
        out["scheduled_waiting"] = waiting
    return out


def _went_out(lead_id: int | None, since_utc: datetime) -> bool:
    """An e-mail for this lead was put on the wire since `since_utc` (the send ledger written by `ao.deliver`)."""
    if lead_id is None:
        return False
    from db.database import session_scope
    from engine import agent_outreach as ao
    try:
        with session_scope() as s:
            return ao.sent_since(s, lead_id, since_utc)
    except Exception:                              # noqa: BLE001 - unknown = not sent: reported as a failure
        return False


def apply_items(items: list[Any], *, now: datetime | None = None, smtp_factory: Any = None) -> dict[str, Any]:
    """The body of `apply_note` for already-opened items (also used for held items that came due)."""
    from db.database import session_scope
    from db.models import Lead, utcnow
    from engine import agent_outreach as ao
    from engine import crm
    from engine import gmail_autopilot as gm
    done, errors, facts, firmed, priced, fallbacks = 0, [], 0, 0, 0, 0
    dead_marked, quiet_checkbacks, tabled_marked, purged_n = 0, 0, 0, 0
    why: list[str] = []
    upserted = created_n = launchpad_rows = post_send = 0
    original = list(items)
    status: dict[int, str] = {}

    def _fail(item: Any, exc: Exception) -> None:
        """Record one item's failure by class and a short reason code (never a street, name or message: the run log
        is public); `item_status` below maps every item index to ok / err."""
        name = type(exc).__name__
        errors.append(name)
        text = str(exc).lower()
        code = ("no_lead_match" if "no lead matches" in text else "ambiguous" if " matches " in text and "leads" in text
                else "no_parcel" if "parcel" in text else "bad_value" if isinstance(exc, ValueError) else "other")
        status[id(item)] = f"err={name}/{code}"

    for item in [i for i in items if isinstance(i, dict) and i.get("_reject")]:
        _fail(item, ValueError(f"unparseable {item['_reject']}: item rejected, nothing applied"))
        items = [i for i in items if i is not item]
    for item in [i for i in items if isinstance(i, dict) and isinstance(i.get("operator"), dict)]:
        try:
            set_operator(item["operator"])
            done += 1
        except Exception as exc:                   # noqa: BLE001 - reported by name only
            _fail(item, exc)
        items = [i for i in items if i is not item]
    for item in [i for i in items if isinstance(i, dict) and "anthropic_key" in i and not i.get("lead")]:
        # {"anthropic_key": "sk-ant-..."} (2026-11-15, the credit burner): kept only in the desk's encrypted state and
        # dropped the day after ai_batch.until; "" removes it. Never echoed: the run log says note_done only.
        try:
            from engine import ai_batch
            with session_scope() as s:
                ai_batch.set_key(s, str(item.get("anthropic_key") or ""))
            done += 1
        except Exception as exc:                   # noqa: BLE001 - reported by name only
            _fail(item, exc)
        items = [i for i in items if i is not item]
    for item in [i for i in items if isinstance(i, dict) and isinstance(i.get("upsert_lead"), dict)]:
        # {"upsert_lead": {...}} (2026-11-18): a house the operator scouted becomes a lead (or an existing one is updated)
        # before the items below look it up by street (engine/lead_seed.py)
        try:
            from engine import lead_seed
            with session_scope() as s:
                _lead, was_new = lead_seed.upsert_lead(s, dict(item["upsert_lead"]))
            upserted += 1
            created_n += int(was_new)
            done += 1
        except Exception as exc:                   # noqa: BLE001 - reported by class + reason code only
            _fail(item, exc)
        items = [i for i in items if i is not item]
    for item in [i for i in items if isinstance(i, dict) and i.get("vip_agent") and not i.get("lead")
                 and not i.get("street")]:
        # {"vip_agent": "<e-mail>"} (+ "remove": true): a pocket-listing agent whose new addresses become leads, priced
        # and answered on the next inbox check (engine/vip_agents.py). Kept in swarm_state, never in a committed file.
        try:
            from engine import vip_agents
            with session_scope() as s:
                vip_agents.set_vip(s, str(item["vip_agent"]), remove=bool(item.get("remove")))
            done += 1
        except Exception as exc:                   # noqa: BLE001 - reported by name only
            _fail(item, exc)
        items = [i for i in items if i is not item]
    for item in [i for i in items if isinstance(i, dict) and i.get("unbounce") and not i.get("lead")
                 and not i.get("street")]:
        # {"unbounce": "<e-mail>" | [...]}: delay notices counted as bounces before 2026-11-11 (engine/agent_outreach)
        try:
            emails = item["unbounce"] if isinstance(item["unbounce"], list) else [item["unbounce"]]
            with session_scope() as s:
                for e in emails:
                    ao.unbounce(s, str(e))
            done += 1
        except Exception as exc:                   # noqa: BLE001 - reported by name only
            _fail(item, exc)
        items = [i for i in items if i is not item]
    for item in [i for i in items if isinstance(i, dict) and i.get("uncount_bounce") and not i.get("lead")
                 and not i.get("street")]:
        # {"uncount_bounce": [...]}: dead servers / full inboxes counted before gmail_autopilot.soft_bounce existed
        try:
            from engine import cold_guard
            emails = item["uncount_bounce"] if isinstance(item["uncount_bounce"], list) else [item["uncount_bounce"]]
            with session_scope() as s:
                for e in emails:
                    cold_guard.unlog_bounce(s, str(e))
            done += 1
        except Exception as exc:                   # noqa: BLE001 - reported by name only
            _fail(item, exc)
        items = [i for i in items if i is not item]
    for item in [i for i in items if isinstance(i, dict) and i.get("cold_guard") == "reset"]:
        # {"cold_guard": "reset"}: the operator restarts the bounce count (engine/cold_guard.reset); bounced addresses
        # stay off every list, a Gmail block-code pause stays.
        try:
            from engine import cold_guard
            with session_scope() as s:
                cold_guard.reset(s, now)
            done += 1
        except Exception as exc:                   # noqa: BLE001 - reported by name only
            _fail(item, exc)
        items = [i for i in items if i is not item]
    for item in [i for i in items if isinstance(i, dict) and (i.get("daniels_law") or i.get("suppress_address")
                                                                 or i.get("suppress_phone"))]:
        # Daniel's Law (engine/daniels_law.py): {"daniels_law": "<id>", "done": true} after the operator looked at
        # the request; {"suppress_address": "12 Main St, Edison NJ 08817"} / {"suppress_phone": "..."} for anything
        # the parser missed (a scanned attachment), always with source daniels_law.
        try:
            from engine import compliance
            from engine import daniels_law as dlaw
            with session_scope() as s:
                if item.get("suppress_address"):
                    if compliance.suppress_address(s, str(item["suppress_address"]), source="daniels_law",
                                                   notes=f"added from the chat {now:%Y-%m-%d}") is None:
                        raise ValueError("unreadable address")
                if item.get("suppress_phone"):
                    compliance.add_internal(s, str(item["suppress_phone"]), source="daniels_law",
                                            notes=f"added from the chat {now:%Y-%m-%d}")
                if item.get("daniels_law") and item.get("done") and not dlaw.confirm(s, str(item["daniels_law"])):
                    raise ValueError("no such Daniel's Law request")
            done += 1
        except Exception as exc:                   # noqa: BLE001 - reported by name only
            _fail(item, exc)
        items = [i for i in items if i is not item]
    for item in [i for i in items if isinstance(i, dict) and isinstance(i.get("do_not_contact"), dict)]:
        # {"do_not_contact": {"email", "phone", "name", "org", "reason"}} (2026-11-19, a buyer who texted "stop"): permanent.
        # The number goes on the internal stop list, every contact / firm target at that e-mail or phone is closed
        # (firm target OPTED_OUT + do_not_cold_email; listing-agent cards dnc), and nothing is ever sent to them again.
        try:
            from sqlalchemy import func, select
            from db.models import Contact
            from engine import compliance
            from engine import firm_outbox as fo
            spec = dict(item["do_not_contact"])
            mail = str(spec.get("email") or "").strip().lower()
            phone = str(spec.get("phone") or "").strip()
            if not (mail or phone):
                raise ValueError("do_not_contact needs an e-mail or a phone")
            why = str(spec.get("reason") or "asked to stop")[:80]
            with session_scope() as s:
                if phone:
                    compliance.add_internal(s, phone, source="stop_request", notes=f"{why} ({(now or datetime.now()):%Y-%m-%d})")
                if mail:
                    row = fo.upsert_target(s, kind=str(spec.get("kind") or "flipper"), stream="s1", email=mail,
                                           org=spec.get("org"), name=spec.get("name"), phone=phone or None,
                                           data={"do_not_cold_email": 1, "do_not_cold_email_reason": why,
                                                 "do_not_contact": 1})
                    if row is not None:
                        fo.set_stage(s, row, "OPTED_OUT")
                    for c in s.scalars(select(Contact).where(func.lower(Contact.email) == mail)):
                        c.dnc_status = "dnc"
                if phone:
                    compliance.refresh_contact_dnc(s)
            done += 1
        except Exception as exc:                   # noqa: BLE001 - reported by name only
            _fail(item, exc)
        items = [i for i in items if i is not item]
    for item in [i for i in items if isinstance(i, dict) and isinstance(i.get("prospect"), dict)]:
        # A flipper's public business contacts or where the Deal Desk pitch stands (engine/deal_desk.py).
        try:
            from engine import deal_desk
            with session_scope() as s:
                deal_desk.update_prospect(s, item["prospect"], now=now)
            done += 1
        except Exception as exc:                   # noqa: BLE001 - reported by name only
            _fail(item, exc)
        items = [i for i in items if i is not item]
    for item in [i for i in items if isinstance(i, dict) and any(isinstance(i.get(k), dict) for k in
                                                                   ("human_only", "direct_buyer", "release_hold"))]:
        # Deal locks (engine/deal_locks.py): {"human_only": {"street" | "lead" | "email"}} holds every automatic send
        # to that deal / address; {"direct_buyer": {"street" | "lead", "entity"}} names the money partner's LLC as the
        # buyer (no assignment); {"release_hold": {...}} undoes a human_only lock.
        try:
            from engine import deal_locks as dl
            with session_scope() as s:
                for k in ("human_only", "direct_buyer", "release_hold"):
                    spec = item.get(k)
                    if not isinstance(spec, dict):
                        continue
                    lead_id = spec.get("lead")
                    if spec.get("street"):
                        lead_id = gm.resolve_lead(s, str(spec["street"]))
                    lead_id = int(lead_id) if lead_id else None
                    if k == "human_only":
                        if not lead_id and not spec.get("email"):
                            raise ValueError("human_only needs a street, lead or email")
                        dl.lock(s, lead_id=lead_id, email=spec.get("email"))
                        if lead_id and spec.get("no_assignment"):
                            dl.mark_no_assignment(s, lead_id)
                    elif k == "direct_buyer":
                        if not lead_id:
                            raise ValueError("direct_buyer needs a street or lead")
                        dl.set_direct_buyer(s, lead_id, str(spec.get("entity") or ""))
                    else:
                        dl.unlock(s, lead_id=lead_id, email=spec.get("email"))
            done += 1
        except Exception as exc:                   # noqa: BLE001 - reported by name only
            _fail(item, exc)
        items = [i for i in items if i is not item]
    for item in [i for i in items if isinstance(i, dict) and (i.get("release_held") or i.get("purge_outbox")
                                                                or i.get("manual_sent") or i.get("dead_email"))]:
        # Prompt 4 (2026-11-18):
        # {"release_held": <id>}: the operator's one-click release of a held JV agreement (firm_outbox.release_held);
        # {"purge_outbox": ["33 Fixture", "$1,150,000"]}: every unsent outbox row whose subject / body has any of the
        # words is skipped (pre-queued teasers on a deal that changed);
        # {"manual_sent": [{"email", "kind", "at"}]}: an e-mail the operator sent by hand, recorded as sent so the desk
        # sends that address no duplicate cold note (its queued first touches step aside).
        try:
            from sqlalchemy import or_ as _or
            from sqlalchemy import select as _select
            from db.models import FirmOutbox
            from engine import firm_outbox as fo
            with session_scope() as s:
                if item.get("release_held"):
                    fo.release_held(s, int(item["release_held"]))
                for dead in ([item["dead_email"]] if isinstance(item.get("dead_email"), str) else
                             list(item.get("dead_email") or [])):
                    # {"dead_email": ["a@b.com"]}: a bounced / dead address (550 5.1.1) kept off every list for good
                    from engine import agent_outreach as _ao
                    # "soft": a DNS / server failure (4.4.x): kept off every list but not counted toward the pause
                    _ao.record_bounce(s, str(dead), sent=not item.get("soft"))
                    if item.get("quarantine_domain"):
                        from engine import contact_guard as _cgq
                        _cgq.quarantine_domain(s, str(dead).rpartition("@")[2], "DNS failure bounce (operator)")
                    for q in s.scalars(_select(FirmOutbox).where(FirmOutbox.to_email == fo.norm_email(str(dead)),
                                                                 FirmOutbox.status.in_(("queued", "held")))):
                        q.status, q.reason, q.attachments_json = "skipped", "dead address", []
                if item.get("purge_outbox"):
                    words = [str(w) for w in item["purge_outbox"] if str(w).strip()]
                    for ob in s.scalars(_select(FirmOutbox).where(FirmOutbox.status.in_(("queued", "held")), _or(
                            *[FirmOutbox.subject.ilike(f"%{w}%") for w in words],
                            *[FirmOutbox.body.ilike(f"%{w}%") for w in words],
                            *[FirmOutbox.body.ilike(f"%{w.replace(',', '')}%") for w in words]))):
                        ob.status, ob.reason, ob.attachments_json = "skipped", "purged from the chat", []
                        purged_n += 1
                for m in item.get("manual_sent") or []:
                    email = fo.norm_email(m.get("email"))
                    if not email:
                        continue
                    t = s.scalar(_select(fo.FirmTarget).where(fo.FirmTarget.email == email)) or fo.upsert_target(
                        s, kind="investor_agent", stream="s1", email=email, source="operator, by hand")
                    at = datetime.fromisoformat(str(m.get("at"))) if m.get("at") else gm.now_eastern(now).replace(
                        tzinfo=None)
                    kind = str(m.get("kind") or "partner_note")
                    s.add(FirmOutbox(key=f"manual:{email}:{at:%Y%m%d%H%M}"[:200], stream="s1", priority=fo.PRIORITY_PITCH,
                                     kind=kind, to_email=email, subject=str(m.get("subject") or "(sent by hand)")[:250],
                                     body="(sent by the operator from Gmail)", target_id=t.id if t else None,
                                     status="sent", sent_at=fo.utcnow(), reason="manual"))
                    if t is not None:
                        t.last_contact_at = at
                        # 2026-11-18 (Wes Sample got an automatic memo on top of the operator's own breakdown, Jon
                        # Sample an automatic "reply I agree" after he passed): a thread the operator started by hand
                        # is answered by hand
                        t.data_json = {**(t.data_json or {}), "human_thread": 1}
                        if t.stage == "NEW":
                            t.stage = "CONTACTED"
                        for q in s.scalars(_select(FirmOutbox).where(FirmOutbox.target_id == t.id,
                                                                     FirmOutbox.status == "queued",
                                                                     FirmOutbox.kind.in_(fo.FIRST_TOUCH_KINDS))):
                            q.status, q.reason = "skipped", "sent by hand today"
            done += 1
        except Exception as exc:                   # noqa: BLE001 - reported by name only
            _fail(item, exc)
        items = [i for i in items if i is not item]
    for item in [i for i in items if isinstance(i, dict) and (i.get("clear_pof") or isinstance(i.get("notify_on_price"), dict))]:
        # {"clear_pof": "<street>"}: a partner passed / the house is off for partners: the deal leaves
        # needs_pof_priority and every queued partner note about it steps aside (2026-11-18, 33 Fixture Ln).
        # {"notify_on_price": {"street" | "lead", "emails": [...]}}: those partners get a one-house memo once our
        # number is in writing (firm_outbox.notify_priced, every desk run).
        try:
            from engine import firm_outbox as fo
            with session_scope() as s:
                if item.get("clear_pof"):
                    from sqlalchemy import or_ as _or
                    from sqlalchemy import select as _select
                    from db.models import FirmOutbox, SwarmState
                    from engine import partner_blast as pb
                    lid = gm.resolve_lead(s, str(item["clear_pof"]))
                    row = s.get(SwarmState, pb.POF_KEY)
                    if row is not None and str(lid) in (row.value_json or {}):
                        row.value_json = {k: v for k, v in (row.value_json or {}).items() if k != str(lid)}
                    for ob in s.scalars(_select(FirmOutbox).where(FirmOutbox.status == "queued", _or(
                            FirmOutbox.key.like(f"partner:pof-{lid}:%"), FirmOutbox.key.like(f"partner:auto-{lid}:%"),
                            FirmOutbox.key.like(f"partner:sweep-{lid}-%")))):
                        ob.status, ob.reason = "skipped", "cleared from the chat"
                else:
                    spec = dict(item["notify_on_price"])
                    lid = int(spec["lead"]) if spec.get("lead") else gm.resolve_lead(s, str(spec["street"]))
                    if spec.get("remove"):
                        fo.unwatch_price(s, lid, [str(e) for e in (spec.get("emails") or [])])
                    else:
                        fo.watch_price(s, lid, [str(e) for e in (spec.get("emails") or [])])
            done += 1
        except Exception as exc:                   # noqa: BLE001 - reported by name only
            _fail(item, exc)
        items = [i for i in items if i is not item]
    for item in [i for i in items if isinstance(i, dict) and (i.get("nda_signed") or isinstance(i.get("partner_info"), dict))]:
        # (before the firm replies below, so an answer in the same note may carry the addresses)
        # {"nda_signed": "<e-mail>"}: a partner agreed (on a call) not to go around us, so street addresses may go to
        # them; {"partner_info": {"key", "town", "summary"}}: what the automatic answer to a partner's yes may say first
        try:
            from engine import firm_outbox as fo
            with session_scope() as s:
                if item.get("nda_signed"):
                    from sqlalchemy import select as _select
                    from db.models import FirmTarget
                    t = s.scalar(_select(FirmTarget).where(FirmTarget.email == fo.norm_email(str(item["nda_signed"]))))
                    if t is None:
                        raise ValueError("no firm target with that e-mail")
                    t.data_json = {**(t.data_json or {}), "nda_signed": 1, "nda_via": str(item.get("via") or "note"),
                                   "nda_at": (now or datetime.now()).isoformat(timespec="minutes")}
                    if item.get("memo"):
                        # {"memo": true}: the waterfall memo goes in their thread now, as it does when the agreement
                        # is read from their own e-mail (answering their newest reply)
                        from db.models import FirmReply
                        last = s.scalar(_select(FirmReply).where(FirmReply.target_id == t.id)
                                        .order_by(FirmReply.id.desc()).limit(1))
                        if last is not None and fo.cfg().get("waterfall_memo") and \
                                fo.queue_memo(s, t, last.message_id, last.from_email or t.email, last.subject or "", now):
                            last.status = "memo_sent"
                else:
                    pi = dict(item["partner_info"])
                    fo.save_partner_info(s, str(pi.get("key") or ""), pi)
            done += 1
        except Exception as exc:                   # noqa: BLE001 - reported by name only
            _fail(item, exc)
        items = [i for i in items if i is not item]
    for item in [i for i in items if isinstance(i, dict) and (i.get("firm_reply") or isinstance(i.get("firm_target"), dict))]:
        # The research firm (engine/firm_outbox.py): an answer in a B2B prospect's thread, or a prospect's details /
        # stage ("TRIAL" when they said yes, "PAYING" once they pay, "LOST").
        try:
            from engine import firm_outbox as fo
            with session_scope() as s:
                reply_id = item.get("firm_reply")
                if reply_id and "@" in str(reply_id):
                    # {"firm_reply": "<their e-mail>"}: the newest open reply from that address (Claude reads the reply
                    # in Gmail, where the desk's id isn't visible)
                    from sqlalchemy import func, select
                    from db.models import FirmReply
                    reply_id = s.scalar(select(FirmReply.id).where(
                        func.lower(FirmReply.from_email) == str(reply_id).strip().lower())
                        .order_by(FirmReply.status != "new", FirmReply.received_at.desc(), FirmReply.id.desc()).limit(1))
                    if reply_id is None:
                        raise ValueError("no firm reply from that address")
                if reply_id:
                    if (item.get("reply") or "").strip():
                        files = []
                        if item.get("attach_from"):
                            # forward an inbound message's attachments (an agent's lease / ledger) in this answer
                            import tempfile
                            from engine import gmail_autopilot as gm
                            files = gm.forward_attachments(str(item["attach_from"]),
                                                           Path(tempfile.mkdtemp(prefix="fwd-")))
                            if not files:
                                raise ValueError("no attachments on that message")
                        cc = item.get("cc")
                        fo.answer_reply(s, int(reply_id), str(item["reply"]), stage=item.get("stage"), now=now,
                                        attachments=files, subject=item.get("subject"),
                                        new_thread=bool(item.get("new_thread")),
                                        cc=[cc] if isinstance(cc, str) else list(cc or []))
                    else:
                        from db.models import FirmReply, FirmTarget
                        r = s.get(FirmReply, int(reply_id))
                        if r is None:
                            raise ValueError("no such firm reply")
                        r.status = "closed"
                        t = s.get(FirmTarget, r.target_id) if r.target_id else None
                        if t is not None and item.get("stage"):
                            fo.set_stage(s, t, str(item["stage"]))
                else:
                    t = dict(item["firm_target"])
                    data = dict(t.get("data")) if isinstance(t.get("data"), dict) else {}
                    if "off_market_only" in t:
                        # a buyer who said a listed house doesn't interest them: partner notes about MLS listings
                        # skip it (partner_blast.pick); false clears it
                        data["off_market_only"] = 1 if t.get("off_market_only") else 0
                    row = fo.upsert_target(s, kind=str(t.get("kind") or "other"), stream=str(t.get("stream") or "s2"),
                                           email=t.get("email"), org=t.get("org"), name=t.get("name"),
                                           phone=t.get("phone"), website=t.get("website"), town=t.get("town"),
                                           county=t.get("county"), source=t.get("source"), data=data or None)
                    if row is None:
                        raise ValueError("firm target needs an e-mail or a website / phone")
                    if t.get("stage"):
                        fo.set_stage(s, row, str(t["stage"]))
            done += 1
        except Exception as exc:                   # noqa: BLE001 - reported by name only
            _fail(item, exc)
        items = [i for i in items if i is not item]
    blast: dict[str, int] = {}
    # briefs run last, after any facts in the same note were saved and the house re-valued
    briefs = [i for i in items if isinstance(i, dict) and i.get("brief")]
    items = [i for i in items if not (isinstance(i, dict) and i.get("brief"))]
    for item in [i for i in items if isinstance(i, dict) and isinstance(i.get("partner_blast"), dict)]:
        # The operator's own short note to a county's best buyers and investor agents (engine/partner_blast.py),
        # after any firm_target items above (so researched firms are candidates). "preview" mails the list to the
        # operator's own inbox and queues nothing; the public log gets counts only.
        try:
            from engine import partner_blast as pb
            spec = dict(item["partner_blast"])
            with session_scope() as s:
                res = pb.queue(s, spec, now=now)
            text = res.pop("preview_text", None)
            if text is not None:
                res["blast_preview_mailed"] = int(pb.mail_preview(text, str(spec.get("county") or ""),
                                                                  now or datetime.now(), smtp_factory))
            for k, v in res.items():
                blast[k] = blast.get(k, 0) + int(v)
            done += 1
        except Exception as exc:                   # noqa: BLE001 - reported by name only
            _fail(item, exc)
        items = [i for i in items if i is not item]
    for item in [i for i in items if isinstance(i, dict) and isinstance(i.get("launchpad"), dict)]:
        # {"launchpad": {"priority": ["(609) 462-9031", ...], "agents_window": "9:15-10:00 AM"}} (2026-11-18): the one-click
        # first-touch text page built on THIS database (the live one) and mailed to the operator's own inbox as
        # "[njw-launchpad] <date>" (it holds phone numbers; the run log gets counts only). After every item above, so the
        # leads and buyers this note just saved are on it.
        try:
            import os as _os
            import tempfile
            from scripts import sms_launchpad as _sl
            lp = dict(item["launchpad"])
            with session_scope() as s:
                rows = _sl.build_rows(s, now, int(lp.get("limit") or 80), priority=[str(p) for p in lp.get("priority") or []],
                                      agents_window=str(lp.get("agents_window") or ""))
            path = Path(tempfile.mkdtemp(prefix="launchpad-")) / "sms_launchpad.html"
            path.write_text(_sl.render(rows, (now or datetime.now()).replace(tzinfo=None), str(lp.get("agents_window") or "")),
                            encoding="utf-8")
            user, pw = _os.environ.get("SMTP_USER", "").strip(), _os.environ.get("SMTP_APP_PASSWORD", "")
            from engine import throughput
            with session_scope() as s:
                block = throughput.report_block(s, now)          # in the e-mail body only, never in the HTML page file
            _send_self_files(user, pw, f"[njw-launchpad] {(now or datetime.now()):%Y-%m-%d}",
                             "Open the attached page in a browser: one click per text (Copy Text, then Open Google Voice)."
                             + (f"\n\n{block}" if block else ""),
                             [path], smtp_factory)
            launchpad_rows = len(rows)
            done += 1
        except Exception as exc:                   # noqa: BLE001 - reported by class + reason code only
            _fail(item, exc)
        items = [i for i in items if i is not item]
    codes = [i for i in items if isinstance(i, dict) and i.get("code")]
    if codes:
        # Call-block results ("A07 vm", "A04 340"): resolved on that day's frozen call sheet.
        from engine import call_sheet as cs
        with session_scope() as s:
            res = cs.apply_codes(s, codes, now=now, smtp_factory=smtp_factory)
        done += int(res.get("logged") or 0)
        if res.get("unknown"):
            errors.append(f"unknown_code x{res['unknown']}")
        items = [i for i in items if i not in codes]
    for item in items:
        lead_id = None
        started = utcnow().replace(microsecond=0)      # the send ledger stamps whole seconds (naive UTC)
        try:
            with session_scope() as s:
                lead_id = int(item["lead"]) if item.get("lead") else gm.resolve_lead(s, str(item["street"]))
            with session_scope() as s:
                lead = s.get(Lead, lead_id)
                if lead is None:
                    raise ValueError("no such lead")
                if item.get("agent_phone"):
                    # A better number for the listing agent heard on a call ("the office gave me his cell"): saved on
                    # the agent's card as a wireless business line, so the call sheet and call-backs dial it first.
                    from core.text import normalize_phone
                    from db.repository import upsert_contact
                    num = normalize_phone(str(item["agent_phone"]))
                    base = ao.agent_contact(lead) or next(
                        (x for x in lead.contacts if x.contact_type == "LISTING_AGENT"), None)
                    if num and base is not None:
                        # "agent_name": the office handed us the real listing agent ("Patricia handles it"): a new
                        # person with her own number, not the office's e-mail.
                        other = str(item.get("agent_name") or "").strip()
                        c, _ = upsert_contact(s, lead=lead, contact_type="LISTING_AGENT", source="chat_note",
                                              name=other or base.name, phone=num, email=None if other else base.email)
                        c.phone_type, c.company = "wireless", c.company or base.company
                        c.confidence_score = max(float(c.confidence_score or 0), 0.9)
                        s.flush()
                new_email = str(item.get("agent_email") or "").strip().lower()
                if new_email:
                    if not re.fullmatch(r"[^@\s]+@[^@\s]+\.[a-z]{2,}", new_email):
                        raise ValueError("bad agent_email")
                    from db.repository import upsert_contact
                    base = ao.agent_contact(lead) or next(
                        (x for x in lead.contacts if x.contact_type == "LISTING_AGENT"), None)
                    c, _ = upsert_contact(s, lead=lead, contact_type="LISTING_AGENT", source="chat_note",
                                          name=str(item.get("agent_name") or (base.name if base else "")) or None,
                                          email=new_email)
                    c.company = c.company or (base.company if base else None)
                    c.confidence_score = max(float(c.confidence_score or 0), 0.95)
                    s.flush()
                if item.get("offer_on_table"):
                    # An offer already made (by e-mail or on a call) that the desk's record lacks (2026-11-14, 63 Fixture
                    # Ave: $390,000 with Connie): kept as the written offer, never lowered, and the lead is negotiating.
                    amt = float(str(item["offer_on_table"]).replace(",", "").replace("$", ""))
                    if not lead.offer_amount or amt > float(lead.offer_amount):
                        lead.offer_amount = amt
                    if str(lead.status_stage or "") not in ("UNDER_CONTRACT", "ASSIGNED", "CLOSED", "DEAD"):
                        lead.status_stage = "NEGOTIATING"
                if (item.get("notes") or "").strip() and not item.get("call"):
                    # business facts with no call to log them (an offer on the table, the agent's second number):
                    # kept on the lead (2026-11-15: Shannon Fields' cell next to her direct line)
                    stamp = gm.now_eastern(now).strftime("%Y-%m-%d")
                    lead.notes = f"{lead.notes or ''}\n{stamp}: {str(item['notes'])[:600]}".strip()[-4000:]
                if (item.get("sqft") or item.get("beds") or item.get("baths") or item.get("condition")
                        or item.get("taxes") or item.get("dwellings") or item.get("lot_size") or item.get("year_built")
                        or item.get("age_restricted") or item.get("hoa_monthly") or item.get("comps")
                        or item.get("arv") or item.get("delivered_vacant") is not None):
                    # Facts an agent gave us (2026-11-06: "2 beds, 2 full baths" by e-mail, the size on a call): most
                    # "agree to nothing" rows wait only on the living area. Saved on the property and the house is
                    # re-valued live, so the next script / reply can say a real number.
                    tier = save_facts(s, lead, item)
                    facts += 1
                    firmed += int(tier == "firm")
                if (item.get("reply") or "").strip():
                    text, price = str(item["reply"]), item.get("price") or None
                    over = bool(item.get("over_walkaway"))
                    if isinstance(price, str) and not re.fullmatch(r"[\d,.]+", price.strip()):
                        # "firm" / "final" / "sent": the desk's own locked number fills "{price}" (2026-11-09: warm
                        # threads answered from the chat without a figure typed from memory); refused with the reason
                        # when the house may not get a number in writing. It never exceeds the final.
                        from engine import offer_math
                        from engine import human_copy as hc
                        if "{price}" not in text:
                            raise ValueError("a symbolic price needs {price} in the reply")
                        try:
                            price = offer_math.note_price(s, lead, price, today=gm.now_eastern(now).date(),
                                                          at_least=float(item.get("at_least") or 0))
                            text, over = text.replace("{price}", hc.money(price)), True
                            priced += 1
                        except ValueError as refused:
                            # No number allowed in writing on this house today: the item's "fallback" (a no-price
                            # answer, e.g. the one fact the number needs) goes instead, so the thread is still answered.
                            if not (item.get("fallback") or "").strip():
                                raise
                            text, price, fallbacks = str(item["fallback"]), None, fallbacks + 1
                            why.append(fallback_code(str(refused)))
                    elif isinstance(price, str):
                        price = float(price.replace(",", ""))
                    cc = item.get("cc")
                    gm.send_custom_reply(s, lead_id, text, price=price, now=now,
                                         smtp_factory=smtp_factory, to=new_email or None, allow_over_walkaway=over,
                                         cc=[cc] if isinstance(cc, str) else list(cc or []))
                close = item.get("close_replies")
                if close:
                    # a reason string, or true (2026-11-14: a boolean here crashed after the reply had gone out, which
                    # rolled back the record of a sent e-mail)
                    why_closed = close.strip() if isinstance(close, str) else "settled"
                    gm.close_open_replies(s, lead_id, "closed from the chat: " + why_closed[:120])
                if isinstance(item.get("partner_fees"), dict):
                    # {"partner_fees": {"default": <fee>, "locked": {"<e-mail>": <fee>}}} (2026-11-18, a deal with two quoted prices):
                    # new partners see the default fee, partners already quoted keep theirs
                    from engine import deal_locks as dl
                    pf = item["partner_fees"]
                    locked = {str(k): float(v) for k, v in (pf.get("locked") or {}).items()}
                    if pf.get("stretch_for"):
                        # {"stretch_for": [emails]}: competing buyers bid it up, so these partners are quoted the
                        # validated stretch fee (never one that breaks the buyer's 15% / $45K floor)
                        from engine import partner_blast as pb
                        tiers = pb.buyer_tiers(lead)
                        if not tiers or not tiers["stretch_available"]:
                            raise ValueError("no stretch fee clears the buyer's floor")
                        for e in pf["stretch_for"]:
                            locked[str(e).strip().lower()] = float(tiers["stretch"]["fee"])
                        pf = {**pf, "stretch": tiers["stretch"]["fee"]}
                    dl.set_partner_fees(s, lead.id, default=pf.get("default"), locked=locked,
                                        stretch=pf.get("stretch"))
                if isinstance(item.get("walkthrough"), dict):
                    # {"walkthrough": {"when": "Thu 2026-11-19 14:00", "with": "Pat Example", "confirmed": "..."}}
                    from engine import deal_locks as dl
                    w = item["walkthrough"]
                    dl.set_walkthrough(s, lead.id, str(w.get("when") or ""), str(w.get("with") or ""),
                                       w.get("confirmed"), str(w.get("source") or "operator"))
                if "status_check" in item:
                    # {"status_check": {"status": "pending", "since": "2026-11-14"}} flags a listing the operator saw go
                    # pending / removed (no partner pitch, cold mail or live re-value until confirmed); false clears it
                    from engine import deal_locks as dl
                    sc = item["status_check"]
                    if isinstance(sc, dict) and sc.get("status"):
                        dl.set_status_check(s, lead.id, str(sc["status"]), sc.get("since"), str(sc.get("source") or "operator"))
                    else:
                        dl.clear_status_check(s, lead.id)
                if item.get("locked_fee"):
                    # {"locked_fee": 10000} (Prompt 4 item 4.2): the buyout fee already quoted to a partner stays fixed
                    from engine import deal_locks as dl
                    fee = float(str(item["locked_fee"]).replace("$", "").replace(",", ""))
                    if not 5000 <= fee <= 50000:
                        raise ValueError("locked_fee out of range")
                    dl.set_locked_fee(s, lead.id, fee)
                if item.get("tabled"):
                    # {"tabled": "seller floor above our reach", "seller_floor": <number>} (operator 2026-11-18, 33
                    # Fixture Ln): the floor goes on the lead and the deal leaves every partner note / sweep / memo
                    from engine import deal_locks as dl
                    why = item["tabled"] if isinstance(item["tabled"], str) else "tabled"
                    floor = float(item.get("seller_floor") or 0) or None
                    dl.mark_tabled(s, lead, seller_floor=floor, reason=why,
                                   now=gm.now_eastern(now).replace(tzinfo=None))
                    tabled_marked += 1
                if item.get("dead"):
                    # {"dead": "seller_passed"} (2026-11-17): the deal is over. DEAD, follow-up cleared, human-only (no
                    # Touch 2, draft, nudge or batch card ever goes to this agent about it), every waiting reply closed.
                    from engine import deal_locks as dl
                    reason = str(item["dead"]).strip() if isinstance(item["dead"], str) else "dead"
                    gm.close_open_replies(s, lead_id, f"dead: {reason[:80]}")
                    dl.mark_dead(s, lead, reason, now=gm.now_eastern(now).replace(tzinfo=None))
                    dead_marked += 1
                if item.get("quiet_checkback_days") and not item.get("dead"):
                    # {"quiet_checkback_days": 30}: close what's waiting with no e-mail, and check back in N days at
                    # 10:00 Eastern (the agent said "maybe later"; nothing is sent now)
                    days = int(float(item["quiet_checkback_days"]))
                    if not 1 <= days <= 365:
                        raise ValueError("quiet_checkback_days out of range")
                    gm.close_open_replies(s, lead_id, f"quiet check-back in {days} days: no e-mail")
                    day = gm.now_eastern(now).date() + timedelta(days=days)
                    lead.next_followup_at = datetime.combine(day, datetime.min.time().replace(hour=10))
                    quiet_checkbacks += 1
                if item.get("followup_at") and not item.get("call"):
                    # A reply with no call: the next touch is this date (a 30-day check-in the agent agreed to).
                    lead.next_followup_at = datetime.fromisoformat(item["followup_at"]).replace(tzinfo=None)
                if item.get("call"):
                    when = datetime.fromisoformat(item["followup_at"]) if item.get("followup_at") else None
                    channel = str(item.get("channel") or "call")
                    crm.log_call(s, lead, str(item["call"]), notes=str(item.get("notes") or "")[:600],
                                 channel=channel if channel in ("call", "email", "sms") else "call",
                                 contact=ao.agent_contact(lead) or next(
                                     (x for x in lead.contacts if x.contact_type == "LISTING_AGENT"), None),
                                 followup_at=when, debrief={"source": "chat_note"})
            done += 1
        except Exception as exc:                   # noqa: BLE001 - one bad item never stops the rest
            if _went_out(lead_id, started):
                # An e-mail of this item is already on the wire (its Message-ID is committed in the send ledger) and a LATER
                # step raised (a bad "call" outcome, locked_fee, followup_at, ...). The item is done: it must never run
                # again, or the agent gets the e-mail twice (2026-11-19 audit M-P0-3). The failed step is reported by count.
                post_send += 1
                done += 1
                status[id(item)] = f"ok-sent/post-send err={type(exc).__name__}"
                log.warning("note item: a step failed after its e-mail went out: %s", type(exc).__name__)
            else:
                _fail(item, exc)
    for item in briefs:
        # A house's full numbers for a call (2026-11-14, 4 Placeholder Ter before the operator calls the agent's partner):
        # the brief names agents and streets, so it goes to the operator's own inbox ("[njw-brief] <street>").
        try:
            from engine import ceo_audit
            with session_scope() as s:
                lead_id = gm.resolve_lead(s, str(item["brief"]))
                prices = [float(str(x).replace(",", "").replace("$", "")) for x in (item.get("prices") or [])]
                text = ceo_audit.brief(s, s.get(Lead, lead_id), prices=prices)
                from engine import throughput
                block = throughput.report_block(s, now)          # the day's throughput and deliverability, counts and codes
                if block:
                    text = f"{text}\n\n{block}"
            if ceo_audit.mail(text, now or datetime.now(), smtp_factory,
                              subject=f"[njw-brief] {str(item['brief'])[:60]}"):
                blast["briefs_mailed"] = blast.get("briefs_mailed", 0) + 1
            done += 1
        except Exception as exc:                   # noqa: BLE001 - reported by name only
            _fail(item, exc)
    out: dict[str, Any] = {"note_done": done, **blast}
    if dead_marked:
        out["dead_marked"] = dead_marked
    if tabled_marked:
        out["tabled_marked"] = tabled_marked
    if purged_n:
        out["outbox_purged"] = purged_n
    if quiet_checkbacks:
        out["quiet_checkbacks"] = quiet_checkbacks
    if facts:
        out["facts_saved"], out["now_firm"] = facts, firmed
    if priced:
        out["desk_priced"] = priced
    if fallbacks:
        out["desk_fallback"] = fallbacks
        out["desk_fallback_why"] = ",".join(why)          # short codes only (the public log names no house)
    if upserted:
        out["leads_upserted"], out["leads_created"] = upserted, created_n
    if launchpad_rows:
        out["launchpad_rows"] = launchpad_rows
    if errors:
        out["note_errors"] = ",".join(errors)
    if post_send:
        out["note_post_send_errors"] = post_send        # items whose e-mail went out and whose later step failed: done, not retried
    skip = {"street", "lead", "not_before", "_i", "_reject"}
    labels = []
    for n_, it in enumerate(original):
        keys = [k for k in (it.keys() if isinstance(it, dict) else ["?"]) if k not in skip]
        labels.append(f"{n_}:{'+'.join(keys)[:40]}:{status.get(id(it), 'ok')}")
    out["item_status"] = labels           # index, action(s), ok / err=Class/code: no street, name or e-mail (public log)
    return out


def save_facts(session: Any, lead: Any, item: dict[str, Any]) -> str:
    """Living area / beds / baths an agent stated, saved on the property ("agent" as the source; a public record or
    listing figure already there is replaced, since the agent's sheet describes the house as it is now) and the lead
    re-valued live (`offer_math.firm_up`). Returns the new tier."""
    from engine import offer_math
    prop = lead.property
    sqft = int(float(str(item.get("sqft") or 0).replace(",", "") or 0))
    if sqft:
        if not 300 <= sqft <= 15000:
            raise ValueError("sqft out of range")
        prop.sqft, prop.sqft_source = sqft, "agent"
    taxes = float(str(item.get("taxes") or 0).replace(",", "").replace("$", "") or 0)
    if taxes:
        # the agent's annual tax figure (2026-11-16, 9 N Example Ave: "Taxes are $12,000"): carry and the buyer's
        # holding costs use it from now on
        if not 500 <= taxes <= 100000:
            raise ValueError("taxes out of range")
        prop.annual_taxes = taxes
        prop.raw_json = {**(prop.raw_json or {}), "annual_taxes_source": "agent"}
    if item.get("comps") or item.get("arv"):
        # verified sold comps (and the working ARV they support) the operator looked up (2026-11-18: 350 Elmwood Terr,
        # three renovated 4-bed Capes within 0.41 mi): kept on the property and in the current valuation's comps; the
        # ARV is used by every re-price (underwriter.reprice) and the offer is re-computed from it
        comps = []
        for c in item.get("comps") or []:
            if not isinstance(c, dict) or not c.get("address") or not c.get("sold_price"):
                raise ValueError("each comp needs an address and a sold_price")
            comps.append({"address": str(c["address"])[:120], "sold_price": float(c["sold_price"]),
                          "sold_date": c.get("sold_date"), "sqft": c.get("sqft"), "distance_mi": c.get("distance_mi"),
                          "bucket": c.get("bucket") or "renovated", "source": "operator"})
        raw = dict(prop.raw_json or {})
        if comps:
            raw["operator_comps"] = comps
        if item.get("arv"):
            arv = float(str(item["arv"]).replace("$", "").replace(",", ""))
            if not 20_000 <= arv <= 10_000_000:
                raise ValueError("arv out of range")
            raw["operator_arv"] = arv
        prop.raw_json = raw
        v = prop.current_valuation
        if v is not None and comps:
            have = {str(x.get("address")) for x in (v.comps_json or []) if isinstance(x, dict)}
            v.comps_json = list(v.comps_json or []) + [c for c in comps if c["address"] not in have]
    if item.get("delivered_vacant") is not None and item.get("delivered_vacant") != "":
        # the seller delivers it vacant (2026-11-18, 14 Example Ave: "close 10 days after tenant vacates"): the LOI's
        # possession line says vacant (contracts.keeps_tenant)
        prop.raw_json = {**(prop.raw_json or {}), "delivered_vacant": 1 if item["delivered_vacant"] else 0}
    if item.get("age_restricted") or item.get("hoa_monthly"):
        # a 55+ community and its HOA fee (2026-11-18, 17 Fixture Dr, Four Seasons at Lakewood, $308 a month)
        raw = dict(prop.raw_json or {})
        if item.get("age_restricted"):
            raw["age_restricted_55_plus"] = 1
        if item.get("hoa_monthly"):
            raw["hoa_monthly"] = float(str(item["hoa_monthly"]).replace("$", "").replace(",", ""))
        prop.raw_json = raw
    if item.get("dwellings"):
        # verified unit count (2026-11-18: 120-122 Mock Ave is one house on a double lot, 31 Fixture Pl a single-family)
        units = int(item["dwellings"])
        if not 1 <= units <= 4:
            raise ValueError("dwellings must be 1-4")
        prop.dwellings = units
        prop.raw_json = {**(prop.raw_json or {}), "dwellings_source": "operator"}
    if item.get("lot_size"):
        acres = float(item["lot_size"])
        if not 0.005 <= acres <= 50:
            raise ValueError("lot_size is in acres")
        prop.lot_size = acres
    if item.get("year_built"):
        year = int(item["year_built"])
        if not 1700 <= year <= 2030:
            raise ValueError("year_built out of range")
        prop.year_built = year
    if item.get("beds"):
        prop.beds = float(item["beds"])
    if item.get("baths"):
        prop.baths = float(item["baths"])
    if item.get("condition"):
        # the agent's first-hand condition (2026-11-15, 19 Mock Road: "roof 17 years old in great condition,
        # kitchen a few years old"): light / medium / heavy, used by every valuation from now on (engine/rehab.py)
        from db.models import utcnow
        from engine import rehab
        tier = rehab.agent_tier_word(str(item["condition"]))
        if tier is None:
            raise ValueError("condition must be light, medium or heavy")
        raw = dict(prop.raw_json or {})
        raw[rehab.AGENT_KEY] = {"tier": tier.lower(), "facts": str(item.get("condition_facts") or "")[:300],
                                "at": utcnow().isoformat(timespec="seconds")}
        prop.raw_json = raw
    session.flush()
    tier = offer_math.firm_up(session, lead).tier
    if (prop.raw_json or {}).get("operator_arv"):
        # the live re-value just made a fresh valuation: the operator's ARV and comps go back on it and it is re-priced
        from engine import underwriter
        v = prop.current_valuation
        comps = list((prop.raw_json or {}).get("operator_comps") or [])
        if v is not None and comps:
            have = {str(x.get("address")) for x in (v.comps_json or []) if isinstance(x, dict)}
            v.comps_json = list(v.comps_json or []) + [c for c in comps if c["address"] not in have]
        underwriter.reprice(session, prop)
        session.flush()
        tier = offer_math.firm_offer(lead, session).tier
    return tier


def _reload(root: Path) -> None:
    from core import config
    from engine import operator_setup
    config.reload_settings()
    operator_setup.sync_from_disk()


INBOX_RETRY_WAIT = 10


def _inbox_once_more(step: Any) -> Any:
    """The inbox step, tried once more after a short pause when Gmail times out or drops the line (2026-11-09: 6 of
    29 daytime runs lost their inbox check to a TimeoutError, two in a row). Safe to repeat: replies are stored once
    per Message-ID, the next read starts after the last UID seen, and a queued answer is claimed before it is sent."""
    import socket
    import time as _time
    try:
        return step()
    except (TimeoutError, socket.timeout, imaplib.IMAP4.abort, ConnectionResetError):
        _time.sleep(INBOX_RETRY_WAIT)
        return step()


def _work(task: str, *, approve_id: int | None, now: datetime | None, smtp_factory: Any, user: str, pw: str,
          desk_key: str, root: Path, lead_id: int | None = None, note: str | None = None) -> dict[str, Any]:
    from db.database import session_scope
    from engine import gcal_sync
    from engine import gmail_autopilot as gm
    out: dict[str, Any] = {}
    t = gm.now_eastern(now)
    marks: list[tuple[str, float]] = [("start", _time.monotonic())]

    def mark(label: str) -> None:
        # seconds per phase in the public run log (`t`, e.g. "pre=12 supply=140 inbox=95 ..."): which step is slow
        marks.append((label, _time.monotonic()))
    if task == "refresh":
        # With live listings the full pipeline outgrew 45 minutes (2026-11-04: a midday refresh was cut off at 45 min
        # and the run failed). Before 7 AM it may take 80 minutes (nobody is waiting on the inbox); in the day 40. A
        # cut-off is not a failure: every agent commits as it goes, and the rest of this run (re-price, firm-up, the
        # sheet, the inbox, the calendar) still happens.
        limit = (80 if t.hour < 7 else 40) * 60
        try:
            r = subprocess.run([sys.executable, "-m", "swarm.orchestrator", "run-all"], cwd=root, timeout=limit,
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            out["refresh"] = "ok" if r.returncode == 0 else f"exit {r.returncode}"
        except subprocess.TimeoutExpired:
            out["refresh"] = f"cut off at {limit // 60} min"
    if task in ("refresh", "facts"):
        # Every live listing's own words (engine/listing_facts.py): stated living area, rents and "2-family" /
        # "triplex" (2026-11-14 scale-up: the clone tiers need them; agents reply 54% vs 38% when the area is on record).
        # Text only, seconds for thousands of listings; a found area queues the house for a live re-value.
        try:
            from engine import listing_facts
            with session_scope() as s:
                lf = listing_facts.enrich(s, limit=None)
            out.update({f"facts_{k}": v for k, v in lf.items()})
        except Exception as exc:                   # noqa: BLE001 - reported by name only (public log)
            out["facts_error"] = type(exc).__name__
    from engine.offer_math import PRICING_VERSION
    if task in ("recalibrate", "refresh", "facts") or _state_get("pricing_version") != PRICING_VERSION:
        # New pricing rules (or fresh data): re-price every stored valuation offline (~20 s for 2,000) before any send.
        from engine import quant_pricing
        with session_scope() as s:
            rc = quant_pricing.recalibrate_all(s)
        _state_set(pricing_version=PRICING_VERSION)
        out.update(repriced=int(rc.get("repriced") or 0), reprice_errors=int(rc.get("errors") or 0))
    if task in ("refresh", "firmup"):
        # Near-firm listings whose only gap is stale comps / no living area: re-valued live with recent sold MLS
        # comps and the listing's own record, so the call sheet and e-mails carry more firm numbers
        # (engine/offer_math.py::firm_up_pass). Task `firmup` does only this, today's call-sheet houses first
        # (~13 s each), without the 45-minute refresh.
        from engine import call_sheet as cs
        from engine.offer_math import firm_up_pass
        from core.config import settings
        cfg = settings().get("call_sheet") or {}
        with session_scope() as s:
            sheet = cs.lead_ids_on(s, t.date()) if task == "firmup" else set()
            fu = firm_up_pass(s, int(cfg.get("firm_up_now", 45) if task == "firmup" else cfg.get("firm_up_daily", 30)),
                              budget_seconds=900 if task == "firmup" else 600, first=sheet)
        out.update(firm_up=int(fu.get("revalued") or 0), now_firm=int(fu.get("now_firm") or 0))
    if task == "revalue":
        # The backlog of listings whose comps are flagged for a live re-value (2026-11-17: 771 of them, mostly from the
        # AI comp audit, while each daytime run re-values 3; the deck skips a flagged house, so the opener drip found
        # only 14 cards). One long pass, fixers first, the provider's throttle and refusal cooldown as always.
        from engine.offer_math import trickle
        with session_scope() as s:
            r = trickle(s, limit=1000, budget_seconds=REVALUE_MINUTES * 60, daily_cap=100_000)
        out.update(revalued=int(r.get("trickle") or 0), revalue_left=int(r.get("trickle_left") or 0))
    mark("pre")
    lane2_done: dict[str, bool] = {"v": False}

    def _lane2_supply() -> None:
        """Lane 2 (2026-11-18): listing facts, the live re-value trickle and the day's new valuations run only AFTER
        Lane 1 (held notes, the inbox, partner-thread replies), so a reply never waits behind 90 s of valuations."""
        if lane2_done["v"]:
            return
        lane2_done["v"] = True
        if not (task == "run" and t.weekday() < 6 and 8 <= t.hour < 20):
            return
        # Supply grows all day, not only at the 5:17 refresh: a few unvalued listings and listings flagged for a
        # re-underwrite are valued live in each run (small budget, daily cap; engine/offer_math.py::trickle).
        from engine.offer_math import trickle
        try:
            # the living area / rents the listing itself states (engine/listing_facts.py): a stated area is saved
            # and queued for the live re-value below, so a "send your offer" reply finds a firm number ready
            from engine import listing_facts
            with session_scope() as s:
                lf = listing_facts.enrich(s)
            if lf.get("sqft_found"):
                out["sqft_found"] = lf["sqft_found"]
        except Exception:                          # noqa: BLE001 - never stops the inbox or the sends
            out["facts_error"] = 1
        try:
            with session_scope() as s:
                out.update(trickle(s))
        except Exception:                          # noqa: BLE001 - never stops the inbox or the sends
            out["trickle_error"] = 1
        try:
            from swarm.orchestrator import run_agent
            r = run_agent("value_new_listings", cap=DAY_VALUE_CAP, max_minutes=DAY_VALUE_MINUTES)
            out["new_valued"] = int(((r.metrics_json or {}).get("valued") or 0) if r is not None else 0)
        except Exception:                          # noqa: BLE001
            out["new_value_error"] = 1
        mark("supply")

    if task == "facts":
        # The backfill (operator 2026-11-14): every house the parser just gave a living area is re-valued live with
        # recent sold comps, fixers first, inside a 45-minute budget (Realtor.com stays throttled; a refusal stops it),
        # then the clone tiers are counted (counts only in the public log).
        from engine import lead_scoring
        from engine.offer_math import trickle
        try:
            with session_scope() as s:
                tr = trickle(s, limit=2000, budget_seconds=45 * 60, daily_cap=10 ** 6)
            out.update(revalued=int(tr.get("trickle") or 0), revalue_left=int(tr.get("trickle_left") or 0))
        except Exception as exc:                   # noqa: BLE001 - reported by name only (public log)
            out["revalue_error"] = type(exc).__name__
        with session_scope() as s:
            out.update(lead_scoring.tier_counts(s))
        try:
            # the county rosters of investor agents ready for a partner note (counts only; tri-state 2026-11-15)
            from engine import deal_desk
            with session_scope() as s:
                out.update(deal_desk.county_rosters(s))
        except Exception as exc:                   # noqa: BLE001 - reported by name only (public log)
            out["roster_error"] = type(exc).__name__
    if task == "value":
        # Price the listings a harvest brought in (2026-11-04: the first cloud harvest found 1,567 unvalued listings
        # and used 42 of the refresh's 45 minutes): after 9 PM / before 7 AM up to 70 minutes, in the day 30.
        from swarm.orchestrator import run_agent
        night = t.hour >= 21 or t.hour < 7
        if night and rotation_fresh(hours=6):
            out["rotation_skipped"] = "fresh"
        elif night:
            # tri-state rotation (2026-11-15): the night run harvests the next expansion group first (<= 15 min), so
            # each group comes round twice as often and its new listings are valued in the same run; skipped when a
            # harvest moved the cursor in the last 6 hours (after task `harvest`, the whole hour goes to valuations)
            try:
                h = run_agent("stale_listings", rotation_only=True, rotation_groups=1, rotation_minutes=15)
                hm = (h.metrics_json or {}) if h is not None else {}
                out.update(rotation_zips=int(hm.get("rotation_zips_harvested") or 0),
                           rotation_done=int(hm.get("rotation_groups_done") or 0))
            except Exception as exc:               # noqa: BLE001 - reported by name only (public log)
                out["rotation_error"] = type(exc).__name__
        r = run_agent("value_new_listings", cap=600, max_minutes=55 if night else 30)
        m = (r.metrics_json or {}) if r is not None else {}
        out.update(new_valued=int(m.get("valued") or 0), unvalued_left=int(m.get("left_for_next_run") or 0))
        if night and out["unvalued_left"] >= VALUE_MORE_MIN_LEFT and out["new_valued"] > 0:
            marker = root / VALUE_MORE.relative_to(ROOT)
            marker.parent.mkdir(parents=True, exist_ok=True)
            marker.write_text("1")
            out["value_more"] = 1
    if task == "harvest":
        # The full tri-state harvest at once (2026-11-15, before the credit burner): every enabled expansion group (NJ
        # outer counties, Lehigh Valley + PA suburbs, Westchester / Hudson Valley / Long Island) inside 70 minutes,
        # then 20 minutes of valuations. Realtor.com stays throttled and a refusal stops it (homeharvest_provider).
        from swarm.orchestrator import run_agent
        try:
            h = run_agent("stale_listings", rotation_only=True, rotation_groups=10, rotation_minutes=70)
            hm = (h.metrics_json or {}) if h is not None else {}
            out.update(rotation_zips=int(hm.get("rotation_zips_harvested") or 0),
                       rotation_done=int(hm.get("rotation_groups_done") or 0))
        except Exception as exc:                   # noqa: BLE001 - reported by name only (public log)
            out["rotation_error"] = type(exc).__name__
        try:
            r = run_agent("value_new_listings", cap=600, max_minutes=15)
            m = (r.metrics_json or {}) if r is not None else {}
            out.update(new_valued=int(m.get("valued") or 0), unvalued_left=int(m.get("left_for_next_run") or 0))
        except Exception as exc:                   # noqa: BLE001
            out["value_error"] = type(exc).__name__
    if task == "burn":
        # The Claude batch burner (engine/ai_batch.py): polls, ingests and submits for up to 80 minutes at night and 15
        # in the day (the inbox waits while one run holds the desk); every other desk run also ticks it once (below),
        # so batches still running when this ends are booked by the next runs.
        try:
            from engine import ai_batch
            b = ai_batch.burn(minutes=80 if (t.hour >= 21 or t.hour < 7) else 15, poll_seconds=60)
            # the public log keeps flat numbers only: ai_A_spent, ai_A_done, ai_A_rejected, ai_A_left, ... per job
            for job, row in (b.pop("ai_jobs", None) or {}).items():
                for k, v in row.items():
                    out[f"ai_{job}_{k}"] = v
            out.update(b)
        except Exception as exc:                   # noqa: BLE001 - reported by name only (public log)
            out["ai_error"] = type(exc).__name__
    if task == "audit":
        # The forensic audit (engine/ceo_audit.py): the report names streets and agents, so it goes to the operator's
        # own inbox ("[njw-audit] ..."); the public log gets counts only.
        try:
            from db.models import utcnow as _utcnow
            from engine import ceo_audit
            with session_scope() as s:
                text, counts = ceo_audit.build(s, _utcnow())
            out.update(counts)
            out["audit_mailed"] = int(ceo_audit.mail(text, t.replace(tzinfo=None), smtp_factory))
        except Exception as exc:                   # noqa: BLE001 - reported by name only (public log)
            out["audit_error"] = type(exc).__name__
    if task in ("stats", "run") and 8 <= t.hour < 21:
        try:
            from engine import cold_guard as _cg
            with session_scope() as s:
                sp = _cg.bounce_split(s, now)
            out.update(bounce7_openers=sp["openers"], bounce7_partners=sp["partners"])
        except Exception as exc:                   # noqa: BLE001 - reported by name only
            out["bounce_split_error"] = type(exc).__name__
    if task == "stats":
        # Where the pipeline stands (engine/outreach_stats.py): counts only, safe for the public run log.
        from engine.outreach_stats import flat, funnel
        with session_scope() as s:
            out.update(flat(funnel(s, t.replace(tzinfo=None))))
    if os.environ.get("CALL_SHEET", "on").strip().lower() == "off":
        # Paused (2026-11-09, the operator stopped the 100-call MLS sheet): no new sheet, and today's frozen one is
        # cleared so its call blocks and catch-up event leave the calendar on the next sync.
        from db.models import SwarmState
        from engine import call_sheet as cs
        with session_scope() as s:
            row = s.get(SwarmState, cs.STATE_KEY)
            if row is not None and (row.value_json or {}).get("rows"):
                row.value_json = {}
        out["call_sheet"] = 0
    elif t.weekday() < 6 and 7 <= t.hour < 21:
        # The day's call sheet (engine/call_sheet.py), frozen at its first build so codes mean the same call all day;
        # task `sheet` rebuilds the blocks nobody has called yet with today's rules.
        from engine import call_sheet as cs
        with session_scope() as s:
            rows = cs.rebuild_unstarted(s, t.replace(tzinfo=None)) if task == "sheet" else cs.today(s, t.replace(tzinfo=None))
            out["call_sheet"] = len(rows)
    if task == "approve" and approve_id:
        try:
            with session_scope() as s:
                gm.approve(s, approve_id, now=now, smtp_factory=smtp_factory)
            out["approved"] = 1
        except (gm.ApprovalError, RuntimeError) as exc:
            out["approve_error"] = type(exc).__name__
    if task == "dismiss" and approve_id:
        # After a call that settled it ("they took another offer", "I'll call back"): the reply stops waiting.
        try:
            with session_scope() as s:
                gm.dismiss(s, approve_id, "handled on a call")
            out["dismissed"] = 1
        except gm.ApprovalError as exc:
            out["dismiss_error"] = type(exc).__name__
    if task == "note" and note:
        out.update(apply_note(note, desk_key, now=now, smtp_factory=smtp_factory))
    if task in ("digest", "agents"):
        # "agents": only the flipper-connected agents report + the prospect pipeline (no digests re-sent).
        try:
            out.update(send_digests(user, pw, now=now, smtp_factory=smtp_factory, digests=task == "digest"))
        except Exception as exc:                   # noqa: BLE001 - reported by name only (public log)
            out["digest_error"] = type(exc).__name__
    if task == "offer" and lead_id:
        # After a call ("send it in writing"): the lead's next e-mail, the same one `gmail --send-offer` sends (Touch 2
        # at the desk's own opening price, with the Offer Summary and the LOI, in the agent's thread). Only ids travel
        # through the public workflow inputs; the price never does, so nothing here can go above the walk-away.
        from engine import autopilot
        try:
            with session_scope() as s:
                r = autopilot.send(s, lead_id, "smtp", now=now, smtp_factory=smtp_factory)
            out["offer_sent"] = 1 if r.get("kind") else 0
        except (autopilot.AutopilotError, gm.ApprovalError, RuntimeError) as exc:
            out["offer_error"] = type(exc).__name__
    mark("tasks")
    try:
        from engine import agent_outreach as _ao_ledger
        with session_scope() as s:
            repaired = _ao_ledger.reconcile_sent_ledger(s)      # an e-mail whose record failed after the send gets one now
        if repaired:
            out["send_records_repaired"] = repaired
    except Exception as exc:                      # noqa: BLE001 - reported by name only (public log)
        out["ledger_error"] = type(exc).__name__
    if gm.in_send_hours(now) and task not in ("forget",):
        # note items held for the send window ("not_before"): first, so the desk's own answers never go on top
        try:
            out.update(run_scheduled(now=now, smtp_factory=smtp_factory))
        except Exception as exc:                  # noqa: BLE001 - reported by name only (public log)
            out["scheduled_error"] = type(exc).__name__
    mark("scheduled")
    if 8 <= t.hour < 21:
        try:
            r = _inbox_once_more(lambda: gm.run_inbox(send=gm.in_send_hours(now), now=now, smtp_factory=smtp_factory))
            p = r.get("poll") or {}
            out.update(new=int(p.get("checked") or 0), replies=int(p.get("matched") or 0),
                       sent=int(r.get("sent_now", 0)) + int(p.get("sent") or 0),
                       waiting=sum(1 for x in r.get("rows", []) if x["status"] == "needs_approval"))
            if p.get("daniels_law"):
                out["daniels_law"] = int(p["daniels_law"])     # nondisclosure requests honored (counts only)
            if r.get("send_error") or not r.get("ok"):
                out["gmail_error"] = True
            try:
                from engine import deal_locks
                with session_scope() as s:
                    held = deal_locks.send_alerts_stats(s, now, smtp_factory)
                if held["sent"]:
                    out["hold_alerts"] = held["sent"]
                if held["coalesced"]:
                    out["hold_coalesced"] = held["coalesced"]     # messages folded into a summary e-mail (counts only)
            except Exception as exc:              # noqa: BLE001 - reported by name only (public log)
                out["hold_alert_error"] = type(exc).__name__
            if gm.in_send_hours(now):
                a = gm.auto_approve(now=now, smtp_factory=smtp_factory)
                out["auto_answered"] = len(a["sent"])
                # a house that just turned warm (accepted / close on price / proof of funds asked): line up a co-buyer
                # in that county the same hour (engine/partner_blast.py; the firm outbox sends it)
                try:
                    from engine import partner_blast
                    with session_scope() as s:
                        out.update({k: v for k, v in partner_blast.auto_run(s, now).items() if v})
                except Exception as exc:          # noqa: BLE001 - reported by name only (public log)
                    out["auto_blast_error"] = type(exc).__name__
                # Lane 1 (c): partners' memos and other answers in a thread go now (a watched house that just got its
                # price included), before any valuation or cold e-mail
                try:
                    from engine import firm_outbox as _fo
                    with session_scope() as s:
                        told = _fo.notify_priced(s, now)
                        corr = _fo.dispatch_corridor_memos(s, now)        # 4.4b: new corridor deals to agreed partners
                        jv = _fo.send_match_alerts(s, now, smtp_factory)   # 4.5: JV agreement ready, PDF attached
                    from engine import gv_bridge as _gv
                    out.update(_gv.run_sync(now=now))                       # texts: one state machine with e-mail
                    if told:
                        out["price_memos"] = told
                    if corr:
                        out["corridor_memos"] = corr
                    if jv:
                        out["jv_alerts"] = jv
                    fr = _fo.send_due(now=now, smtp_factory=smtp_factory, replies_only=True)
                    if fr.get("sent"):
                        out["thread_replies_sent"] = int(fr["sent"])
                except Exception as exc:          # noqa: BLE001 - reported by name only (public log)
                    out["lane1_error"] = type(exc).__name__
                _lane2_supply()
                if os.environ.get("OPENER_DRIP", "off").strip().lower() == "on":
                    # 2026-11-14 scale-up: one opener per run on the shared 4.5-6.5 minute clock, evenly paced
                    d = gm.drip_openers(int(os.environ.get("DAILY_OPENERS", "30")), now=now, smtp_factory=smtp_factory)
                    if d is not None:
                        out.update(openers=int(d.get("openers") or 0), nudges=int(d.get("followups") or 0),
                                   openers_today=int(d.get("openers_today") or 0),
                                   openers_ai_today=int(d.get("openers_ai_today") or 0))
                    elif gm.last_drip_skip:
                        out["drip_skip"] = gm.last_drip_skip
                        if str(gm.last_drip_skip).startswith("paused"):
                            try:                    # the numbers behind the pause (counts only, no address)
                                from engine import cold_guard as _cg
                                with session_scope() as _ps:
                                    out.update(_cg.pause_stats(_ps))
                            except Exception as _exc:   # noqa: BLE001 - the pause itself is what matters
                                out["pause_stats_error"] = type(_exc).__name__
                else:
                    d = gm.daily_openers(int(os.environ.get("DAILY_OPENERS", "30")),
                                         at=os.environ.get("OPENER_WAVES", "10:30,14:00,16:30"), now=now,
                                         smtp_factory=smtp_factory, background=False)
                    if d is not None:
                        out["openers"] = int(d.get("sent") or 0)
        except (OSError, imaplib.IMAP4.error, smtplib.SMTPException) as exc:
            # Gmail dropped the line (2026-11-05: a TimeoutError and an IMAP "abort" each failed a whole run). What was
            # read or sent is committed per message; the next run ~6 minutes later picks up from the last UID it saw.
            # The calendar still syncs and the run stays green.
            out["gmail_error"] = type(exc).__name__
    _lane2_supply()                                   # Lane 2 still runs when the inbox step failed or was skipped
    mark("inbox")
    if os.environ.get("FIRM", "on").strip().lower() != "off" and (7 <= t.hour < 21 or task == "firm-run"):
        # The 10-stream research firm (engine/swarm_firm.py): due streams inside a time budget, then the priority
        # outbox. task `firm-run` runs every stream now with a long budget.
        try:
            from engine import swarm_firm
            r = swarm_firm.tick(now=now, smtp_factory=smtp_factory, send=True, force=task == "firm-run",
                                budget_seconds=900 if task == "firm-run" else None)
            ran = {k: v for k, v in (r.get("streams") or {}).items() if isinstance(v, dict) and "status" not in v}
            out["firm_streams_run"] = len(ran)
            out.update({k: v for k, v in r.items() if k.startswith("sheriff_")})     # tier A / B and digest counts only
            errs = [k for k, v in ran.items() if v.get("error")]
            if errs:
                out["firm_errors"] = ",".join(errs)
            box = r.get("outbox") or {}
            out["firm_sent"] = int(box.get("sent") or 0)
            if box.get("error"):
                out["firm_send_error"] = str(box["error"])[:40]
            if box.get("blocked"):
                out["firm_blocked"] = str(box["blocked"])[:60]
            if r.get("targets_seeded"):
                out["firm_targets_seeded"] = int(r["targets_seeded"])
        except Exception as exc:                   # noqa: BLE001 - the firm never stops the desk
            out["firm_error"] = type(exc).__name__
    mark("firm")
    if task in ("firm", "firm-run"):
        from engine import swarm_firm
        with session_scope() as s:
            out.update(swarm_firm.flat(swarm_firm.status(s, t.replace(tzinfo=None))))
            from engine import firm_outbox as fo
            out.update(fo.notes_report(s))       # partner / buyer notes in 24 h by status and reason code
    mark("status")
    if task not in ("burn", "note", "approve", "dismiss", "offer"):
        # one burner tick after the inbox and the sends (engine/ai_batch.py): book ended batches, send new ones
        try:
            from engine import ai_batch
            with session_scope() as s:
                if not ai_batch.enabled(s):
                    out.update(ai_batch.tick(s))
                    # $ booked and answers kept per job, every run (cheap: the ledger only; task burn adds "left")
                    for job, row in ai_batch.job_summary(s, left=False).items():
                        out[f"ai_{job}_spent"], out[f"ai_{job}_done"] = row["spent"], row["done"]
        except Exception as exc:                   # noqa: BLE001 - the burner never stops the desk
            out["ai_error"] = type(exc).__name__
    mark("burn")
    if gcal_sync.configured():
        try:
            with session_scope() as s:
                res = gcal_sync.sync(s, now=t.replace(tzinfo=None))
            out["calendar"] = "ok" if not res.error else calendar_code(res.error)
            if res.error:
                out["calendar_queued"] = int(res.queued or 0)
        except Exception as exc:                   # noqa: BLE001 - the calendar never stops the desk
            out["calendar"] = type(exc).__name__
    mark("calendar")
    if (task == "run" and now is None and os.environ.get("OPENER_DRIP", "off").strip().lower() == "on"
            and os.environ.get("SECOND_COLD_SLOT", "on").strip().lower() == "on"):
        # A second cold slot at the end of the run (2026-11-16: a run takes ~8.5 minutes end to end, so one cold
        # e-mail per run capped the day near 85 of the 110; 36 of 80 openers by 6:30 PM). The same shared clock,
        # pace and fair share decide: it sends only when the 4.5-6.5 minute gap since this run's first one has passed.
        try:
            if gm.in_send_hours(None):
                # the deck takes ~2.5 minutes to build: not again when this run's first drip found no card or the
                # day's openers are done (2026-11-17 timings: supply=128 inbox=163 slot2=153)
                d = None if str(out.get("drip_skip") or "").startswith(("no_cards", "limit")) else \
                    gm.drip_openers(int(os.environ.get("DAILY_OPENERS", "30")), smtp_factory=smtp_factory)
                n = int((d or {}).get("openers") or 0)
                if n:
                    out["openers"] = int(out.get("openers") or 0) + n
                    out["openers_today"] = int((d or {}).get("openers_today") or 0)
                    out["slot2"] = "opener"
                elif os.environ.get("FIRM", "on").strip().lower() != "off":
                    from engine import firm_outbox as fo
                    box = fo.send_due(smtp_factory=smtp_factory, limit=1)
                    if int(box.get("sent") or 0):
                        out["firm_sent"] = int(out.get("firm_sent") or 0) + int(box["sent"])
                        out["slot2"] = "note"
        except Exception as exc:                   # noqa: BLE001 - the second slot never stops the desk
            out["slot2_error"] = type(exc).__name__
    mark("slot2")
    if (task == "run" and now is None and os.environ.get("OPENER_DRIP", "off").strip().lower() == "on"
            and os.environ.get("COLD_DRAIN", "on").strip().lower() == "on"):
        # The cold drain (engine/throughput.py::cold_drain, 2026-11-19): a run used to send one or two cold e-mails and
        # spend the rest of its ~19-minute cycle on other work (~6 an hour against the ~11 an hour the 110 plan needs).
        # It now keeps sending one each time the shared cold clock opens, for up to COLD_DRAIN_SECONDS (default 270, about one cycle); never with FIRM=off.
        try:
            if gm.in_send_hours(None):
                from engine import throughput
                got = throughput.cold_drain(out, smtp_factory=smtp_factory)
                if got.get("openers"):
                    out["openers"] = int(out.get("openers") or 0) + got["openers"]
                if got.get("notes"):
                    out["firm_sent"] = int(out.get("firm_sent") or 0) + got["notes"]
                if got.get("nudges"):
                    out["nudges"] = int(out.get("nudges") or 0) + got["nudges"]
        except Exception as exc:                   # noqa: BLE001 - the drain never stops the desk
            out["drain_error"] = type(exc).__name__
    mark("drain")
    if task in ("run", "stats") and 8 <= t.hour < 21:
        # the day's outbound picture (engine/throughput.py): counts and short codes only (the log is public)
        try:
            from engine import throughput
            with session_scope() as s:
                out.update(throughput.flat(throughput.throughput_report(s, now)))
        except Exception as exc:                   # noqa: BLE001 - reported by name only
            out["throughput_error"] = type(exc).__name__
    if t.hour >= 20 and _state_get("backup_day") != t.date().isoformat():
        parts = send_bundle(user, pw, seal(make_bundle(root, db=True), public_hex(desk_key)), "db", now=t,
                            smtp_factory=smtp_factory)
        _state_set(backup_day=t.date().isoformat())
        out["backup_parts"] = parts
    mark("end")
    out["t"] = " ".join(f"{lbl}={round(t1 - t0)}" for (_, t0), (lbl, t1) in zip(marks, marks[1:]) if t1 - t0 >= 5)
    return out
