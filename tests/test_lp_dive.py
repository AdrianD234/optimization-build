"""P7 (E79): schedules from LP dives (capopt.dive, solve(lp_dives=n))."""
import numpy as np
import pytest
from conftest import write_instance

from capopt import instance as I
from capopt import parallel as P
from capopt import solver
from capopt import synthetic as S
from capopt.dive import dive_plan, lp_dive
from capopt.evaluate import evaluate
from capopt.formulation import last_year_model
from capopt.parallel import _lp_node, _lp_solver


def _pulse(inst):
    return last_year_model(inst, inst.min_last_year(), "pulse", "cumulative")


def test_the_plan_starts_plain_and_then_deviates_ever_deeper():
    assert dive_plan(0) == []
    assert dive_plan(1) == [(1, None)]
    assert dive_plan(7) == [(1, None), (4, None), (1, 0), (4, 0), (1, 1), (4, 1), (1, 2)]
    assert len(set(dive_plan(20))) == 20


@pytest.mark.parametrize("name", ["P100_raw_penalised", "P100_growth_penalised"])
def test_every_dive_is_a_feasible_schedule_above_the_root_bound(instances, name):
    inst = instances[name]
    model = _pulse(inst)
    root = _lp_node(model, [])
    for width, deviate in dive_plan(4):
        st, lps = lp_dive(model, _lp_solver(model), width, deviate)
        ev = evaluate(inst, st)
        assert ev["feasible"] and lps >= 1
        assert ev["objective"] >= root.bound - 1e-9 * abs(root.bound)


def test_a_dive_leaves_the_solver_as_it_found_it(instances):
    model = _pulse(instances["P100_raw_penalised"])
    before = _lp_node(model, []).bound
    lp_dive(model, _lp_solver(model), 4, 0)
    lp_dive(model, _lp_solver(model), 1, None, stop=lambda bound: True)
    lp = _lp_solver(model).getLp()
    assert np.array_equal(np.asarray(lp.col_upper_), np.asarray(model.builder.ub, dtype=float))
    assert np.array_equal(np.asarray(lp.col_lower_), np.asarray(model.builder.lb, dtype=float))
    assert _lp_node(model, []).bound == pytest.approx(before, rel=1e-9)


def test_a_dive_gives_up_when_told_and_refuses_the_step_encoding(instances):
    inst = instances["P100_raw_penalised"]
    model = _pulse(inst)
    seen = []
    st, lps = lp_dive(model, _lp_solver(model), 1, None, stop=lambda bound: seen.append(bound) or len(seen) > 3)
    assert st is None and lps == 4 and seen == sorted(seen)  # the bound only rises along a dive
    with pytest.raises(ValueError):
        lp_dive(last_year_model(inst, inst.min_last_year(), "step", "cumulative"), None)


@pytest.mark.parametrize("seed", range(6))
def test_dives_on_tight_tiny_instances_are_feasible_or_absent(seed):
    raw = S.tiny(6, 9, 100, seed, True, 0.8, 1.0)
    if seed % 2:
        raw["cash_cap_units"] = 150
    inst = I.from_dict(raw)
    model = _pulse(inst)
    for width, deviate in dive_plan(4):
        st, _ = lp_dive(model, _lp_solver(model), width, deviate)
        assert st is None or evaluate(inst, st)["feasible"]


@pytest.mark.parametrize("seed", [3, 5])
@pytest.mark.parametrize("lns", [0, 2])
def test_solve_with_dives_matches_brute_force(tmp_path, seed, lns):
    raw = S.tiny(6, 9, 100, seed, True, 0.8, 1.0)
    path = write_instance(tmp_path, raw)
    bf, _ = S.brute_force(I.from_dict(raw))
    r = solver.solve(str(path), workers=3, time_limit=60, n_leaves=6, quick_seconds=0.0, lns_workers=lns,
                     lns_seconds=3.0, slice_seconds=1.0, tree_pulse=bool(lns), lp_dives=4)
    assert r.proven and r.objective == pytest.approx(bf, rel=1e-9, abs=1e-6)
    assert any("lp dives" in line for line in r.log)


