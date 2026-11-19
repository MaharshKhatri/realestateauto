"""The repository is public. Nothing tracked may carry a live deal: a buyer fee ladder, a deal's maximum-offer / walk-away /
seller-floor numbers, a street address the desk has worked, or the name of a person on one of those deals (2026-11-18: a
ladder with exact prices had been committed; 2026-11-19: the overnight audit found the same prices and streets in code
comments and test fixtures).

Scope: docs/*.md and CLAUDE.md (ladder, offer figures and the deny-lists); every tracked text file in engine/, scripts/, agents/,
core/, config/, web/, swarm/, db/, site/ and .claude/ (ladder and offer-figure patterns); and all of those plus tests/ (the
deny-lists). The street /
name / figure deny-lists are stored as SHA-256 prefixes of the normalised "number street-word" pair, so this file does not
republish what it guards, and it needs no allowlist: it holds only hashes and invented examples.

Adding a deal to the deny-list once it has been worked:
``python -c "from tests.test_pii_and_spread_guard import h; print(h('12 example'))"`` (lower-case, the house number and the
first street word, no direction; a range as "12-14 example" and its first number), then paste the prefix into STREET_HASHES.
A person: ``h('first last')`` into NAME_HASHES. A price: ``h('400000')`` (digits only) into FIGURE_HASHES. Use invented
streets and numbers ("12 Example St", $400,000) in every comment, docstring and fixture."""
from __future__ import annotations

import hashlib
import re
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
MONEY = re.compile(r"\$\d{3},\d{3}")
MONEY_ANY = re.compile(r"\$\d{1,3}(?:,\d{3})+")
BARE_FEE = re.compile(r"(?<![\w.,])\d{1,3}(?:,\d{3})+(?![\w]|,\d)|(?<![\w.,])\d{4,6}(?![\w]|,\d)")
LADDER_WORDS = re.compile(r"(?i)\b(?:locked|default|stretch|tier|ladder|early[- ]bird)\b")
PARTNER_LADDER = re.compile(r"(?i)\blocked\b.*\b(?:default|stretch)\b|\b(?:default|stretch)\b.*\blocked\b")
OFFER_WORDS = re.compile(r"(?i)\b(?:max(?:imum)?(?: seller)? offer|walk-?away|seller(?:'s)? floor|seller_floor|our ceiling|"
                         r"my ceiling|max seller offer)\b[^.\n]{0,40}?(?:" + MONEY.pattern + r"|\b\d{6}\b)")

CODE_DIRS = ("engine", "scripts", "agents", "core", "config", "web", "swarm", "db", "site", ".claude", "tests")
TEXT_SUFFIXES = {".py", ".yaml", ".yml", ".md", ".html", ".js", ".css", ".txt", ".csv", ".toml", ".cfg", ".command", ".sh",
                 ".bat", ".json"}

