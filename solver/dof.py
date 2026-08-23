#!/usr/bin/env python3
"""Prototype: a "degrees of freedom" score for a solved scenario.

The idea: `solve_lines()`'s OPTIMAL/FEASIBLE status describes the objective
value it found, not a single canonical lineup - many different assignments
can tie for that same best score. Counting the raw number of tied-optimal
solutions is a bad metric though (it blows up combinatorially with any
cluster of interchangeable players), so instead this measures, per position,
how many *other* available players could be swapped in without dropping the
objective below its current best - a count that scales linearly rather than
factorially, and means the same thing across roster sizes.

For each position with at least one filled slot in the baseline solve:
  - every OTHER available, non-linked, not-differently-overridden, not-
    unwilling-for-this-position candidate is tried by temporarily forcing
    their `position_override` to that position (reusing the existing
    override-forces-assignment solver behavior) and re-solving
  - a candidate "counts" if the re-solve still ties the baseline's
    (total_assigned, primary/secondary score) - the same two terms that
    dominate solve_lines()'s real objective (W1, W2 >> W3), so this ignores
    only the lowest-priority experience-balance tiebreaker
  - the position's flexibility score is that count, MINUS however many
    players already hold that position in the baseline (they trivially tie
    it by definition) - i.e. "how many *extra* options exist beyond who's
    already there"

The total score is the sum of per-position flexibility across every filled
position; `score / total_filled_slots` gives a per-slot average that's
comparable across differently-sized rosters/line configurations.

This is a prototype exploring the idea, not wired into the Studio UI/API -
run it directly against a roster CSV to see how it performs on real data:

    python dof.py --roster rosters/sample_roster.csv --forwards 3 --defense 3
"""

from __future__ import annotations

import argparse
import threading
import time
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import asdict, dataclass, replace
from typing import Dict, List, Optional, Tuple

import solver
from schemas import DEFAULT_OBJECTIVES, ObjectiveSetting, SolveResponse

# Phase 1 cancellation: an in-process registry mapping a client-supplied job
# id to the Event that stops it. Deliberately simple (no external store) -
# this app runs as a single persistent process (see studio/app.py), where a
# plain in-memory dict is sufficient. It would NOT survive a move to a
# multi-instance/serverless deployment, where the cancelling request has no
# guarantee of reaching the same process that's running the original job -
# that would need shared external state (e.g. Redis) instead.
_jobs_lock = threading.Lock()
_jobs: Dict[str, threading.Event] = {}

# Same in-process-only caveat as _jobs above, and deliberately a separate
# dict/lock from it: this tracks progress for a job_id, an independent
# concern from cancellation - keeping them apart means a bug in one can't
# corrupt the other's state.
_progress_lock = threading.Lock()
_progress: Dict[str, dict] = {}


def register_job(job_id: str) -> threading.Event:
    event = threading.Event()
    with _jobs_lock:
        _jobs[job_id] = event
    return event


def cancel_job(job_id: str) -> bool:
    with _jobs_lock:
        event = _jobs.get(job_id)
    if event is None:
        return False  # already finished, or never existed - fine either way
    event.set()
    return True


def unregister_job(job_id: str) -> None:
    with _jobs_lock:
        _jobs.pop(job_id, None)
    with _progress_lock:
        _progress.pop(job_id, None)


def get_progress(job_id: str) -> Optional[dict]:
    """A JSON-ready snapshot for a running job - completed/total re-solve
    counts plus a live by_position/total_extra_options/total_filled_slots/
    score_per_slot breakdown, the same shape compute_degrees_of_freedom()'s
    final result uses, just computed from whichever candidates have
    resolved so far rather than all of them. None if job_id is unknown -
    never registered, already finished, or cancelled and cleaned up. total
    is the size of the work list, fixed once known (before any re-solving
    starts), not an estimate."""
    with _progress_lock:
        return _progress.get(job_id)


def _set_progress(
    job_id: str,
    completed: int,
    total: int,
    by_position: List[PositionFlexibility],
    total_extra_options: int,
    total_filled_slots: int,
) -> None:
    with _progress_lock:
        _progress[job_id] = {
            "completed": completed,
            "total": total,
            "by_position": [asdict(pf) for pf in by_position],
            "total_extra_options": total_extra_options,
            "total_filled_slots": total_filled_slots,
            "score_per_slot": (total_extra_options / total_filled_slots) if total_filled_slots else 0.0,
        }


