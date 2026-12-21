"""E73: the tree's LPs on the pulse twin of the step model (parallel.pulse_twin, solve(tree_pulse=True))."""
import numpy as np
import pytest
from conftest import write_instance

from capopt import instance as I
from capopt import parallel as P
from capopt import solver
from capopt import synthetic as S
from capopt.evaluate import evaluate
from capopt.formulation import last_year_model
from capopt.parallel import _lp_node, pulse_twin, ramp_up


def _step(inst, L):  # a model keeps a warm LP solver, so every use gets a fresh one
    return last_year_model(inst, L, "step", "cumulative")


def test_twin_is_the_pulse_form_of_the_same_model(instances):
    inst = instances["P100_raw_penalised"]
    model = _step(inst, inst.min_last_year())
    model.aux["priority"] = {3, 5}
    twin = pulse_twin(model, "cumulative")
    assert twin.encoding == "pulse" and twin.L == model.L and twin.aux["twin"] and twin.aux["priority"] == {3, 5}
    assert all(a.tolist() == b.tolist() for a, b in zip(twin.options, model.options))
    assert len(twin.builder.row_lo) < len(model.builder.row_lo)


@pytest.mark.parametrize("name", ["P100_raw_penalised", "P100_growth_penalised"])
def test_twin_tree_has_the_step_models_bounds(instances, name):
    """The ramp-up on the twin: the root bound is the step model's, and every leaf's decisions give the same LP bound
    when they are applied to the step model (the leaves are solved there)."""
    inst = instances[name]
    L = inst.min_last_year()
    root_step = _lp_node(_step(inst, L), [])
    twin = pulse_twin(_step(inst, L), "cumulative")
    root_twin = _lp_node(twin, [])
    assert root_twin.bound == pytest.approx(root_step.bound, rel=1e-9)
    leaves, _ = ramp_up(twin, 8, np.inf, 2, root=root_twin)
    assert len(leaves) == 8
    check = _step(inst, L)
    for leaf in leaves:
        assert _lp_node(check, leaf.splits).bound == pytest.approx(leaf.bound, rel=1e-7)


@pytest.mark.parametrize("seed", range(8))
def test_twin_node_bounds_never_exceed_the_best_schedule_they_contain(seed):
    """Tiny instances, random decisions: the twin's LP bound equals the step model's and is a true lower bound on every
    schedule that satisfies the decisions and ends in L, where the model's value is the true objective (brute force)."""
    inst = I.from_dict(S.tiny(6, 9, 100, seed, True, 0.8, 1.0))
    L = inst.min_last_year()
    step = _step(inst, L)
    twin = pulse_twin(step, "cumulative")
    rng = np.random.default_rng(seed)
    grids = np.array(np.meshgrid(*[np.asarray(o) for o in step.options], indexing="ij")).reshape(inst.n, -1).T
    for _ in range(4):
        splits = []
        for p in rng.choice(inst.n, size=3, replace=False):
            opts = step.options[int(p)]
            splits.append((int(p), int(opts[rng.integers(len(opts))]), int(rng.integers(2))))
        a, b = _lp_node(step, splits), _lp_node(twin, splits)
        assert (a is None) == (b is None)
        if a is None:
            continue
        assert b.bound == pytest.approx(a.bound, rel=1e-7, abs=1e-6)
        ok = np.ones(len(grids), dtype=bool)
        for p, s, side in splits:
            ok &= (grids[:, p] <= s) if side == 0 else (grids[:, p] > s)
        evs = [evaluate(inst, st) for st in grids[ok]]
        best = min((e["objective"] for e in evs if e["feasible"] and e["last_build_year_index"] == L), default=np.inf)
        assert b.bound <= best + 1e-7 * abs(best) + 1e-6


def test_a_worker_solves_strong_branching_children_on_its_own_twin(instances, monkeypatch):
    inst = instances["P100_raw_penalised"]
    L = inst.min_last_year()
    monkeypatch.setattr(P, "_W", {"model": _step(inst, L), "balance": "cumulative", "cuts_path": None,
                                  "cuts_loaded": True})
    _, p, s = _lp_node(_step(inst, L), []).frac[0]
    on_step = P._sb_task([], p, s)
    on_twin = P._sb_task([], p, s, True)
    assert P._W["twin"].encoding == "pulse" and P._W["model"].encoding == "step"
    for a, b in zip(on_step, on_twin):
        assert (a is None) == (b is None)
        if a is not None:
            assert b.bound == pytest.approx(a.bound, rel=1e-7)
            assert b.splits == a.splits


@pytest.mark.parametrize("seed", [3, 5])
def test_solve_with_the_twin_matches_brute_force(tmp_path, seed):
    raw = S.tiny(6, 9, 100, seed, True, 0.8, 1.0)
    path = write_instance(tmp_path, raw)
    bf, _ = S.brute_force(I.from_dict(raw))
    r = solver.solve(str(path), workers=3, time_limit=60, n_leaves=6, quick_seconds=0.0, sb_candidates=2,
                     slice_seconds=1.0, tree_pulse=True)
    assert r.proven and r.objective == pytest.approx(bf, rel=1e-9, abs=1e-6)
    assert any("pulse LPs" in line for line in r.log)


@pytest.mark.parametrize("preset,gap", [("1pct", 1e-2), ("0.5pct", 5e-3)])
def test_preset_with_the_twin_keeps_the_certificate_honest(tmp_path, preset, gap):
    raw = S.tiny(6, 9, 100, 7, True, 0.8, 1.0)
    path = write_instance(tmp_path, raw)
    bf, _ = S.brute_force(I.from_dict(raw))
    r = solver.solve(str(path), workers=3, time_limit=60, preset=preset, n_leaves=4, tree_pulse=True)
    assert r.proven
    assert r.dual_bound <= bf + 1e-9 * abs(bf)
    assert r.objective - r.dual_bound <= gap * abs(r.objective) + 1e-9