# SHA-256 prefixes ("njw-guard:" + key) of the live deals' "number first-street-word" keys, the people on them and their exact
# prices (derived from the streets the desk worked and the overnight audit, 2026-11-19).
STREET_HASHES = {
    "fad7c06d8a83c6bb", "942ef16e3b2dddd5", "7263df5b8b70f3da", "b572d1b33e1bdac4", "7373012d8bac865a", "4584a37b5b2113a1",
    "c094e556e583bbca", "1d752e6c8b8c4da9", "f407589bfc1dffff", "b8bb4f09de275a3e", "077422f796b1290c", "83f51e74453861d3",
    "3d8ae7c5f02111f8", "313df5e1f8323500", "e93d300df75a779d", "4af741c615102f2b", "05b7ab6ce51c4014", "17e4aece7c5ecf82",
    "dfab2998155517eb", "6dd243fde7dc83bf", "12ff3169f3ddd5ab", "42a311806965e6ca", "127532cdbd1b2426", "6d2142d2b8e22fe0",
    "14d21e10d355d59c", "ff01382afa298dca", "9d357668fae41f3a", "4bee15a8a3f6ab82", "4f24e58cd226980a", "523c225a386d8df0",
    "4d2bca2315ee35ea", "b3b1ef38b508a47d", "494145120a720010", "006160e4317ac2ae", "60a6a359f6224999", "fda52f6d96f825d5",
    "bd5bedb00b4b2431", "d0fb0777e09c6028", "897edbbbbae6824e", "c8bc3cd1afd2da55", "8479c25a731510ff", "b5c0a815ea195fd6",
    "eeb444d27d88d53c", "8ba9a88ea303b7c6", "4653f0aa10fa9a8f", "91cdb2e2f7fb763e", "3c2ac8e5b63bc0f0", "5bed9e65916fb65f",
    "c0e1c414670d4485", "764bb24390efb905", "4764c60d63d66c3d", "7b5e323f423854ee", "f2f1c555e35c9b02", "91ad8858fc52f662",
    "1fc5d5d49dc31a49", "f066acf9bfb84f43", "7bbc3e169323ad9f", "b28b13d30c0cf861", "6c65d89e53426824", "053d740a5fc14981",
    "75dd408fb7ee2082", "bb284caac2a8f134", "a92f823bd1e485e4", "a40e9d72ad4dd2fb", "5b8977063f718872", "fca8eb35e1cdf5de",
    "2b093dd8f045d752", "3407ce82dc4a61c8", "ad470883a161dcd0", "3ea461613ee9e7ec", "2e51b0e869be25e3", "2de59ca6f8c317eb",
    "42f3324f61479b1d",
}
NAME_HASHES = {"a283c5b640fcf785", "4c5801eade434ea1", "6cd955b9ec9f11fa", "7dcf6b6c0f5d9ee2", "fe516fd65a10c58f"}
FIGURE_HASHES = {"2edbb3bc59d1e3b3", "1c22a3e4ae02cf7c", "912a1e3f0f2ea8f4", "3ab2ef2da49a0fb4", "168e3d79e5041554",
                 "f137a90e22e65e59", "1f1ebf8f90ad4b8a", "e1d11346f29fe10f", "690151634bf4d987", "b57b043d32f44b9c",
                 "0c3accdb3d10b89e", "2c177863e289e0c2"}

_TOKEN = re.compile(r"[0-9]+[A-Za-z]+|[0-9]+(?:-[0-9]+)?|[A-Za-z][A-Za-z']*")
_DIRECTION = {"n", "s", "e", "w", "ne", "nw", "se", "sw"}
_FIGURE = re.compile(r"(?<![\w.])\$?\d{1,3}(?:[,_]\d{3})+(?![\w])|(?<![\w.,_])\$?\d{5,8}(?![\w,_])")


_HINT = ("(the matches are not printed: this log is public. Locally: python -c \"from tests.test_pii_and_spread_guard import *; "
         "t = open('<file>', encoding='utf-8').read(); print(live_streets_in(t), live_names_in(t), live_figures_in(t))\")")


def h(key: str) -> str:
    return hashlib.sha256(("njw-guard:" + key).encode()).hexdigest()[:16]


def _tracked(*pathspecs: str) -> list[tuple[str, str]]:
    files = subprocess.run(["git", "ls-files", *pathspecs], cwd=ROOT, capture_output=True, text=True).stdout.splitlines()
    out = []
    for f in files:
        p = ROOT / f
        if p.suffix.lower() not in TEXT_SUFFIXES or not p.exists() or "fixtures/" in f:
            continue
        out.append((f, p.read_text(encoding="utf-8", errors="ignore")))
    return out


def _tracked_docs() -> list[tuple[str, str]]:
    files = subprocess.run(["git", "ls-files", "docs/*.md", "CLAUDE.md"], cwd=ROOT, capture_output=True,
                           text=True).stdout.split()
    return [(f, (ROOT / f).read_text(encoding="utf-8", errors="ignore")) for f in files if (ROOT / f).exists()]


def _tracked_code() -> list[tuple[str, str]]:
    return _tracked(*CODE_DIRS)