@dataclass
class PositionFlexibility:
    position: str
    slots_filled: int
    extra_options: int
    candidates_checked: int


@dataclass
class DegreesOfFreedomResult:
    baseline: SolveResponse
    by_position: List[PositionFlexibility]
    total_extra_options: int
    total_filled_slots: int
    score_per_slot: float
    objectives: List[ObjectiveSetting]


# Same canonical order used throughout the app (forward line slots LW/C/RW,
# then defense pair slots LD/RD) - not alphabetical, so a position-breakdown
# UI can lay these out matching the line/pair cards it's describing.
_POSITION_ORDER = ("LW", "C", "RW", "LD", "RD")


def _aggregate_by_position(
    outcomes: Dict[Tuple[str, str], bool],
    holders_by_position: Dict[str, List[str]],
) -> Tuple[List[PositionFlexibility], int, int]:
    """Shared by the final result and every live progress snapshot along the
    way - same computation, just fed a partial vs. a complete `outcomes`."""
    by_position: List[PositionFlexibility] = []
    total_extra = 0
    total_slots = 0
    for position, holder_ids in sorted(holders_by_position.items(), key=lambda kv: _POSITION_ORDER.index(kv[0])):
        checked = [cid for (pos, cid) in outcomes if pos == position]
        extra = sum(1 for cid in checked if outcomes[(position, cid)])
        by_position.append(
            PositionFlexibility(
                position=position,
                slots_filled=len(holder_ids),
                extra_options=extra,
                candidates_checked=len(checked),
            )
        )
        total_extra += extra
        total_slots += len(holder_ids)
    return by_position, total_extra, total_slots


def _balance_metric(resp: SolveResponse) -> int:
    """Reconstructs solve_lines()'s sum(dev_vars) from the response alone -
    exact, not an approximation, because at optimum each dev var equals
    |F * line_exp - total_exp| (the >= constraints pin it there under
    maximization with a negative weight)."""
    lines = resp.forward_lines
    F = len(lines)
    if F == 0:
        return 0
    total = sum(fl.exp_sum for fl in lines)
    return sum(abs(F * fl.exp_sum - total) for fl in lines)


_METRIC_FNS = {
    "assigned": lambda resp: resp.summary.total_assigned,
    "preference": lambda resp: 2 * resp.summary.total_primary + resp.summary.total_secondary,
    "balance": lambda resp: -_balance_metric(resp),
}


def _active_objective_keys(objectives: List[ObjectiveSetting]) -> List[str]:
    """Enabled objectives, highest priority first - order mirrors what
    solve_lines() actually weighted (see solver.py's rank-derived
    magnitudes)."""
    return [o.key for o in objectives if o.enabled]


def _objective_key(resp: SolveResponse, active_keys: List[str]) -> Tuple[int, ...]:
    # Mirrors solve_lines()'s real weighted objective under whatever
    # priority order was actually active - but deliberately omits the
    # *lowest*-priority active term, on purpose. That term is this solve's
    # tiebreaker, orders of magnitude below the ones above it, so treating
    # two solves as "equally good" even if it differs slightly is the right
    # call for a flexibility metric, not an approximation error. With only
    # one active objective there's nothing above it to prioritize over, so
    # nothing is dropped.
    compare_keys = active_keys[:-1] if len(active_keys) > 1 else active_keys
    return tuple(_METRIC_FNS[k](resp) for k in compare_keys)


def _filled_positions(resp: SolveResponse) -> Dict[str, List[str]]:
    """position -> ids of players currently holding it in the baseline."""
    holders: Dict[str, List[str]] = defaultdict(list)
    for fl in resp.forward_lines:
        for a in fl.slots:
            holders[a.position].append(a.player_id)
    for dp in resp.defense_pairs:
        for a in dp.slots:
            holders[a.position].append(a.player_id)
    return holders


def _assignment_map(resp: SolveResponse) -> Dict[str, str]:
    """player_id -> slot_name, for seeding solver.solve_lines()'s hint - a
    substitution check's trial roster differs from the baseline by exactly
    one player at one position, so the baseline's own assignment is an
    almost-exact starting point rather than an unrelated guess."""
    assignment: Dict[str, str] = {}
    for fl in resp.forward_lines:
        for a in fl.slots:
            assignment[a.player_id] = a.slot
    for dp in resp.defense_pairs:
        for a in dp.slots:
            assignment[a.player_id] = a.slot
    return assignment


