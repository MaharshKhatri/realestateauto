#!/usr/bin/env python3
"""The one safe way to change the send queues from another Claude session or a script (Claude 2 / Claude 3 used to rewrite the JSON files directly,
which could lose a hold or a daemon write that landed in between).

Every change here is: take the same `queue` file lock the daemon, `--hold` / `--release` and the sniper use, RE-READ the file inside the lock, change
it, write it atomically (temp file + fsync + rename), release. Nothing is sent and no state file is touched. `--dry-run` prints the change and writes nothing.

    python scripts/queue_ops.py list [--queue deals|partners] [--held] [--state XX]
    python scripts/queue_ops.py show ID
    python scripts/queue_ops.py hold ID [ID ...]            |  release ID [ID ...]      (same verification output as national_autopilot.py --hold / --release)
    python scripts/queue_ops.py set ID FIELD VALUE [--json]  (VALUE is text; with --json it is parsed: true, 3, ["a"], null)
    python scripts/queue_ops.py append FILE.json [--queue deals|partners]   (a JSON list of items, or {"items": [...]}; an id already present is skipped)
    python scripts/queue_ops.py remove ID [ID ...] [--queue ...]            (deletes the items; use hold when you only want them paused)
    python scripts/queue_ops.py pacing [--apply] [--dry-run] [--json]       (per-mailbox pacing from engine/free_lead_sourcing.py; --apply writes
                                                                              mailbox_holds.json / primary_reserve.json, --dry-run shows what it would)

Fields that decide whether a state may be mailed (`attorney_cleared`) and the do-not-send flags (`held`, `hand_only`) are checked: `attorney_cleared` may only
be set to the boolean true, `hand_only` needs a reason string, and `held` is changed with hold / release (it is derived from the hold list).
"""
from __future__ import annotations

import argparse
import importlib
import json
import sys
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import national_autopilot as na  # noqa: E402

PROTECTED = {"held": "use `hold` / `release` (held is derived from the hold list)",
             "id": "an item's id never changes: remove it and append a new one"}


def _paths(which: str | None) -> list[tuple[str, Path]]:
    both = [("deals", na.QUEUE_PATH), ("partners", na.PARTNER_QUEUE_PATH)]
    return [p for p in both if which in (None, p[0])]


def _read(path: Path) -> dict[str, Any]:
    if path == na.PARTNER_QUEUE_PATH:
        return na.partner_file(path)                              # bare list or object: always an object here
    return na.read_json(path, {}) or {}


def _find(doc: dict[str, Any], ident: str) -> dict[str, Any] | None:
    return next((i for i in doc.get("items") or [] if str(i.get("id")) == ident), None)


def validate_set(field: str, value: Any) -> str | None:
    if field in PROTECTED:
        return f"`{field}` cannot be set here: {PROTECTED[field]}"
    if field == "attorney_cleared" and value is not True and value is not False:
        return "attorney_cleared must be the boolean true or false (use --json)"
    if field == "hand_only" and value not in (None, False, "") and not (isinstance(value, str) and len(value.strip()) >= 8):
        return "hand_only needs a reason of at least 8 characters (it is shown in the audit), or false to clear it"
    return None


def op_set(ident: str, field: str, value: Any, *, dry: bool = False) -> str:
    err = validate_set(field, value)
    if err:
        raise ValueError(err)
    with na.file_lock("queue"):
        for name, path in _paths(None):
            if not path.exists():
                continue
            doc = _read(path)
            item = _find(doc, ident)
            if item is None:
                continue
            old = item.get(field, "<unset>")
            if not dry:
                item[field] = value
                na.atomic_write_json(path, doc)
            return f"{'(dry run) ' if dry else ''}{name}: {ident}.{field}: {old!r} -> {value!r}"
    raise ValueError(f"no queue item with id {ident!r}")


