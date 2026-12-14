"""Gmail plumbing shared by the SMTP sender (engine/agent_outreach.py) and the IMAP reader (engine/gmail_autopilot.py).

* ssl_context(): certificates from certifi when it is installed. The python.org macOS installer ships without a
  system certificate store (until "Install Certificates.command" is run), and then every TLS connection to
  smtp.gmail.com / imap.gmail.com fails with SSLCertVerificationError.
* clean_app_password(): Google shows the app password as "abcd efgh ijkl mnop"; spaces and hyphens are not part of it.
* explain(): the plain-English reason behind an SMTP / IMAP / network failure. The dashboard shows it instead of a
  bare 500. The password is never part of the text.
* Multi-inbox pool (engine/sender_pool.py): every helper here takes the mailbox's own (user, password) where it needs
  one; with no argument it means the primary mailbox (SMTP_USER / SMTP_APP_PASSWORD), exactly as before.
  `primary_credentials()`, `format_address()`, `sign_in_failed()`, `hard_bounce_text()` and `redact()` are the small
  pieces the pool uses. A sign-in failure on a pool mailbox is never fatal for a batch (`is_fatal(pool=True)`): the pool
  trips that mailbox and the next e-mail leaves from another one.
"""
from __future__ import annotations

import os
import re
import smtplib
import socket
import ssl
from email.utils import formataddr
from typing import Any


class GmailSendError(RuntimeError):
    """Gmail did not take the message; str() is the sentence to show the operator. fatal: every other e-mail
    would fail the same way (sign-in, certificates, network), so a batch stops instead of trying the rest."""

    def __init__(self, message: str, *, fatal: bool = False, account: str | None = None):
        super().__init__(message)
        self.fatal = fatal
        self.account = account             # the pool mailbox id that failed (None = the primary / not tracked)


def domain_missing(addr: str | None) -> bool:
    """True when DNS says e-mail to this address can't be delivered (`engine.cold_guard.dead_domain`)."""
    from engine.cold_guard import dead_domain
    return dead_domain(addr) is not None


def sign_in_failed(exc: BaseException) -> bool:
    """Gmail refused the mailbox's own sign-in (a wrong or revoked app password)."""
    return isinstance(exc, smtplib.SMTPAuthenticationError)


def is_fatal(exc: BaseException, *, pool: bool = False) -> bool:
    """Every other e-mail would fail the same way. pool=True: the failing mailbox is one of the extra pool mailboxes,
    so a sign-in failure is that mailbox's problem only (the pool trips it and the batch goes on from another one)."""
    if isinstance(exc, (smtplib.SMTPRecipientsRefused, smtplib.SMTPDataError)):
        return False                       # this one address / message only
    if pool and sign_in_failed(exc):
        return False
    return isinstance(exc, (smtplib.SMTPAuthenticationError, smtplib.SMTPSenderRefused, ssl.SSLError, OSError,
                            smtplib.SMTPServerDisconnected))


def is_transient(exc: BaseException) -> bool:
    """A failure worth one more try a few seconds later: Gmail dropped the line (it does this after a burst of
    sign-ins, on a flaky Wi-Fi, or with a 421 "try again later"), or answered with a temporary 4xx code. A refused
    sign-in, a certificate problem, a refused address or a blocked port is not: it fails the same way every time."""
    if isinstance(exc, (smtplib.SMTPAuthenticationError, smtplib.SMTPRecipientsRefused, ssl.SSLError,
                        ConnectionRefusedError, socket.gaierror)):
        return False
    if isinstance(exc, (smtplib.SMTPServerDisconnected, smtplib.SMTPConnectError, ConnectionResetError,
                        ConnectionAbortedError, BrokenPipeError)):
        return True
    code = getattr(exc, "smtp_code", None)
    return isinstance(code, int) and 400 <= code < 500


def ssl_context() -> ssl.SSLContext:
    try:
        import certifi
    except ImportError:                                   # pragma: no cover - certifi ships with requests
        return ssl.create_default_context()
    return ssl.create_default_context(cafile=certifi.where())


