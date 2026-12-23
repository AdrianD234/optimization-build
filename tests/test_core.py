"""P19 (E97): search over the start years of the largest projects, the LP places the rest (capopt.core)."""
import numpy as np
import pytest
from conftest import write_instance

from capopt import instance as I
from capopt import parallel as P
from capopt import solver
from capopt import synthetic as S
from capopt.core import Pattern, core_search, largest
from capopt.dive import lp_dive
from capopt.evaluate import evaluate, objective
from capopt.formulation import last_year_model


@pytest.fixture(scope="module")
def pulse(instances):
    inst = instances["P100_growth_penalised"]
    model = last_year_model(inst, inst.min_last_year(), "pulse", "cumulative")
    big = largest(model, 8)
    lp = Pattern(model, P._highs(model, [], True, np.inf), big)
    st, _ = lp_dive(model, P._highs(model, [], True, np.inf))
    return model, big, lp, {p: int(st[p]) for p in big}


def test_reduced_costs_bound_every_move_from_below(pulse):
    model, big, lp, start = pulse
    for p, s in start.items():
        lp.place(p, s)
    val = lp.value()
    basis, gain = lp.h.getBasis(), lp.gains(start)
    seen = 0
    for p in big:
        for s, j in lp.at[p].items():
            lp.place(p, s)
            v = lp.value(basis)
            assert v >= val + gain[p][j] - 1e-6 * abs(val)
            seen += v < val + 0.05 * abs(val)
        lp.place(p, start[p])
    assert seen > len(big)  # the bound was tried on moves near the optimum too, not only on absurd ones


def test_a_pattern_is_a_lower_bound_for_its_schedule_and_the_search_improves_it(pulse):
    model, big, lp, start = pulse
    met = []

    def optimum(v, pattern):
        met.append((v, pattern))
        return min(met, key=lambda m: m[0])[1]
    first, _, _ = core_search(lp, start, np.random.default_rng(0), 0.0)
    best, pattern, optima = core_search(lp, start, np.random.default_rng(0), 4.0, optimum=optimum)
    assert best <= first and optima <= len(met) <= optima + 1 and best == pytest.approx(min(v for v, _ in met), rel=1e-6)
    h = P._highs(model, [], True, np.inf)
    st, _ = lp_dive(model, h, fixed=pattern)
    assert all(int(st[p]) == s for p, s in pattern.items())
    assert objective(model.inst, st) >= best - 1e-6 * abs(best)
    free, _ = lp_dive(model, h)  # the fixed projects are free again afterwards
    ref, _ = lp_dive(model, P._highs(model, [], True, np.inf))
    assert objective(model.inst, free) == pytest.approx(objective(model.inst, ref), rel=1e-6)


@pytest.mark.parametrize("dives", [0, 4])
@pytest.mark.parametrize("split", [0, 1])
def test_solve_with_core_search_matches_brute_force(tmp_path, dives, split):
    raw = S.tiny(6, 9, 100, 3, True, 0.8, 1.0)
    path = write_instance(tmp_path, raw)
    bf, _ = S.brute_force(I.from_dict(raw))
    r = solver.solve(str(path), workers=4, time_limit=60, n_leaves=6, quick_seconds=0.0, lns_workers=3, lns_seconds=3.0,
                     slice_seconds=1.0, lp_dives=dives, lns_split=split, core_workers=2, core_seconds=1.0,
                     tree_pulse=True, tree_basis=True)
    assert r.proven and r.objective == pytest.approx(bf, rel=1e-9, abs=1e-6)


def test_schedule_and_bound_stay_honest_with_core_search(instances):
    inst = instances["P100_growth_penalised"]
    r = P.solve_parallel(inst.name, inst.min_last_year(), 5, time_limit=15.0, n_leaves=8, slice_seconds=2.0,
                         lns_workers=3, lns_seconds=15.0, lns_alns=True, lns_cross=4, lns_merge=True, lp_dives=4,
                         sb_candidates=2, lns_split=1, core_workers=2, core_seconds=5.0, tree_pulse=True)
    ev = evaluate(inst, r.starts)
    assert ev["feasible"] and ev["objective"] == pytest.approx(r.objective, rel=1e-9)
    assert r.dual_bound <= r.objective + 1e-9 * abs(r.objective)
    print([line for line in r.log if "core" in line])