def op_append(items: list[dict[str, Any]], which: str, *, dry: bool = False) -> str:
    name, path = _paths(which)[0]
    bad = [i for i in items if not (isinstance(i, dict) and i.get("id") and i.get("to"))]
    if bad:
        raise ValueError(f"{len(bad)} item(s) lack an id or a recipient (to)")
    with na.file_lock("queue"):
        doc = _read(path)
        present = {str(i.get("id")) for i in doc.get("items") or []}
        add = [i for i in items if str(i["id"]) not in present]
        if add and not dry:
            doc.setdefault("items", []).extend(add)
            na.atomic_write_json(path, doc)
        return f"{'(dry run) ' if dry else ''}{name}: appended {len(add)}, skipped {len(items) - len(add)} already present"


def op_remove(ids: list[str], which: str | None, *, dry: bool = False) -> str:
    out = []
    with na.file_lock("queue"):
        for name, path in _paths(which):
            if not path.exists():
                continue
            doc = _read(path)
            keep = [i for i in doc.get("items") or [] if str(i.get("id")) not in ids]
            gone = len(doc.get("items") or []) - len(keep)
            if gone and not dry:
                doc["items"] = keep
                na.atomic_write_json(path, doc)
            out.append(f"{'(dry run) ' if dry else ''}{name}: removed {gone}")
    return "; ".join(out)


def op_pacing(now: Any, *, apply: bool = False, dry: bool = False) -> dict[str, Any]:
    """Per-mailbox pacing from engine/free_lead_sourcing.py: `pacing_status(now)` always; `apply_pacing(now, dry=True)` with --dry-run (what
    --apply would change, nothing written) and `apply_pacing(now)` with --apply alone. The module is loaded here, not when queue_ops starts,
    so every other subcommand works without it; a failure inside it is a plain error (exit 2) naming only the exception type."""
    try:
        fls = importlib.import_module("engine.free_lead_sourcing")
    except Exception as exc:                                    # noqa: BLE001 - reported as a plain error (exit 2), never a traceback
        raise ValueError(f"pacing needs engine/free_lead_sourcing.py, which could not be loaded ({type(exc).__name__})") from exc
    try:
        rows = [dict(r) for r in (fls.pacing_status(now) or []) if isinstance(r, dict)]
        applied = fls.apply_pacing(now, dry=dry) if (apply or dry) else None
    except (ValueError, TimeoutError, OSError):
        raise                                                   # already plain (e.g. the holds lock timed out): main() prints it
    except Exception as exc:                                    # noqa: BLE001 - a bug there is reported by type, never as a traceback
        raise ValueError(f"pacing failed inside engine/free_lead_sourcing.py ({type(exc).__name__})") from exc
    return {"status": rows, "applied": applied}


def _pacing_cell(value: Any) -> str:
    if value is None:
        return "-"
    if isinstance(value, bool):
        return "yes" if value else "no"
    if isinstance(value, float):
        return f"{value:g}"
    if isinstance(value, (dict, list, tuple)):
        value = json.dumps(value, default=str, separators=(",", ":"))
    text = " ".join(str(value).split())
    return text if len(text) <= 40 else text[:39] + "~"


def pacing_table(rows: list[dict[str, Any]]) -> list[str]:
    """One line per mailbox, the columns in the order pacing_status gives them."""
    if not rows:
        return ["(pacing_status returned no rows)"]
    cols = list(dict.fromkeys(str(k) for r in rows for k in r))
    cells = [[_pacing_cell(r.get(c)) for c in cols] for r in rows]
    widths = [max([len(c)] + [len(row[i]) for row in cells]) for i, c in enumerate(cols)]
    return ["  ".join(c.ljust(w) for c, w in zip(cols, widths)).rstrip()] + ["  ".join(v.ljust(w) for v, w in zip(row, widths)).rstrip() for row in cells]