def _tracked_non_test_code() -> list[tuple[str, str]]:
    """The pattern rules (ladder / maximum offer) read production code and config; test fixtures legitimately carry invented
    prices on "tier" and "default" lines, and the figure deny-list below covers the real ones there."""
    return [(n, t) for n, t in _tracked_code() if not n.startswith("tests/")]


def street_keys(text: str):
    """Every normalised "<number> <street word>" (and "<number> <w1> <w2>") pair in `text`, with comment markers and line
    wraps between the words ignored. Yields (key, the pair as written)."""
    words = _TOKEN.findall(text)
    for i, tok in enumerate(words):
        if not tok[0].isdigit() or (tok.isdigit() and len(tok) > 5):
            continue
        nums = [tok] + ([tok.split("-")[0]] if "-" in tok else [])
        j = i + 1
        if j < len(words) and words[j].lower() in _DIRECTION:
            j += 1
        if j >= len(words):
            continue
        w1 = words[j].lower()
        w2 = words[j + 1].lower() if j + 1 < len(words) else ""
        for n in nums:
            yield f"{n} {w1}", f"{tok} {words[j]}"
            if w2:
                yield f"{n} {w1} {w2}", f"{tok} {words[j]} {words[j + 1]}"


def name_keys(text: str):
    words = [w.lower() for w in re.findall(r"[A-Za-z]+", text)]
    for a, b in zip(words, words[1:]):
        yield f"{a} {b}"
    yield from words


def live_streets_in(text: str, hashes: set[str] = STREET_HASHES) -> list[str]:
    return sorted({shown for key, shown in street_keys(text) if h(key) in hashes})


def live_names_in(text: str, hashes: set[str] = NAME_HASHES) -> list[str]:
    return sorted({k for k in name_keys(text) if h(k) in hashes})


def live_figures_in(text: str, hashes: set[str] = FIGURE_HASHES) -> list[str]:
    return sorted({m.group(0) for m in _FIGURE.finditer(text) if h(re.sub(r"[^0-9]", "", m.group(0))) in hashes})


def ladder_line(line: str) -> bool:
    """Two or more exact buyer prices on a locked / default / stretch / tier line, or two exact fee amounts on a line that
    names both a locked and a default / stretch fee."""
    if LADDER_WORDS.search(line) and len(set(MONEY.findall(line))) >= 2:
        return True
    return bool(PARTNER_LADDER.search(line)) and len(set(BARE_FEE.findall(line)) | set(MONEY_ANY.findall(line))) >= 2


def _locations(files, finder) -> list[str]:
    bad = []
    for name, text in files:
        for n, line in enumerate(text.splitlines(), 1):
            if finder(line):
                bad.append(f"{name}:{n}: {line.strip()[:110]}")
    return bad


# -- the docs and CLAUDE.md --------------------------------------------------------------------------------------------
def test_no_fee_ladder_with_exact_prices_in_a_tracked_doc():
    bad = _locations(_tracked_docs(), lambda line: bool(LADDER_WORDS.search(line)) and len(set(MONEY.findall(line))) >= 2)
    assert not bad, "a buyer price ladder is in a public file:\n" + "\n".join(bad)


def test_no_maximum_offer_or_seller_floor_figure_in_a_tracked_doc():
    bad = _locations(_tracked_docs(), lambda line: bool(OFFER_WORDS.search(line)))
    assert not bad, "a maximum-offer / floor number is in a public file:\n" + "\n".join(bad)


def test_no_live_deal_street_person_or_price_in_a_tracked_doc():
    bad = []
    for name, text in _tracked_docs():
        found = live_streets_in(text) + live_names_in(text) + live_figures_in(text)
        if found:
            bad.append(f"{name}: {len(found)} live-deal item(s)")
    assert not bad, (_HINT + "\n" if bad else "") + "a live deal is named in a public doc (use '12 Example St', $400,000):\n" + "\n".join(bad)


