"""E76: tree LPs that start from their parent's basis (parallel._pack_basis, solve(tree_basis=True))."""
import numpy as np
import pytest
from conftest import write_instance

from capopt import instance as I
from capopt import parallel as P
from capopt import solver
from capopt import synthetic as S
from capopt.formulation import last_year_model
from capopt.parallel import _highs, _lp_node, _unpack_basis, pulse_twin, ramp_up


def _model(inst, encoding, keep=True):  # a model keeps a warm LP solver, so every use gets a fresh one
    model = last_year_model(inst, inst.min_last_year(), encoding, "cumulative")
    if keep:
        model.aux["keep_basis"] = True
    return model


def _iterations(model, splits, basis=None):
    h = _highs(model, splits, True, np.inf)
    if basis is not None:
        assert h.setBasis(_unpack_basis(model, basis)) == P.highspy.HighsStatus.kOk
    h.run()
    return int(h.getInfo().simplex_iteration_count), model.user(h.getInfo().objective_function_value)


@pytest.mark.parametrize("encoding", ["step", "pulse"])
def test_a_packed_basis_is_optimal_for_the_lp_it_came_from(instances, encoding):
    inst = instances["P100_raw_penalised"]
    model = _model(inst, encoding)
    root = _lp_node(model, [])
    _, p, s = root.frac[0]
    child = _lp_node(model, [(p, s, 1)])
    for node in (root, child):
        assert node.basis is not None and len(node.basis[1]) == len(model.builder.row_lo)
        its, obj = _iterations(_model(inst, encoding), node.splits, node.basis)
        assert its == 0 and obj == pytest.approx(node.bound, rel=1e-9)


def test_nodes_carry_no_basis_unless_asked(instances):
    inst = instances["P100_raw_penalised"]
    assert _lp_node(_model(inst, "pulse", keep=False), []).basis is None


@pytest.mark.parametrize("encoding", ["step", "pulse"])
def test_children_from_the_parents_basis_have_the_same_bounds_for_less_work(instances, encoding):
    inst = instances["P100_growth_penalised"]
    model = _model(inst, encoding)
    root = _lp_node(model, [])
    warm = cold = 0
    for _, p, s in root.frac[:4]:
        for side in (0, 1):
            splits = [(p, s, side)]
            a = _lp_node(model, splits, root.basis)
            b = _lp_node(_model(inst, encoding, keep=False), splits)
            assert (a is None) == (b is None)
            if a is not None:
                assert a.bound == pytest.approx(b.bound, rel=1e-7) and a.basis is not None
            warm += _iterations(_model(inst, encoding), splits, root.basis)[0]
            cold += _iterations(_model(inst, encoding), splits)[0]
    assert warm < cold / 2


def test_the_tree_proves_the_same_bound_either_way(instances):
    inst = instances["P100_raw_penalised"]
    plain, _ = ramp_up(_model(inst, "pulse", keep=False), 8, np.inf, 2)
    based, _ = ramp_up(_model(inst, "pulse"), 8, np.inf, 2)
    check = _model(inst, "step", keep=False)
    for leaf in based:  # ties between candidates can fall differently, so each leaf is checked against its own LP
        assert _lp_node(check, leaf.splits).bound == pytest.approx(leaf.bound, rel=1e-7)
    assert based[0].bound == pytest.approx(plain[0].bound, rel=1e-3)


def test_a_basis_for_another_shape_of_model_is_ignored(instances):
    inst = instances["P100_raw_penalised"]
    model = _model(inst, "pulse")
    root = _lp_node(model, [])
    assert _unpack_basis(model, root.basis) is not None
    model.builder.row(-1e30, 1.0, [model.start_cols[0][0], model.start_cols[1][0]], [1.0, 1.0])
    assert _unpack_basis(model, root.basis) is None
    again = _lp_node(model, [], root.basis)  # the solver is rebuilt for the new row and solves from where it is
    assert again.bound >= root.bound - 1e-9 * abs(root.bound) and len(again.basis[1]) == len(root.basis[1]) + 1


def test_a_worker_starts_from_the_basis_it_is_sent_and_returns_the_childrens(instances, monkeypatch):
    inst = instances["P100_raw_penalised"]
    step = _model(inst, "step", keep=False)
    monkeypatch.setattr(P, "_W", {"model": step, "balance": "cumulative", "cuts_path": None, "cuts_loaded": True})
    master = pulse_twin(step, "cumulative")
    master.aux["keep_basis"] = True
    root = _lp_node(master, [])
    _, p, s = root.frac[0]
    plain = P._sb_task([], p, s, True)
    based = P._sb_task([], p, s, True, root.basis, True)
    for a, b in zip(plain, based):
        assert (a is None) == (b is None)
        if a is not None:
            assert a.basis is None and b.basis is not None
            assert b.bound == pytest.approx(a.bound, rel=1e-7)


@pytest.mark.parametrize("seed", [3, 5])
def test_solve_from_parent_bases_matches_brute_force(tmp_path, seed):
    raw = S.tiny(6, 9, 100, seed, True, 0.8, 1.0)
    path = write_instance(tmp_path, raw)
    bf, _ = S.brute_force(I.from_dict(raw))
    for pulse in (True, False):
        r = solver.solve(str(path), workers=3, time_limit=60, n_leaves=6, quick_seconds=0.0, sb_candidates=2,
                         slice_seconds=1.0, tree_pulse=pulse, tree_basis=True)
        assert r.proven and r.objective == pytest.approx(bf, rel=1e-9, abs=1e-6)
        assert any("parent basis" in line for line in r.log)


@pytest.mark.parametrize("preset,gap", [("1pct", 1e-2), ("0.5pct", 5e-3)])
def test_preset_from_parent_bases_keeps_the_certificate_honest(tmp_path, preset, gap):
    raw = S.tiny(6, 9, 100, 7, True, 0.8, 1.0)
    path = write_instance(tmp_path, raw)
    bf, _ = S.brute_force(I.from_dict(raw))
    r = solver.solve(str(path), workers=3, time_limit=60, preset=preset, n_leaves=4, tree_pulse=True, tree_basis=True)
    assert r.proven
    assert r.dual_bound <= bf + 1e-9 * abs(bf)
    assert r.objective - r.dual_bound <= gap * abs(r.objective) + 1e-9