def clean_app_password(password: str | None) -> str:
    return re.sub(r"[\s\-]", "", password or "").strip()


def primary_credentials() -> tuple[str, str]:
    """The primary mailbox (the one the desk reads over IMAP): (SMTP_USER, cleaned SMTP_APP_PASSWORD)."""
    return (os.environ.get("SMTP_USER") or "").strip(), clean_app_password(os.environ.get("SMTP_APP_PASSWORD"))


def ops_credentials() -> tuple[str, str, str]:
    """Where machine alerts go and the login that sends them: (sign-in address, its app password, recipient). The recipient is
    `OPS_MAIL_TO` when set, signed in as the pool mailbox with that address when there is one; else the primary sends."""
    user, password = primary_credentials()
    ops = (os.environ.get("OPS_MAIL_TO") or "").strip()
    from engine.mailbox_pool import slots
    for n in slots(os.environ):
        if ops and (os.environ.get(f"POOL_SMTP_{n}_USER") or "").strip().lower() == ops.lower():
            return ops, clean_app_password(os.environ.get(f"POOL_SMTP_{n}_PASS")), ops
    return user, password, ops or user


def format_address(display_name: str | None, email: str) -> str:
    """`Name <e-mail>` for a From header (RFC 2047 for non-ASCII names); the bare address when there is no name."""
    name = (display_name or "").strip()
    return formataddr((name, email)) if name else email


def sender_address(email: str) -> str:
    """The operator's public identity, independent of the SMTP login or settings label."""
    return format_address("Maharsh Khatri", email)


def redact(text: str, *extra: str | None) -> str:
    """Remove every app password we know (SMTP_APP_PASSWORD, each pool mailbox's password variable, `extra`) from a
    message before it is logged, stored or shown. Raw and cleaned forms are both removed."""
    secrets: list[str] = [os.environ.get("SMTP_APP_PASSWORD") or "", *(x or "" for x in extra)]
    try:
        from engine import sender_pool
        secrets.extend(os.environ.get(n) or "" for n in sender_pool.password_env_names())
    except Exception:                      # noqa: BLE001 - redaction must never be the thing that fails
        pass
    out = text
    for raw in secrets:
        for form in {raw.strip(), clean_app_password(raw)}:
            if len(form) >= 8:
                out = out.replace(form, "***")
    return out


_STATUS = re.compile(r"\b([245])\.(\d{1,3})\.(\d{1,3})\b")
_HARD_WORDS = re.compile(r"(?i)\b(user unknown|no such user|address not found|couldn'?t be found|does not exist|"
                         r"invalid (?:recipient|address|mailbox)|mailbox unavailable|recipient (?:address )?rejected|"
                         r"unable to receive mail|domain (?:not found|does not exist))\b")


_RECIPIENT_REFUSED = re.compile(r"(?i)\b(?:envelope blocked|user block|recipient (?:address )?(?:blocked|rejected)|"
                                r"blocked by (?:the )?recipient)\b")


def hard_bounce_text(text: str | None) -> bool:
    """A permanent "this address is invalid" failure (5.1.x such as 5.1.1, 5.4.1, or the plain words for it), from an
    SMTP error or a bounce body. Not a hard bounce: a delay or temporary failure (4.x.x, 4.4.x), a full inbox (5.2.2),
    or Gmail's own block (5.7.x); those never count against a mailbox's invalid-address rate."""
    flat = text or ""
    statuses = [(int(c), int(sub), int(det)) for c, sub, det in _STATUS.findall(flat)]
    if any(c == 4 for c, _, _ in statuses):
        return False
    if any((c, sub, det) == (5, 2, 2) for c, sub, det in statuses):
        return False
    if any(c == 5 and sub == 7 for c, sub, _ in statuses):
        # a recipient's own refusal (Mimecast "550 5.7.0 Envelope blocked - User Block", "recipient rejected") is that
        # address being dead to us: hard. Any other 5.7.x (Gmail's 5.7.1 / 5.7.28 account blocks) never is.
        return all((sub, det) == (7, 0) for c, sub, det in statuses if c == 5 and sub == 7) and \
            bool(_RECIPIENT_REFUSED.search(flat[:8000]))
    if any(c == 5 and (sub == 1 or (sub, det) == (4, 1)) for c, sub, det in statuses):
        return True
    return bool(_HARD_WORDS.search(flat[:8000])) and not any(c == 5 and sub in (2, 7) for c, sub, _ in statuses)