# -- code, config, scripts and tests -----------------------------------------------------------------------------------
def test_no_fee_ladder_or_maximum_offer_figure_in_production_code_or_config():
    bad = _locations(_tracked_non_test_code(), lambda line: ladder_line(line) or bool(OFFER_WORDS.search(line)))
    assert not bad, "a buyer price ladder or a maximum-offer / floor number is in a public file:\n" + "\n".join(bad)


def test_no_live_deal_street_in_tracked_code_config_or_tests():
    bad = []
    for name, text in _tracked_code():
        found = live_streets_in(text)
        if found:
            bad.append(f"{name}: {len(found)} item(s)")
    assert not bad, (_HINT + "\n" if bad else "") + "a street the desk has worked is in a public file (use '12 Example St'):\n" + "\n".join(bad)


def test_no_person_on_a_live_deal_and_no_live_price_in_tracked_code_config_or_tests():
    bad = []
    for name, text in _tracked_code():
        found = live_names_in(text) + live_figures_in(text)
        if found:
            bad.append(f"{name}: {len(found)} item(s)")
    assert not bad, (_HINT + "\n" if bad else "") + "a live deal's person or price is in a public file (use invented ones):\n" + "\n".join(bad)


# -- the guard itself (invented examples only) ---------------------------------------------------------------------------
def test_the_guard_catches_what_it_is_for():
    assert LADDER_WORDS.search("locked $480,000, default $490,000") and len(set(MONEY.findall("locked $480,000, default $490,000"))) == 2
    assert ladder_line("locked $480,000, default $490,000")
    assert ladder_line("a locked $480,000 partner and a default $490,000 buyer")
    assert ladder_line('{"default": 20000, "locked": {"<e-mail>": 10000}}')
    assert not ladder_line("default fee steps of $5,000 up to the cap")
    assert not ladder_line("locked in at $5,000 earnest money")
    assert OFFER_WORDS.search("Max seller offer $415,000-$425,000")
    assert OFFER_WORDS.search("the seller's floor is $800,000, above anything")
    assert OFFER_WORDS.search('"seller_floor": 800000')
    assert not OFFER_WORDS.search("the walk-away is buyer max minus $10,000")


def test_the_deny_lists_catch_a_street_in_every_shape_it_is_written_in():
    deny = {h("14 example"), h("14 example ave"), h("21 demo")}
    for text in ("on 14 Example Ave: the", "(operator 2026-11-18, 14\n    # Example Ave): wrapped", "14 N Example Ave",
                 '"""x 14 EXAMPLE AVE, Asbury Park"""', "14-16 Example Ave", "# 21\n# Demo Rd",
                 "(operator 2026-11-18, 14\n\n    Example"):
        assert live_streets_in(text, deny), text
    assert not live_streets_in("14 Different Ave, 15 Example Ave, 1 Test St, 100 Main St, 12-14 Elm St, 41 Sample Ave", deny)
    assert not live_streets_in("1,000 examples, 14 days example", deny)
    assert live_names_in("with Pat Example, confirmed", {h("pat example")}) == ["pat example"]
    assert live_names_in("patexamplerealtor@gmail.com", {h("patexamplerealtor")}) == ["patexamplerealtor"]
    assert live_figures_in("took $470,000 and 520000 and 470_000", {h("470000"), h("520000")}) == ["$470,000", "470_000", "520000"]
    assert not live_figures_in("$400,000 and 350,000 and 1,000,000", {h("470000")})
    # the shipped lists are non-empty and use the same hash length the helper prints
    assert STREET_HASHES and NAME_HASHES and FIGURE_HASHES
    assert all(len(x) == len(h("x")) for x in STREET_HASHES | NAME_HASHES | FIGURE_HASHES)


def test_the_shipped_deny_lists_load_and_the_scan_sees_the_tree():
    code = _tracked_code()
    names = {n for n, _ in code}
    assert any(n.startswith("engine/") for n in names) and any(n.startswith("tests/") for n in names)
    assert any(n.startswith("config/") for n in names) and any(n.startswith("scripts/") for n in names)
    assert "tests/test_pii_and_spread_guard.py" in names           # the guard scans itself: it holds only hashes
