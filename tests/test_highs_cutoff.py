"""The HiGHS behaviour capopt's cutoff depends on.

capopt passes the shared incumbent to HiGHS as ``objective_bound`` in proof leaves and in every LNS sub-MIP
(``parallel._solve_leaf``, ``parallel._lns_task``). Up to HiGHS 1.16.0 the MIP solver treats that option as an upper
limit on the objective: a model with no solution better than the limit comes back "Infeasible", and nodes that cannot
beat it are pruned. HiGHS 1.16.1 resets the option to infinity for MIP solves (ERGO-Code/HiGHS PR 3787), with only a log
warning: results stay correct, because leaves are still stopped by the interrupt callback, but the in-tree pruning is
lost. ``pyproject.toml`` therefore pins highspy below 1.16. This test fails loudly if the pin is lifted before the
cutoff is passed some other way (docs/GRAND_PLAN.md, step 0).
"""
from importlib.metadata import version

import highspy
import numpy as np

from capopt.solve import new_highs


def _tiny_mip(objective_bound: float | None) -> str:
    """min -x - y  s.t.  x + y <= 1.5,  x, y binary.  Optimum -1."""
    h = new_highs(1)
    h.setOptionValue("output_flag", False)
    inf = highspy.kHighsInf
    for _ in range(2):
        h.addVar(0.0, 1.0)
    h.changeColsCost(2, np.array([0, 1], dtype=np.int32), np.array([-1.0, -1.0]))
    h.changeColsIntegrality(2, np.array([0, 1], dtype=np.int32), np.array([highspy.HighsVarType.kInteger] * 2))
    h.addRow(-inf, 1.5, 2, np.array([0, 1], dtype=np.int32), np.array([1.0, 1.0]))
    if objective_bound is not None:
        assert h.setOptionValue("objective_bound", float(objective_bound)) == highspy.HighsStatus.kOk
    h.run()
    return h.modelStatusToString(h.getModelStatus())


def test_mip_without_cutoff_is_optimal():
    assert _tiny_mip(None) == "Optimal"


def test_objective_bound_is_a_mip_cutoff():
    # No solution is better than -2, so a solver that honours the cutoff reports the model as infeasible.
    status = _tiny_mip(-2.0)
    assert status == "Infeasible", (
        f"HiGHS returned {status!r} with objective_bound below the optimum: highspy {version('highspy')} no longer "
        "treats objective_bound as a MIP cutoff. capopt's proof leaves and LNS sub-MIPs rely on it; see "
        "docs/GRAND_PLAN.md step 0."
    )


def test_loose_cutoff_keeps_the_optimum():
    assert _tiny_mip(0.0) == "Optimal"
