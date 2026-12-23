"""R6 (E89): the last years left after the main one is solved, settled by LP trees side by side (solve(year_trees=s))."""
import numpy as np
import pytest
from conftest import write_instance

from capopt import instance as I
from capopt import solver
from capopt import synthetic as S


def _optimum(path, inst, L):
    """MIP(L) alone, to optimality."""
    from capopt.parallel import solve_parallel
    return solve_parallel(str(path), L, 2, time_limit=60, n_leaves=4, quick_seconds=0.0).objective


@pytest.mark.parametrize("k", [1, 4])
def test_the_trees_never_claim_more_than_the_years_can_do(tmp_path, k):
    path = write_instance(tmp_path, S.tiny(6, 9, 100, 3, True, 0.8, 1.0))
    inst = I.load(str(path))
    years = [L for L in range(inst.min_last_year(), inst.T)][:3]
    best = min(_optimum(path, inst, L) for L in years)
    lp, log = {L: -1e30 for L in years}, []
    solver.settle_last_years(str(path), lp, best - 1e-3 * abs(best), "cumulative", k, 60.0, 2, log)
    assert all(best - 1e-3 * abs(best) <= lp[L] for L in years) and f"{len(years)} of {len(years)} settled" in log[0]
    lp = {L: -1e30 for L in years}
    cut = best + 1e-3 * abs(best)
    solver.settle_last_years(str(path), lp, cut, "cumulative", k, 60.0, 2)
    # the optimum beats this cutoff, so the year it ends in must stay open with a bound at or below it. (Year by year
    # the bounds cannot be checked this way: a schedule found for a later L may end earlier, where idle cash is cheaper.)
    assert min(lp.values()) <= best + 1e-6 * abs(best)


def test_out_of_time_the_years_stay_open_with_their_old_bounds(tmp_path):
    path = write_instance(tmp_path, S.tiny(6, 9, 100, 3, True, 0.8, 1.0))
    inst = I.load(str(path))
    L = inst.min_last_year()
    lp, log = {L: solver.lp_bound(inst, L)}, []
    old = dict(lp)
    solver.settle_last_years(str(path), lp, np.inf, "cumulative", 1, 1e-6, 1, log)
    assert lp == old and "still open" in log[0]


@pytest.mark.parametrize("seed", [3, 5, 8])
@pytest.mark.parametrize("seconds", [1e-6, 10.0])
def test_solve_with_year_trees_matches_brute_force(tmp_path, monkeypatch, seed, seconds):
    """With the LP bounds of the other last years made useless, every one of them has to go through the trees; with no
    time for the trees they all fall through to proofs of their own."""
    raw = S.tiny(6, 9, 100, seed, True, 0.8, 1.0)
    path = write_instance(tmp_path, raw)
    bf, _ = S.brute_force(I.from_dict(raw))
    monkeypatch.setattr(solver, "lp_bound", lambda inst, L: -1e30)
    r = solver.solve(str(path), workers=3, time_limit=120, n_leaves=4, quick_seconds=0.0, lns_workers=1,
                     lns_seconds=2.0, sb_candidates=2, tree_pulse=True, tree_basis=True, year_trees=seconds)
    assert r.proven and r.objective == pytest.approx(bf, rel=1e-9, abs=1e-6)
    assert r.dual_bound <= bf + 1e-6 * abs(bf)