def _check_candidate(
    players: List[solver.Player],
    candidate_id: str,
    position: str,
    num_forwards_requested: int,
    num_defense_requested: int,
    time_limit: int,
    baseline_key: Tuple[int, ...],
    active_keys: List[str],
    allow_oop: bool = True,
    allow_unwilling: bool = False,
    objectives: Optional[List[ObjectiveSetting]] = None,
    cancel_event: Optional[threading.Event] = None,
    hint: Optional[Dict[str, str]] = None,
    num_search_workers: int = 8,
) -> bool:
    # ThreadPoolExecutor.submit() doesn't block, so by the time a cancel
    # signal can arrive, every candidate for this batch has typically
    # already been *submitted* (queued) regardless - checking only in the
    # submission loop wouldn't actually stop anything for a realistic batch
    # size. Checking here, at the start of each worker's task, is what
    # actually skips still-queued (not yet started) work once cancelled.
    if cancel_event is not None and cancel_event.is_set():
        return False
    trial_players = [
        replace(p, position_override=position) if p.id == candidate_id else p for p in players
    ]
    # allow_oop=False forbidding an untagged position, or allow_unwilling=False
    # forbidding an unwilling one, both take precedence over position_override
    # in solver.py, so forcing a candidate into either kind of position here
    # will itself go NO_SOLUTION when the corresponding gate is closed -
    # correctly excluding them as a substitution option with no special-casing.
    resp = solver.solve_lines(
        trial_players, num_forwards_requested, num_defense_requested, time_limit,
        allow_oop=allow_oop, allow_unwilling=allow_unwilling, objectives=objectives, hint=hint,
        num_search_workers=num_search_workers,
    )
    if resp.status == "NO_SOLUTION":
        return False
    return _objective_key(resp, active_keys) == baseline_key


