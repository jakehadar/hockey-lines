import os
import threading
import time

import dof
import solver

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SAMPLE_ROSTER = os.path.join(REPO_ROOT, "rosters", "sample_roster.csv")


def test_job_registry_cancel_is_a_harmless_noop_for_an_unknown_id():
    assert dof.cancel_job("no-such-job") is False


def test_job_registry_register_cancel_unregister_round_trip():
    event = dof.register_job("job-1")
    assert not event.is_set()
    assert dof.cancel_job("job-1") is True
    assert event.is_set()
    dof.unregister_job("job-1")
    # Once unregistered, cancelling the same id again is a no-op, not an
    # error - the job already finished (or never existed) either way.
    assert dof.cancel_job("job-1") is False


def test_compute_degrees_of_freedom_short_circuits_when_already_cancelled():
    players = solver.read_roster(SAMPLE_ROSTER)
    event = threading.Event()
    event.set()
    result = dof.compute_degrees_of_freedom(players, 3, 3, time_limit=5, cancel_event=event)
    assert result is None


def test_compute_degrees_of_freedom_skips_remaining_work_once_cancelled(monkeypatch):
    # ThreadPoolExecutor.submit() doesn't block, so essentially every
    # candidate gets queued well before a cancel signal could realistically
    # arrive - the actual saving comes from _check_candidate() bailing out at
    # the *top* of its own task, before paying for the real (here, slowed
    # down) solve. Patching solver.solve_lines (not _check_candidate itself)
    # preserves that ordering: only tasks that get past their own
    # already-cancelled check pay the artificial delay.
    players = solver.read_roster(SAMPLE_ROSTER)
    event = threading.Event()
    real_solve_lines = solver.solve_lines

    def slow_solve_lines(*args, **kwargs):
        time.sleep(0.05)
        return real_solve_lines(*args, **kwargs)

    monkeypatch.setattr(solver, "solve_lines", slow_solve_lines)

    def cancel_soon():
        time.sleep(0.15)
        event.set()

    threading.Thread(target=cancel_soon, daemon=True).start()
    started = time.monotonic()
    result = dof.compute_degrees_of_freedom(players, 3, 3, time_limit=5, max_workers=2, cancel_event=event)
    elapsed_cancelled = time.monotonic() - started

    started = time.monotonic()
    full_run = dof.compute_degrees_of_freedom(players, 3, 3, time_limit=5, max_workers=2)
    elapsed_full = time.monotonic() - started

    assert result is not None  # the baseline solve itself completes regardless of cancellation
    assert full_run is not None
    assert elapsed_cancelled < elapsed_full


def test_get_progress_is_none_for_an_unknown_job():
    assert dof.get_progress("no-such-job") is None


def test_compute_degrees_of_freedom_reports_progress_while_running(monkeypatch):
    # Same artificial-slowdown trick as the cancellation test above, so the
    # main thread has a real window to observe an intermediate (0 < completed
    # < total) state instead of the job finishing before it can even poll.
    players = solver.read_roster(SAMPLE_ROSTER)
    real_solve_lines = solver.solve_lines

    def slow_solve_lines(*args, **kwargs):
        time.sleep(0.05)
        return real_solve_lines(*args, **kwargs)

    monkeypatch.setattr(solver, "solve_lines", slow_solve_lines)

    result_holder = {}

    def run():
        result_holder["result"] = dof.compute_degrees_of_freedom(
            players, 3, 3, time_limit=5, max_workers=2, job_id="progress-job-1"
        )

    thread = threading.Thread(target=run, daemon=True)
    thread.start()

    seen_midpoint = False
    seen_total = None
    seen_midpoint_snapshot = None
    for _ in range(200):  # ~2s budget total
        progress = dof.get_progress("progress-job-1")
        if progress is not None:
            seen_total = progress["total"]
            if 0 < progress["completed"] < progress["total"]:
                seen_midpoint = True
                seen_midpoint_snapshot = progress
                break
        time.sleep(0.01)
    thread.join(timeout=5)

    assert seen_total is not None and seen_total > 0, "never observed a total - job may have finished too fast"
    assert seen_midpoint, "never observed a partial (0 < completed < total) progress state"
    assert result_holder["result"] is not None

    # The live by_position/total_extra_options/etc snapshot should be a
    # partial but internally consistent aggregate at that same midpoint -
    # every position present, and total_filled_slots already at its final
    # value (fixed from the baseline solve, not something that grows).
    by_position = seen_midpoint_snapshot["by_position"]
    assert {pf["position"] for pf in by_position} == {"LW", "C", "RW", "LD", "RD"}
    assert seen_midpoint_snapshot["total_filled_slots"] == sum(pf["slots_filled"] for pf in by_position)
    assert seen_midpoint_snapshot["total_extra_options"] == sum(pf["extra_options"] for pf in by_position)

    # unregister_job() (called by the API layer around this function, not by
    # compute_degrees_of_freedom itself) is what actually clears progress -
    # confirm it's still there immediately after the function returns, at
    # completed == total.
    final_progress = dof.get_progress("progress-job-1")
    assert final_progress["completed"] == final_progress["total"] == seen_total
    dof.unregister_job("progress-job-1")
    assert dof.get_progress("progress-job-1") is None