def _google_text(exc: Any) -> str:
    raw = getattr(exc, "smtp_error", b"") or b""
    text = raw.decode("utf-8", "replace") if isinstance(raw, bytes) else str(raw)
    text = re.sub(r"\s+", " ", text).strip()
    text = re.sub(r"\s*https?://\S+", "", text)
    return f"{getattr(exc, 'smtp_code', '')} {text}".strip()[:160]


def explain(exc: BaseException, user: str = "", host: str = "smtp.gmail.com", *, pool: bool = False) -> str:
    """One or two sentences the operator can act on. Known app passwords are removed from the text."""
    return redact(_explain(exc, user, host, pool))


def _explain(exc: BaseException, user: str, host: str, pool: bool) -> str:
    if pool and isinstance(exc, smtplib.SMTPAuthenticationError):
        return (f"Gmail refused the sign-in for the extra sending mailbox {user or '(unnamed)'} ({_google_text(exc)}). "
                "That mailbox is paused and the other mailboxes keep sending. Create a new 16-letter app password "
                "on that Google account and put it in the environment variable named in its sender_accounts entry, "
                "then reset it (sender pool reset).")
    if isinstance(exc, smtplib.SMTPAuthenticationError):
        return (f"Gmail refused the sign-in for {user or 'your Gmail address'} ({_google_text(exc)}). In ⚙️ My Setup use a "
                "16-letter app password created on that same Google account (Google Account > Security > 2-Step "
                "Verification on > App passwords); your normal Gmail password won't work.")
    if isinstance(exc, ssl.SSLCertVerificationError) or "CERTIFICATE_VERIFY_FAILED" in str(exc):
        return ("This Mac's Python couldn't verify Gmail's security certificate. In Terminal run "
                "`cd ~/realestateauto && .venv/bin/pip install -U certifi`, then restart the dashboard (or double-click "
                "'Install Certificates.command' in Applications > Python 3.x).")
    if isinstance(exc, smtplib.SMTPRecipientsRefused):
        to = ", ".join(exc.recipients) if getattr(exc, "recipients", None) else "the agent"
        return f"Gmail refused the agent's address ({to}): it may be mistyped or closed. Call or text them instead."
    if isinstance(exc, smtplib.SMTPSenderRefused):
        return f"Gmail refused to send from {user or 'this address'} ({_google_text(exc)})."
    if isinstance(exc, smtplib.SMTPDataError):
        text = _google_text(exc)
        if "limit" in text.lower() or str(getattr(exc, "smtp_code", "")).startswith("55"):
            return f"Gmail stopped this message ({text}). If it mentions a sending limit, wait a day before sending more."
        return f"Gmail rejected the message ({text})."
    if isinstance(exc, smtplib.SMTPServerDisconnected):
        return ("Gmail closed the connection before the message went out, so nothing was sent. It goes out on "
                "the next inbox check, or run the same command again in a minute.")
    if isinstance(exc, socket.gaierror):
        return f"Couldn't find {host}: check the internet connection and try again."
    if isinstance(exc, (TimeoutError, socket.timeout)):
        return (f"{host} didn't answer in time. Check the internet connection (school and work Wi-Fi sometimes block "
                "e-mail ports) and try again.")
    if isinstance(exc, ConnectionRefusedError):
        return f"{host} refused the connection: this network may block e-mail ports. Try another Wi-Fi or a hotspot."
    if isinstance(exc, ssl.SSLError):
        return f"The secure connection to {host} failed ({exc.__class__.__name__}: {exc}). Try again in a minute."
    if isinstance(exc, smtplib.SMTPException):
        return f"Gmail error: {exc}"
    if isinstance(exc, OSError):
        return f"Couldn't reach {host} ({exc}). Check the internet connection and try again."
    return f"{type(exc).__name__}: {exc}"


