"""P11 (E84): LNS moves to another schedule when it stalls (solve(lns_restart=seconds))."""
import threading
from types import SimpleNamespace

import numpy as np
import pytest
from conftest import write_instance

from capopt import instance as I
from capopt import parallel as P
from capopt import solver
from capopt import synthetic as S
from capopt.evaluate import evaluate


def _slot(n, value=np.inf, turn=0):
    return SimpleNamespace(value=value), [0] * n, SimpleNamespace(value=turn)


def test_a_turn_is_taken_once_and_gives_the_slot_back():
    second, ring = _slot(3, 5.0), ([0] * 6, SimpleNamespace(value=4))
    assert P._turn(second, ring, 0) and second[2].value == 1
    assert second[0].value == 5.0 and ring[1].value == 0  # LNS works on it now; the other search's ring is gone
    assert not P._turn(second, ring, 0) and second[2].value == 1  # whoever read the old turn comes too late
    assert P._turn(second, None, 1) and second[2].value == 2
    assert second[0].value == np.inf  # free for the next leaf's schedule


def test_the_second_slot_keeps_its_best_and_never_touches_the_incumbent(monkeypatch):
    second = _slot(2)
    monkeypatch.setattr(P, "_W", {"lock": threading.Lock(), "second": second, "best_val": SimpleNamespace(value=1.0)})
    P._offer_second(np.array([3, 4]), 9.0)
    P._offer_second(np.array([5, 6]), 7.0)
    P._offer_second(np.array([7, 8]), 8.0)
    assert second[0].value == 7.0 and second[1] == [5, 6]
    assert P._W["best_val"].value == 1.0


@pytest.mark.parametrize("dives", [0, 4])
@pytest.mark.parametrize("seed", [3, 5])
def test_solve_with_restarts_matches_brute_force(tmp_path, seed, dives):
    raw = S.tiny(6, 9, 100, seed, True, 0.8, 1.0)
    path = write_instance(tmp_path, raw)
    bf, _ = S.brute_force(I.from_dict(raw))
    r = solver.solve(str(path), workers=3, time_limit=60, n_leaves=6, quick_seconds=0.0, lns_workers=2,
                     lns_seconds=3.0, slice_seconds=1.0, lns_cross=4, lns_merge=True, lp_dives=dives, lns_restart=0.05,
                     lns_refill=bool(dives), lns_stay=seed == 5)
    assert r.proven and r.objective == pytest.approx(bf, rel=1e-9, abs=1e-6)


@pytest.mark.parametrize("stay", [False, True, None])
def test_the_schedule_and_the_bound_stay_honest_while_lns_changes_places(instances, tmp_path, stay):
    """A stall every half second on an instance the time limit cuts short: the best schedule is never lost."""
    inst = instances["P100_growth_penalised"]
    r = P.solve_parallel(inst.name, inst.min_last_year(), 4, time_limit=15.0, n_leaves=8, slice_seconds=2.0,
                         lns_workers=2, lns_seconds=15.0, lns_alns=True, lns_cross=4, lns_sub_gap=0.2, lp_dives=4,
                         sb_candidates=2, lns_restart=0.5, lns_refill=stay is False, lns_stay=bool(stay))
    ev = evaluate(inst, r.starts)
    assert ev["feasible"] and ev["objective"] == pytest.approx(r.objective, rel=1e-9)
    assert r.dual_bound <= r.objective + 1e-9 * abs(r.objective)
    assert r.objective <= min(v for _, v in r.trace) + 1e-9 * abs(r.objective)
    assert not any("moved to inf" in line for line in r.log)  # LNS is never sent to an empty slot


def test_joining_happens_once_and_empties_the_ring():
    """P18: the second search leads: one search again, and the crossover starts from its schedules only."""
    second, ring = _slot(3, 5.0), ([0] * 6, SimpleNamespace(value=4))
    P._join(second, ring)
    assert second[2].value == 2 and ring[1].value == 0 and second[0].value == 5.0
    ring[1].value = 3
    P._join(second, ring)  # a worker that was still busy with the old turn
    assert second[2].value == 2 and ring[1].value == 3


@pytest.mark.parametrize("dives", [0, 4])
@pytest.mark.parametrize("seed", [3, 5])
def test_solve_with_two_searches_matches_brute_force(tmp_path, seed, dives):
    raw = S.tiny(6, 9, 100, seed, True, 0.8, 1.0)
    path = write_instance(tmp_path, raw)
    bf, _ = S.brute_force(I.from_dict(raw))
    r = solver.solve(str(path), workers=4, time_limit=60, n_leaves=6, quick_seconds=0.0, lns_workers=3,
                     lns_seconds=3.0, slice_seconds=1.0, lns_cross=4, lns_merge=True, lp_dives=dives, lns_split=2)
    assert r.proven and r.objective == pytest.approx(bf, rel=1e-9, abs=1e-6)


@pytest.mark.parametrize("cross", [0, 4])
def test_the_schedule_and_the_bound_stay_honest_with_two_searches(instances, cross):
    inst = instances["P100_growth_penalised"]
    r = P.solve_parallel(inst.name, inst.min_last_year(), 5, time_limit=15.0, n_leaves=8, slice_seconds=2.0,
                         lns_workers=3, lns_seconds=15.0, lns_alns=True, lns_cross=cross, lns_merge=True, lp_dives=4,
                         sb_candidates=2, lns_split=2, cutoff_after=5.0)
    ev = evaluate(inst, r.starts)
    assert ev["feasible"] and ev["objective"] == pytest.approx(r.objective, rel=1e-9)
    assert r.dual_bound <= r.objective + 1e-9 * abs(r.objective)
    assert r.objective <= min(v for _, v in r.trace) + 1e-9 * abs(r.objective)
    print([line for line in r.log if "lns split" in line])


def test_two_ways_to_run_a_second_search_are_refused_together(instances):
    inst = instances["P100_growth_penalised"]
    with pytest.raises(ValueError, match="lns_split"):
        P.solve_parallel(inst.name, inst.min_last_year(), 4, lns_workers=2, lns_restart=5.0, lns_split=1)
