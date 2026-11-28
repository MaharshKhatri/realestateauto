#!/usr/bin/env python3
"""Save the Anthropic API key into .env (chmod 600) from a hidden prompt, then prove it works with one real $0.0001 call.

The key is typed at a hidden prompt in YOUR OWN Terminal and never pasted into a chat, a commit or a log (a key that lands in a chat has to be revoked). Everything else in .env is kept.

    .venv/bin/python scripts/set_anthropic_key.py            # prompt, save, verify (Haiku and Sonnet ping), print the budget
    .venv/bin/python scripts/set_anthropic_key.py --verify   # verify the key already in .env, change nothing
    .venv/bin/python scripts/set_anthropic_key.py --enable   # also switch the reply engine to full_autonomous when the check passes
"""
from __future__ import annotations

import argparse
import getpass
import json
import os
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from engine import anthropic_client as ac  # noqa: E402


def write_key(key: str, env: Path) -> None:
    lines = env.read_text(encoding="utf-8").splitlines() if env.exists() else []
    kept = [ln for ln in lines if not re.match(r"\s*(?:export\s+)?ANTHROPIC_API_KEY\s*=", ln)]
    kept.append(f"ANTHROPIC_API_KEY={key}")
    tmp = env.with_suffix(".tmp")
    tmp.write_text("\n".join(kept) + "\n", encoding="utf-8")
    os.chmod(tmp, 0o600)
    os.replace(tmp, env)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--verify", action="store_true")
    ap.add_argument("--enable", action="store_true", help="switch to full_autonomous after a passing check")
    args = ap.parse_args(argv)
    env = ac.env_path()
    if not args.verify:
        key = getpass.getpass("Paste the Anthropic API key (hidden, starts with sk-ant-): ").strip()
        if not key.startswith("sk-ant-") or len(key) < 40:
            print("That does not look like an Anthropic API key (it starts with sk-ant- and is long). Nothing was saved.")
            return 1
        write_key(key, env)
        os.environ["ANTHROPIC_API_KEY"] = key
        print(f"saved to {env} (chmod 600)")
    if not ac.has_key():
        print("no key found in .env or the environment")
        return 1
    try:
        for model in (ac.HAIKU, ac.SONNET):
            print(json.dumps(ac.ping(model)))
    except ac.ApiError as exc:
        print(f"LIVE CHECK FAILED ({exc.status} {exc.kind}): {ac.redact(str(exc))}")
        return 1
    print(json.dumps(ac.budget_report(), indent=1))
    print("The key works from this machine.")
    if args.enable:
        from scripts import mail_hub  # noqa: PLC0415
        return mail_hub.main(["--auto-mode", "full_autonomous"])
    print("Next: .venv/bin/python scripts/mail_hub.py --auto-mode full_autonomous   (verifies again, then turns the Claude negotiator on)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