def compute_degrees_of_freedom(
    players: List[solver.Player],
    num_forwards_requested: int,
    num_defense_requested: int,
    time_limit: int = 5,
    allow_oop: bool = True,
    allow_unwilling: bool = False,
    objectives: Optional[List[ObjectiveSetting]] = None,
    # 2, not a higher number: a curl-based sweep against the deployed Render
    # free tier (single shared vCPU) found no completion-time benefit past
    # 1-2 workers, and a separate finding - many CPU-bound solve threads all
    # contending for the GIL starves the whole process, including unrelated
    # concurrent requests like /degrees-of-freedom/status polls - makes a
    # high default actively harmful, not just unhelpful. Override via the
    # API's max_workers field for further experimentation.
    max_workers: int = 2,
    cancel_event: Optional[threading.Event] = None,
    job_id: Optional[str] = None,
    # Temporary experimental knob (see solver.py's solve_lines) - not
    # exposed anywhere permanent yet, just for measuring whether OR-Tools'
    # own internal search-worker portfolio (independent of max_workers
    # above, which is dof.py's *external* thread count) matters on a
    # single-vCPU host.
    num_search_workers: int = 8,
    # TEMPORARY experimental toggle - see baseline_hint's comment below.
    use_hint: bool = True,
) -> DegreesOfFreedomResult | None:
    if cancel_event is not None and cancel_event.is_set():
        return None

    objectives = list(objectives) if objectives else list(DEFAULT_OBJECTIVES)
    baseline = solver.solve_lines(
        players, num_forwards_requested, num_defense_requested, time_limit,
        allow_oop=allow_oop, allow_unwilling=allow_unwilling, objectives=objectives,
        num_search_workers=num_search_workers,
    )
    if baseline.status == "NO_SOLUTION":
        return None
    if cancel_event is not None and cancel_event.is_set():
        return None

    active_keys = _active_objective_keys(baseline.objectives)
    baseline_key = _objective_key(baseline, active_keys)
    holders_by_position = _filled_positions(baseline)
    # Every candidate check's trial roster is the baseline with exactly one
    # player's position_override changed - seeding the baseline's own
    # assignment as a hint (see solver.py) gives CP-SAT an almost-exact
    # starting point instead of searching cold each time. use_hint is a
    # TEMPORARY experimental toggle for A/B measurement - local testing
    # showed ~1.8% improvement, but num_search_workers just proved local
    # (multi-core) measurements can hide effects that only show up under
    # Render's real single-vCPU contention, so this needs a real answer
    # from there before deciding whether hints are worth keeping at all.
    baseline_hint = _assignment_map(baseline) if use_hint else None

    # Work items: (position, candidate_id) pairs worth actually re-solving for.
    work: List[Tuple[str, str]] = []
    for position, holder_ids in holders_by_position.items():
        holder_set = set(holder_ids)
        for p in players:
            if p.id in holder_set:
                continue  # trivially ties the baseline by definition - counted separately below
            if p.available != 1:
                continue
            if position in p.unwilling and not allow_unwilling:
                continue  # gate closed - this would fail solver.py's hard constraint anyway
            if p.position_override and p.position_override != position:
                continue  # already pinned elsewhere by the scenario itself
            if p.link:
                continue  # linked pairs need their own substitution logic - out of scope for v1
            work.append((position, p.id))

    if job_id is not None:
        # All-zero snapshot up front, before any candidate has resolved -
        # gives a poller the full by_position shape (every position present,
        # 0/0) from its very first tick instead of having to handle a
        # missing/partial shape for the first second or so.
        initial_by_position, initial_extra, initial_slots = _aggregate_by_position({}, holders_by_position)
        _set_progress(job_id, 0, len(work), initial_by_position, initial_extra, initial_slots)

    # submit() doesn't block, so by the time a cancel signal can realistically
    # arrive, every item here has typically already been queued - the actual
    # stopping power is _check_candidate() bailing at the top of its own task
    # once it (eventually) runs, not this loop. This loop's own check is a
    # cheap extra for the rare huge-batch case where submission itself takes
    # a while. Neither of these interrupts a solve already *in progress*
    # (that would need cooperative stopping inside solver.py; see phase 2).
    outcomes: Dict[Tuple[str, str], bool] = {}
    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        futures = {}
        for position, candidate_id in work:
            if cancel_event is not None and cancel_event.is_set():
                break
            futures[
                pool.submit(
                    _check_candidate, players, candidate_id, position,
                    num_forwards_requested, num_defense_requested, time_limit, baseline_key, active_keys,
                    allow_oop=allow_oop, allow_unwilling=allow_unwilling, objectives=objectives, cancel_event=cancel_event,
                    hint=baseline_hint, num_search_workers=num_search_workers,
                )
            ] = (position, candidate_id)
        completed = 0
        for future in as_completed(futures):
            outcomes[futures[future]] = future.result()
            completed += 1
            if job_id is not None:
                # Cheap even at realistic work-list sizes (a handful of
                # positions, at most a couple hundred candidates) - no need
                # to throttle this to every Nth completion.
                live_by_position, live_extra, live_slots = _aggregate_by_position(outcomes, holders_by_position)
                _set_progress(job_id, completed, len(work), live_by_position, live_extra, live_slots)

    by_position, total_extra, total_slots = _aggregate_by_position(outcomes, holders_by_position)

    return DegreesOfFreedomResult(
        baseline=baseline,
        by_position=by_position,
        total_extra_options=total_extra,
        total_filled_slots=total_slots,
        score_per_slot=(total_extra / total_slots) if total_slots else 0.0,
        objectives=baseline.objectives,
    )


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--roster", required=True, help="Path to a roster CSV")
    ap.add_argument("--forwards", type=int, default=3)
    ap.add_argument("--defense", type=int, default=3)
    ap.add_argument("--time-limit", type=int, default=5, help="Per-solve CP-SAT time limit, in seconds")
    ap.add_argument("--no-allow-oop", dest="allow_oop", action="store_false", default=True)
    ap.add_argument("--allow-unwilling", dest="allow_unwilling", action="store_true", default=False)
    args = ap.parse_args()

    players = solver.read_roster(args.roster)
    started = time.monotonic()
    result = compute_degrees_of_freedom(
        players, args.forwards, args.defense, args.time_limit,
        allow_oop=args.allow_oop, allow_unwilling=args.allow_unwilling,
    )
    elapsed = time.monotonic() - started

    if result is None:
        print("Baseline solve was infeasible (NO_SOLUTION) - nothing to score.")
        return

    print(f"Baseline: {result.baseline.status}, {result.total_filled_slots} slots filled ({elapsed:.1f}s total)")
    print(f"Degrees of freedom: {result.total_extra_options} extra options "
          f"({result.score_per_slot:.2f} per filled slot)\n")
    for pf in result.by_position:
        print(
            f"  {pf.position:>2}: {pf.slots_filled} slot(s) filled, "
            f"{pf.extra_options}/{pf.candidates_checked} other candidates could also fill it "
            f"without dropping the objective"
        )


if __name__ == "__main__":
    main()
