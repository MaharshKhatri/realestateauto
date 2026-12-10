"""deploy/install_units.sh renders the systemd templates (no @WORD@ left) and keeps an EnvironmentFile the installed unit had.

2026-12-09: a printed deploy line copied deploy/systemd/*.service raw into /etc/systemd/system, so systemd refused the units
("bad unit file setting") and the sender and the SMS service did not restart.
"""
from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "deploy" / "install_units.sh"
PLACEHOLDER = re.compile(r"@[A-Z_]+@")


def _run(tmp_path: Path, *args: str) -> subprocess.CompletedProcess:
    env = dict(os.environ, UNITS_SYSTEMD_DIR=str(tmp_path), UNITS_NO_SYSTEMCTL="1",
               UNITS_USER="svcuser", UNITS_BASE="/home/svcuser")
    return subprocess.run(["bash", str(SCRIPT), *args], env=env, capture_output=True, text=True, timeout=60)


def test_every_template_renders_with_no_placeholder(tmp_path):
    out = _run(tmp_path)
    assert out.returncode == 0, out.stderr
    templates = sorted(p.name for p in (ROOT / "deploy" / "systemd").iterdir() if p.suffix in (".service", ".timer"))
    assert templates
    for name in templates:
        text = (tmp_path / name).read_text()
        assert not PLACEHOLDER.search(text), name
    auto = (tmp_path / "wholesale-autopilot.service").read_text()
    assert "User=svcuser" in auto and "/home/svcuser/realestateauto/.venv/bin/python" in auto


def test_an_installed_environment_file_is_kept_in_a_drop_in(tmp_path):
    (tmp_path / "wholesale-autopilot.service").write_text(
        "[Service]\nUser=svcuser\nEnvironmentFile=-/etc/autonomous-acquisitions.env\nExecStart=/bin/true\n")
    (tmp_path / "autonomous-sms.service").write_text(
        "[Service]\nEnvironmentFile=-/etc/autonomous-acquisitions.env\n")
    out = _run(tmp_path, "wholesale-autopilot.service", "autonomous-sms.service")
    assert out.returncode == 0, out.stderr
    drop = tmp_path / "wholesale-autopilot.service.d" / "10-preserved-environment.conf"
    assert drop.read_text().splitlines()[1:] == ["[Service]", "EnvironmentFile=-/etc/autonomous-acquisitions.env"]
    # the SMS template already carries the same line: nothing to keep
    assert not (tmp_path / "autonomous-sms.service.d").exists()


def test_dry_run_changes_nothing(tmp_path):
    (tmp_path / "wholesale-autopilot.service").write_text("[Service]\nEnvironmentFile=/x.env\n")
    out = _run(tmp_path, "--dry-run", "wholesale-autopilot.service")
    assert out.returncode == 0, out.stderr
    assert "would keep" in out.stdout
    assert (tmp_path / "wholesale-autopilot.service").read_text() == "[Service]\nEnvironmentFile=/x.env\n"
    assert not (tmp_path / "wholesale-autopilot.service.d").exists()


def test_a_leftover_placeholder_is_refused(tmp_path, monkeypatch):
    bad = ROOT / "deploy" / "systemd" / "zz-test-bad.service"
    bad.write_text("[Service]\nExecStart=@OTHER@/run\n")
    try:
        out = _run(tmp_path, "zz-test-bad.service")
    finally:
        bad.unlink()
    assert out.returncode == 3
    assert not (tmp_path / "zz-test-bad.service").exists()


_RAW_COPY = re.compile(r"\b(cp|install|rsync|scp|tee)\b[^\n|;&]*deploy/systemd/[\w.@-]+\.(service|timer)[^\n|;&]*(/etc/systemd|/system/)")


def _doc_files():
    files = subprocess.run(["git", "ls-files"], cwd=ROOT, capture_output=True, text=True, check=True).stdout.split()
    for f in files:
        if f.endswith((".md", ".sh", ".txt", ".py")) and not f.startswith("tests/"):
            yield ROOT / f


def test_no_printed_deploy_command_copies_a_raw_template():
    hits = []
    for path in _doc_files():
        try:
            text = path.read_text(errors="ignore")
        except OSError:
            continue
        for line in text.splitlines():
            if _RAW_COPY.search(line) and "sed" not in line:
                hits.append(f"{path.relative_to(ROOT)}: {line.strip()[:120]}")
    assert not hits, hits


def test_the_pattern_catches_the_2026_12_09_command():
    line = ("sudo cp ~/realestateauto/deploy/systemd/wholesale-autopilot.service "
            "~/realestateauto/deploy/systemd/autonomous-sms.service /etc/systemd/system/")
    assert _RAW_COPY.search(line)
    assert not _RAW_COPY.search("bash deploy/install_units.sh --restart wholesale-autopilot.service")
