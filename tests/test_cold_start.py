"""E68-E71: the cold-start seed, the live ramp-up cutoff, merging late LNS wins, the LNS stopping gap and the
crossover neighbourhood."""
import numpy as np
import pytest
from conftest import write_instance

from capopt import instance as I
from capopt import solver
from capopt import synthetic as S
from capopt.evaluate import evaluate
from capopt.formulation import last_year_model
from capopt.heuristics import construct
from capopt.parallel import _lp_node, crossover_span, ramp_up, replay_moves


@pytest.mark.parametrize("name", I.INSTANCE_NAMES)
def test_quick_seed_is_a_feasible_schedule_on_the_pack(instances, name):
    inst = instances[name]
    st = construct.quick_seed(inst, inst.min_last_year())
    assert st is not None
    assert evaluate(inst, st)["feasible"]


@pytest.mark.parametrize("seed", range(6))
def test_quick_seed_is_feasible_or_absent_on_tiny_instances(seed):
    """Tight tiny instances (including a hard cash cap, which the placement rule does not know): never a bad seed."""
    raw = S.tiny(6, 9, 100, seed, True, 0.8, 1.0)
    if seed % 2:
        raw["cash_cap_units"] = 150
    inst = I.from_dict(raw)
    st = construct.quick_seed(inst, inst.min_last_year())
    assert st is None or evaluate(inst, st)["feasible"]


def test_quick_seed_steps_aside_when_the_kernel_does_not_cover_the_instance(instances, monkeypatch):
    def refuse(inst, L=None):
        raise NotImplementedError("layers")
    monkeypatch.setattr(construct.K, "pack", refuse)
    inst = instances["P100_raw_penalised"]
    assert construct.quick_seed(inst, inst.min_last_year()) is None


def test_a_live_cutoff_that_never_moves_gives_the_same_ramp_up(instances):
    inst = instances["P100_raw_penalised"]

    def fresh():  # a model keeps a warm LP solver, so each ramp-up gets its own
        return last_year_model(inst, inst.min_last_year(), "step", "cumulative")

    a, pa = ramp_up(fresh(), 8, np.inf)
    b, pb = ramp_up(fresh(), 8, lambda: np.inf)
    model = fresh()
    c, pc = ramp_up(model, 8, lambda: np.inf, root=_lp_node(model, []))
    assert pa == pb == pc
    assert [(n.bound, n.splits) for n in a] == [(n.bound, n.splits) for n in b] == [(n.bound, n.splits) for n in c]


def test_a_live_cutoff_that_tightens_ends_the_ramp_up_and_keeps_the_real_bounds(instances):
    """Once the incumbent is good enough for every open node, the ramp-up stops; the pruned nodes' own LP bounds are
    reported, so the caller's dual bound stays honest."""
    inst = instances["P100_raw_penalised"]
    model = last_year_model(inst, inst.min_last_year(), "step", "cumulative")
    root = _lp_node(model, [])
    calls = {"n": 0}

    def cutoff():
        calls["n"] += 1
        return np.inf if calls["n"] <= 6 else -np.inf

    bounds: list[float] = []
    leaves, pruned = ramp_up(model, 40, cutoff, pruned_bounds=bounds)
    assert leaves == [] and pruned >= 2 and len(bounds) == pruned
    assert min(bounds) >= root.bound - 1e-9 * abs(root.bound)


def test_replay_moves_applies_only_the_improvement():
    base = np.array([0, 1, 2, 3, 4])
    improved = np.array([0, 3, 2, 1, 4])   # projects 1 and 3 moved
    current = np.array([5, 1, 6, 3, 4])    # others moved projects 0 and 2 meanwhile
    assert replay_moves(base, improved, current).tolist() == [5, 3, 6, 1, 4]
    assert replay_moves(base, base, current).tolist() == current.tolist()


def test_crossover_span_covers_the_incumbent_and_the_recent_schedules():
    cur = np.array([2, 2, 2, 2, 2])
    recent = np.array([[2, 4, 2, 2, 2], [1, 2, 2, 2, 2], [2, 2, 2, 2, 2]])
    lo, hi = crossover_span(cur, recent)
    assert lo.tolist() == [1, 2, 2, 2, 2] and hi.tolist() == [2, 4, 2, 2, 2]
    assert crossover_span(cur, recent[2:]) is None          # only copies of the incumbent: nothing to combine
    assert crossover_span(cur, recent[:0]) is None          # an empty ring
    lo, hi = crossover_span(cur, recent, max_free=1)        # the second schedule would free a second project
    assert lo.tolist() == cur.tolist() and hi.tolist() == [2, 4, 2, 2, 2]


@pytest.mark.parametrize("preset,gap", [("1pct", 1e-2), ("0.5pct", 5e-3)])
@pytest.mark.parametrize("cfg", [(6, 9, 100, 4, True, 0.8, 1.0), (6, 9, 100, 7, True, 0.8, 1.0)])
def test_seeded_cold_preset_is_within_its_gap_and_the_bound_is_valid(tmp_path, preset, gap, cfg):
    raw = S.tiny(*cfg)
    path = write_instance(tmp_path, raw)
    bf, _ = S.brute_force(I.from_dict(raw))
    r = solver.solve(str(path), workers=2, time_limit=60, preset=preset, n_leaves=4, cold_seed=True, lns_merge=True,
                     lns_sub_gap=0.2, lns_cross=4)
    assert r.proven
    assert r.dual_bound <= bf + 1e-9 * abs(bf)
    assert r.objective - r.dual_bound <= gap * abs(r.objective) + 1e-9
    assert (r.objective - bf) <= gap * abs(r.objective) + 1e-9


@pytest.mark.parametrize("preset,gap", [("1pct", 1e-2), ("0.5pct", 5e-3)])
@pytest.mark.parametrize("seed", [4, 7, 11])
def test_lazy_ramp_up_keeps_the_certificate_honest(tmp_path, preset, gap, seed):
    """E72: the tree is held back while LNS works on the seed; whether the root bound certifies the schedule or the
    ramp-up runs after the hold, the reported bound is a true bound and the gap is met."""
    raw = S.tiny(6, 9, 100, seed, True, 0.8, 1.0)
    path = write_instance(tmp_path, raw)
    bf, _ = S.brute_force(I.from_dict(raw))
    r = solver.solve(str(path), workers=3, time_limit=60, preset=preset, n_leaves=4, cold_seed=True, lns_sub_gap=0.2,
                     lns_cross=4, lazy_rampup=2.0)
    assert r.proven
    assert r.dual_bound <= bf + 1e-9 * abs(bf)
    assert r.objective - r.dual_bound <= gap * abs(r.objective) + 1e-9
    assert any("ramp-up held" in line for line in r.log) or not any("seed schedule" in line for line in r.log)


def test_seeded_cold_solve_to_optimality_matches_brute_force(tmp_path):
    raw = S.tiny(6, 9, 100, 3, True, 0.8, 1.0)
    path = write_instance(tmp_path, raw)
    bf, _ = S.brute_force(I.from_dict(raw))
    r = solver.solve(str(path), workers=3, time_limit=60, n_leaves=4, quick_seconds=0.0, lns_workers=1, cold_seed=True,
                     lns_merge=True, lns_sub_gap=0.2, lns_cross=4)
    assert r.proven and r.objective == pytest.approx(bf, rel=1e-9, abs=1e-6)