@pytest.mark.parametrize("preset,gap", [("1pct", 1e-2), ("0.5pct", 5e-3)])
def test_preset_with_dives_keeps_the_certificate_honest(tmp_path, preset, gap):
    raw = S.tiny(6, 9, 100, 7, True, 0.8, 1.0)
    path = write_instance(tmp_path, raw)
    bf, _ = S.brute_force(I.from_dict(raw))
    r = solver.solve(str(path), workers=3, time_limit=60, preset=preset, n_leaves=4, tree_pulse=True, tree_basis=True,
                     lp_dives=4)
    assert r.proven
    assert r.dual_bound <= bf + 1e-9 * abs(bf)
    assert r.objective - r.dual_bound <= gap * abs(r.objective) + 1e-9


@pytest.mark.parametrize("seed", [3, 5, 7])
def test_a_tree_beside_the_dives_matches_brute_force(tmp_path, seed):
    raw = S.tiny(6, 9, 100, seed, True, 0.8, 1.0)
    path = write_instance(tmp_path, raw)
    bf, _ = S.brute_force(I.from_dict(raw))
    r = solver.solve(str(path), workers=4, time_limit=60, n_leaves=6, quick_seconds=0.0, lns_workers=2, lns_seconds=3.0,
                     slice_seconds=1.0, tree_pulse=True, tree_basis=True, lp_dives=6, dive_tree=True, lns_restart=0.05,
                     lns_cross=4)
    assert r.proven and r.objective == pytest.approx(bf, rel=1e-9, abs=1e-6)
    assert any("lp dives beside the tree" in line for line in r.log)


@pytest.mark.parametrize("preset,gap", [("1pct", 1e-2), ("0.5pct", 5e-3)])
def test_a_preset_with_the_tree_beside_the_dives_stays_honest(instances, preset, gap):
    inst = instances["P100_growth_penalised"]
    r = P.solve_parallel(inst.name, inst.min_last_year(), 4, rel_gap=gap, time_limit=25.0, n_leaves=8, slice_seconds=2.0,
                         lns_workers=2, lns_seconds=25.0, lns_alns=True, tree_pulse=True, tree_basis=True, sb_candidates=2,
                         lp_dives=6, dive_tree=True)
    ev = evaluate(inst, r.starts)
    assert ev["feasible"] and ev["objective"] == pytest.approx(r.objective, rel=1e-9)
    assert r.dual_bound <= r.objective + 1e-9 * abs(r.objective)
    assert not r.proven or r.objective - r.dual_bound <= gap * abs(r.objective) + 1e-6


def test_a_certifying_first_dive_builds_no_tree(tmp_path, monkeypatch):
    """At a target gap the first dive already meets, the ramp-up must never run."""
    raw = S.tiny(6, 9, 100, 3, True, 0.8, 1.0)
    path = write_instance(tmp_path, raw)
    bf, _ = S.brute_force(I.from_dict(raw))

    def refuse(*args, **kwargs):
        raise AssertionError("the ramp-up ran")
    monkeypatch.setattr(P, "ramp_up", refuse)
    inst = I.load(str(path))
    r = P.solve_parallel(str(path), inst.min_last_year(), 2, rel_gap=0.999, lp_dives=1)
    assert r.proven and r.leaves == 0 and evaluate(inst, r.starts)["feasible"]
    assert r.dual_bound <= r.objective


def test_dives_step_aside_for_a_warm_start(instances, tmp_path):
    raw = S.tiny(6, 9, 100, 3, True, 0.8, 1.0)
    path = write_instance(tmp_path, raw)
    inst = I.load(str(path))
    _, st = S.brute_force(I.from_dict(raw))
    r = P.solve_parallel(str(path), inst.min_last_year(), 2, incumbent=np.asarray(st), n_leaves=4, lp_dives=4)
    assert r.proven and not any("lp dives" in line for line in r.log)