MAX_MIME_BYTES = 15_000_000


def attach_files(message, attachments: list[str]):
    """Return a multipart/mixed message, capped at 15 MB including transfer encoding."""
    import mimetypes
    from email.mime.application import MIMEApplication
    from email.mime.image import MIMEImage
    from email.mime.multipart import MIMEMultipart
    from pathlib import Path

    if not attachments:
        return message
    mixed = MIMEMultipart("mixed")
    for key, value in list(message.items()):
        if key.lower() not in ("content-type", "content-transfer-encoding", "mime-version"):
            mixed[key] = str(value)
            del message[key]
    mixed.attach(message)
    total = 0
    for filename in attachments:
        path = Path(filename)
        with path.open("rb") as stream:
            data = stream.read(MAX_MIME_BYTES + 1)
        total += len(data)
        if total > MAX_MIME_BYTES:
            raise ValueError("attachments exceed the 15 MB MIME limit")
        ctype = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        main, sub = ctype.split("/", 1)
        part = MIMEImage(data, _subtype=sub) if main == "image" else MIMEApplication(
            data, _subtype=sub if main == "application" else "octet-stream")
        part.add_header("Content-Disposition", "attachment", filename=path.name)
        mixed.attach(part)
    if len(mixed.as_bytes()) > MAX_MIME_BYTES:
        raise ValueError("encoded message exceeds the 15 MB MIME limit")
    return mixed


GMAIL_SENDAS_SCOPE = "https://www.googleapis.com/auth/gmail.settings.basic"


def sync_gmail_sendas(emails: list[str] | tuple[str, ...], *, token_path: Any = None, service: Any = None) -> dict[str, Any]:
    """Patch Gmail web `sendAs` displayName & plain-text signature ONLY when the stored OAuth token carries `gmail.settings.basic`.

    Skips gracefully with status='skipped' when scopes or credentials are missing so automation never blocks on manual login.
    """
    import json
    from pathlib import Path
    from engine import human_copy as hc

    targets = [str(e or "").strip() for e in emails if str(e or "").strip()]
    if service is None:
        tok = Path(token_path) if token_path else Path(os.environ.get("GCAL_TOKEN_PATH") or Path(__file__).resolve().parents[1] / "config" / "token.json")
        if not tok.exists():
            return {"status": "skipped", "reason": "token_missing", "updated": [], "skipped": targets}
        try:
            data = json.loads(tok.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {"status": "skipped", "reason": "token_unreadable", "updated": [], "skipped": targets}
        scopes = set(data.get("scopes") or [])
        if GMAIL_SENDAS_SCOPE not in scopes:
            return {"status": "skipped", "reason": "missing_gmail_settings_basic_scope", "scopes": sorted(scopes), "updated": [], "skipped": targets}
        try:
            from google.oauth2.credentials import Credentials
            from googleapiclient.discovery import build
            creds = Credentials.from_authorized_user_info(data, sorted(scopes))
            service = build("gmail", "v1", credentials=creds, cache_discovery=False)
        except Exception as exc:  # noqa: BLE001
            return {"status": "skipped", "reason": f"oauth_init_{type(exc).__name__}", "updated": [], "skipped": targets}
    updated, skipped = [], []
    op = hc.operator()
    for addr in targets:
        sig_text = "\n".join(hc.mailbox_signature_lines(addr, op))
        try:
            service.users().settings().sendAs().patch(
                userId="me",
                sendAsEmail=addr,
                body={"displayName": "Maharsh Khatri", "signature": sig_text},
            ).execute()
            updated.append(addr)
        except Exception:  # noqa: BLE001 - single alias or permission mismatch skips cleanly
            skipped.append(addr)
    return {"status": "ok" if updated else "skipped", "updated": updated, "skipped": skipped}
