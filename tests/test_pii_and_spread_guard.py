"""The repository is public: tracked docs and CLAUDE.md must not carry a buyer fee ladder or a deal's raw maximum-offer /
walk-away / seller-floor numbers (2026-11-18: a ladder with exact prices had been committed and had to be taken out)."""
from __future__ import annotations

import re
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
MONEY = re.compile(r"\$\d{3},\d{3}")
LADDER_WORDS = re.compile(r"(?i)\b(?:locked|default|stretch|tier|ladder|early[- ]bird)\b")
OFFER_WORDS = re.compile(r"(?i)\b(?:max(?:imum)?(?: seller)? offer|walk-?away|seller(?:'s)? floor|our ceiling|my ceiling|"
                         r"max seller offer)\b[^.\n]{0,40}?" + MONEY.pattern)


def _tracked_texts() -> list[tuple[str, str]]:
    files = subprocess.run(["git", "ls-files", "docs/*.md", "CLAUDE.md"], cwd=ROOT, capture_output=True,
                           text=True).stdout.split()
    return [(f, (ROOT / f).read_text(encoding="utf-8", errors="ignore")) for f in files if (ROOT / f).exists()]


def test_no_fee_ladder_with_exact_prices_in_a_tracked_doc():
    bad = []
    for name, text in _tracked_texts():
        for n, line in enumerate(text.splitlines(), 1):
            if LADDER_WORDS.search(line) and len(set(MONEY.findall(line))) >= 2:
                bad.append(f"{name}:{n}: {line.strip()[:110]}")
    assert not bad, "a buyer price ladder is in a public file:\n" + "\n".join(bad)


def test_no_maximum_offer_or_seller_floor_figure_in_a_tracked_doc():
    bad = []
    for name, text in _tracked_texts():
        for n, line in enumerate(text.splitlines(), 1):
            if OFFER_WORDS.search(line):
                bad.append(f"{name}:{n}: {line.strip()[:110]}")
    assert not bad, "a maximum-offer / floor number is in a public file:\n" + "\n".join(bad)


def test_the_guard_catches_what_it_is_for():
    assert LADDER_WORDS.search("locked $485,900, default $495,900") and len(set(MONEY.findall("locked $485,900, default $495,900"))) == 2
    assert OFFER_WORDS.search("Max seller offer $415,000-$425,000")
    assert not OFFER_WORDS.search("the walk-away is buyer max minus $10,000")