def op_list(which: str | None, held_only: bool, state: str | None) -> list[str]:
    rows = []
    for name, loader in (("deals", na.load_queue), ("partners", na.load_partner_queue)):
        if which not in (None, name):
            continue
        for it in loader():
            if held_only and not it.get("held"):
                continue
            if state and str(it.get("state") or "").upper() != state.upper():
                continue
            flags = ",".join(f for f, on in (("HELD", it.get("held")), ("HAND-ONLY", it.get("hand_only")), ("ATTY-CLEARED", it.get("attorney_cleared") is True)) if on)
            rows.append(f"{name:<9} {str(it.get('id')):<38} {str(it.get('state') or '-'):<3} {str(it.get('street') or it.get('company') or '')[:30]:<30} {flags}")
    return rows


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    ls = sub.add_parser("list")
    ls.add_argument("--queue", choices=("deals", "partners"))
    ls.add_argument("--held", action="store_true")
    ls.add_argument("--state")
    sh = sub.add_parser("show")
    sh.add_argument("id")
    for name in ("hold", "release"):
        p = sub.add_parser(name)
        p.add_argument("ids", nargs="+")
        p.add_argument("--dry-run", action="store_true")
    st = sub.add_parser("set")
    st.add_argument("id")
    st.add_argument("field")
    st.add_argument("value")
    st.add_argument("--json", action="store_true")
    st.add_argument("--dry-run", action="store_true")
    ap_ = sub.add_parser("append")
    ap_.add_argument("file")
    ap_.add_argument("--queue", choices=("deals", "partners"), default="deals")
    ap_.add_argument("--dry-run", action="store_true")
    rm = sub.add_parser("remove")
    rm.add_argument("ids", nargs="+")
    rm.add_argument("--queue", choices=("deals", "partners"))
    rm.add_argument("--dry-run", action="store_true")
    pc = sub.add_parser("pacing")
    pc.add_argument("--apply", action="store_true", help="apply the pacing plan")
    pc.add_argument("--dry-run", action="store_true", help="show what --apply would change; write nothing")
    pc.add_argument("--json", action="store_true")
    a = ap.parse_args(argv)
    try:
        if a.cmd == "list":
            print("\n".join(op_list(a.queue, a.held, a.state)))
        elif a.cmd == "show":
            for name, loader in (("deals", na.load_queue), ("partners", na.load_partner_queue)):
                for it in loader():
                    if str(it.get("id")) == a.id:
                        print(json.dumps({k: v for k, v in it.items() if k != "body"}, indent=1, default=str))
                        return 0
            print(f"no item {a.id}", file=sys.stderr)
            return 1
        elif a.cmd in ("hold", "release"):
            ns = argparse.Namespace(hold=a.ids if a.cmd == "hold" else None, release=a.ids if a.cmd == "release" else None, dry_run=a.dry_run)
            return na.cmd_hold(ns)
        elif a.cmd == "set":
            value: Any = json.loads(a.value) if a.json else a.value
            print(op_set(a.id, a.field, value, dry=a.dry_run))
        elif a.cmd == "append":
            raw = json.loads(Path(a.file).read_text(encoding="utf-8"))
            print(op_append(raw["items"] if isinstance(raw, dict) else raw, a.queue, dry=a.dry_run))
        elif a.cmd == "remove":
            print(op_remove(a.ids, a.queue, dry=a.dry_run))
        elif a.cmd == "pacing":
            res = op_pacing(na.now_et(), apply=a.apply, dry=a.dry_run)
            if a.json:
                print(json.dumps(res, indent=1, default=str))
            else:
                print("\n".join(pacing_table(res["status"])))
                if res["applied"] is not None:
                    applied = res["applied"]
                    shown = (", ".join(f"{k}={_pacing_cell(v)}" for k, v in applied.items()) if isinstance(applied, dict) else _pacing_cell(applied))
                    print(f"(dry run) would apply: {shown}" if a.dry_run else f"applied: {shown}")
    except (ValueError, TimeoutError, OSError) as exc:
        print(f"queue_ops: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
