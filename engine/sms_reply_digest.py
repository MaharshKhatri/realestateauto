"""v6.8 (2026-12-10 audit: ~25 [SMS-REPLY] self-mails a day buried the real alerts): non-urgent inbound texts are batched into ONE
[SMS-REPLY] digest every 30 minutes. A text that asks a question, names a number, asks for a call or says stop still goes at once.
[CALL-NOW], [READY-TO-SIGN] and every [APPROVE-*] alert are not touched (they never pass through here).

The batch file (`sms_reply_batch.json` in the desk state directory) holds only what the immediate mail would have held, until the flush
sends it; it is cleared after a successful send. `flush(now)` is called on every queued text and by the SMS service's 5-minute worker.
"""
from __future__ import annotations

import logging
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from engine import desk_state

LOGGER = logging.getLogger(__name__)

ENABLED = True                      # fixtures before v6.8 pin it off: every [SMS-REPLY] goes at once
WINDOW = timedelta(minutes=30)
MAX_ITEMS = 40                      # a digest never grows past this: it is flushed early

_NUMBER = re.compile(r"\$\s?\d|\b\d{2,3}(?:[.,]\d)?\s?[kK]\b|\b\d{1,3}(?:,\d{3})+\b|\b\d{5,7}\b")
_CALL = re.compile(r"(?i)\b(?:call me|give me a (?:call|ring)|call (?:me )?back|can you call|please call|phone call|ring me|"
                   r"talk (?:on the phone|by phone)|hop on a call)\b")


def path() -> Path:
    return Path(desk_state.directory()) / "sms_reply_batch.json"


def urgent(text: str) -> bool:
    """A question, a number, a call request or a stop request: the operator hears about it at once."""
    text = text or ""
    if "?" in text or _NUMBER.search(text) or _CALL.search(text):
        return True
    try:
        from engine.sms_gateway import classify_inbound_text
        return classify_inbound_text(text) == "stop"
    except Exception:                                                 # noqa: BLE001 - can't tell = treat as urgent
        return True


def _emit(subject: str, body: str) -> bool:
    from engine import desk_alerts
    return bool(desk_alerts.emit("SMS-REPLY", subject, body))


REPORTED_KEEP = timedelta(days=4)   # v7.2: how long a reported text's key is remembered (the redraft sweep re-opens texts up to 23 h old)


def _seen(doc: dict, key: str, now: datetime) -> bool:
    """v7.2 (Dec 11: 10+ digests since 3:51 AM re-printed the same Dec 10 text, 2-4 times in one e-mail): every retry of an unanswered
    text re-ran the handler, and each run reported it again. A text is reported once, by its provider event / message id."""
    reported = doc.setdefault("reported", {})
    cutoff = (now - REPORTED_KEEP).astimezone(timezone.utc).isoformat()
    for k in [k for k, at in reported.items() if str(at) < cutoff]:
        reported.pop(k, None)
    if key in reported:
        return True
    reported[key] = now.astimezone(timezone.utc).isoformat()
    return False


def notify(subject: str, body: str, text: str, now: datetime | None = None, *, emit: Any = None, key: str = "") -> str:
    """One inbound text for the operator: "sent" (urgent, at once), "queued" (into the 30-minute digest), "flushed" (it closed a
    digest that was due) or "duplicate" (this text, by `key`, was already reported). Never raises; a failure to queue sends it at once."""
    emit = emit or _emit
    now = now or datetime.now(timezone.utc)
    if key and ENABLED:
        try:
            with desk_state.edit(path(), {"items": []}) as doc:
                if _seen(doc, str(key), now):
                    return "duplicate"
        except Exception:                                             # noqa: BLE001 - can't tell = report it
            LOGGER.warning("sms reply digest: reported-key check failed")
    if not ENABLED or urgent(text):
        emit(subject, body)
        return "sent"
    try:
        with desk_state.edit(path(), {"items": []}) as doc:
            items = doc.setdefault("items", [])
            if any(i.get("subject") == subject[:160] and i.get("body") == body[:2500] for i in items):
                return "duplicate"                                    # v7.2: the same text twice in one digest
            items.append({"at": now.astimezone(timezone.utc).isoformat(), "subject": subject[:160], "body": body[:2500]})
    except Exception:                                                 # noqa: BLE001 - never lose the text: send it now
        LOGGER.warning("sms reply digest: queue failed, sending at once")
        emit(subject, body)
        return "sent"
    return "flushed" if flush(now, emit=emit) else "queued"


def flush(now: datetime | None = None, *, force: bool = False, emit: Any = None) -> int:
    """Send the batched texts as one [SMS-REPLY] digest when the oldest is WINDOW old (or force / MAX_ITEMS). -> texts sent."""
    emit = emit or _emit
    now = now or datetime.now(timezone.utc)
    try:
        with desk_state.edit(path(), {"items": []}) as doc:
            items = list(doc.get("items") or [])
            if not items:
                return 0
            try:
                oldest = min(datetime.fromisoformat(i["at"]) for i in items)
            except (KeyError, ValueError):
                oldest = now - WINDOW
            if not (force or len(items) >= MAX_ITEMS or now - oldest >= WINDOW):
                return 0
            unique: list[dict] = []
            for i in items:
                if not any(u.get("subject") == i.get("subject") and u.get("body") == i.get("body") for u in unique):
                    unique.append(i)
            items = unique
            lines = [f"{len(items)} text repl{'y' if len(items) == 1 else 'ies'} with nothing urgent (no question, number, call request "
                     "or stop). Each is below.\n"]
            for i in items:
                lines += [f"--- {i.get('subject', '')} ---", str(i.get("body") or "").rstrip(), ""]
            stamp = now.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
            emit(f"digest: {len(items)} text{'s' if len(items) != 1 else ''} ({stamp})", "\n".join(lines))
            doc["items"] = []                                         # cleared only after the send call returned
            return len(items)
    except Exception:                                                 # noqa: BLE001 - kept for the next flush
        LOGGER.warning("sms reply digest: flush failed (kept for the next try)")
        return 0
