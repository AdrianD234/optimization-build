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
def test_a_tree_never_claims_more_than_the_year_can_do(tmp_path, k):
    raw = S.tiny(6, 9, 100, 3, True, 0.8, 1.0)
    path = write_instance(tmp_path, raw)
    inst = I.load(str(path))
    L = inst.min_last_year()
    opt = _optimum(path, inst, L)
    step = 1e-3 * abs(opt)
    bound, closed, _ = solver.year_tree(str(path), L, "cumulative", opt - step, k, 30.0)
    assert closed and opt - step <= bound <= opt + 1e-6 * abs(opt)  # nothing in this year beats the cutoff
    bound, closed, nodes = solver.year_tree(str(path), L, "cumulative", opt + step, k, 30.0)
    assert not closed and nodes >= 1 and bound <= opt + 1e-6 * abs(opt)  # the optimum itself does: stays open


def test_out_of_time_the_year_stays_open_with_its_root_bound(tmp_path):
    path = write_instance(tmp_path, S.tiny(6, 9, 100, 3, True, 0.8, 1.0))
    inst = I.load(str(path))
    L = inst.min_last_year()
    bound, closed, nodes = solver.year_tree(str(path), L, "cumulative", np.inf, 1, 0.0)
    assert not closed and nodes == 1 and bound == pytest.approx(solver.lp_bound(inst, L), rel=1e-7)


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
