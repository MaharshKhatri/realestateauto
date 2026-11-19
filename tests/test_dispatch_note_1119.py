"""scripts/dispatch_note.py notices a note run that GitHub replaced in the concurrency group (2026-11-19, note12)."""
from __future__ import annotations

from scripts import dispatch_note as dn


def run(i, status, conclusion="", title="Deal desk (note)"):
    return {"databaseId": i, "status": status, "conclusion": conclusion, "displayTitle": title}


def test_a_cancelled_note_run_is_reported_so_it_can_be_dispatched_again():
    known = {1, 2}
    runs = [run(5, "in_progress", title="Deal desk (run)"), run(4, "completed", "cancelled"), run(2, "completed", "success")]
    assert dn.note_outcome(runs, known) == "cancelled"


def test_a_running_or_finished_note_run_is_fine_and_an_invisible_one_is_unknown():
    known = {1}
    assert dn.note_outcome([run(3, "pending")], known) == "running"
    assert dn.note_outcome([run(3, "completed", "success")], known) == "running"
    assert dn.note_outcome([run(3, "completed", "failure")], known) == "running"
    assert dn.note_outcome([run(9, "in_progress", title="Deal desk (run)")], known) == "unknown"
    assert dn.note_outcome([run(1, "completed", "cancelled")], known) == "unknown"        # an older run


def test_a_replaced_note_followed_by_a_new_one_counts_as_running():
    runs = [run(7, "pending"), run(6, "completed", "cancelled")]
    assert dn.note_outcome(runs, {1}) == "running"
