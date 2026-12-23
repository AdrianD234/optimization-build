"""LP dives (E79, registry P7): a whole schedule from a few dozen warm-started LPs, before any search tree exists.

On the pulse encoding the root LP leaves only a dozen or so of 233 projects split over several start years. A dive takes
the split project with the largest total spend, fixes it to one of its start years, re-solves the LP from the basis it
has, and repeats until no project is split: that LP point is a schedule. Large projects go first because the small ones
can still be moved around them; the other way round the large ones no longer fit anywhere cheap."""
from __future__ import annotations

from collections.abc import Callable

import highspy
import numpy as np

from .formulation import Model


def dive_plan(n: int) -> list[tuple[int, int | None]]:
    """The first n dives as (options tried per project, depth of the deviation). One option per project is the cheap
    rule (the heaviest start year in the LP), four the careful one (solve each, keep the best bound). Single dives are
    erratic, so later ones take their second choice once, at an early depth (limited discrepancy search)."""
    plan: list[tuple[int, int | None]] = [(1, None), (4, None)]
    while len(plan) < n:
        plan += [(1, len(plan) // 2 - 1), (4, len(plan) // 2 - 1)]
    return plan[:max(0, n)]


def lp_dive(model: Model, h: highspy.Highs, width: int = 1, deviate: int | None = None,
            stop: Callable[[float], bool] = lambda bound: False,
            fixed: dict[int, int] | None = None) -> tuple[np.ndarray | None, int]:
    """One dive on a pulse model. h: a HiGHS object holding its LP relaxation at the model's own bounds, which it has
    again on return. width: start years tried per project (heaviest LP weight first; the best bound is kept).
    deviate: take the second choice at this depth. stop(bound): give up, called with the current LP bound in the
    instance's units before every LP; the bound only rises along a dive, so one already past the incumbent is hopeless.
    fixed: {project: start year} to begin with, e.g. a pattern of the largest projects (capopt.core).
    Returns (starts, LPs solved); starts is None if the dive gave up or got stuck. The caller scores the schedule."""
    if model.encoding != "pulse":
        raise ValueError("lp_dive needs the pulse encoding")
    ub = np.asarray(model.builder.ub, dtype=float).copy()  # with the options found infeasible on the way set to 0
    own = ub.copy()
    cols = [np.asarray(c, dtype=np.int32) for c in model.start_cols]
    spend = [float(s.sum()) for s in model.inst.spend]
    lps = 0

    def set_ub(c: np.ndarray, vals: np.ndarray) -> None:
        if len(c):
            h.changeColsBounds(len(c), c, np.zeros(len(c)), vals)

    def solve(basis) -> tuple | None:
        nonlocal lps
        if basis is not None:
            h.setBasis(basis)
        h.run()
        lps += 1
        if h.getModelStatus() != highspy.HighsModelStatus.kOptimal:
            return None
        return (model.user(h.getInfo().objective_function_value), np.asarray(h.getSolution().col_value),
                h.getBasis())

    try:
        for p, s in (fixed or {}).items():
            ub[cols[p][np.asarray(model.options[p]) != s]] = 0.0
            set_ub(cols[p], ub[cols[p]])
        cur = solve(None)
        depth = 0
        while cur is not None:
            bound, x, basis = cur
            split = [p for p, c in enumerate(cols) if x[c].max() < 1 - 1e-6]
            if not split:
                return model.starts_from_solution(x), lps
            p = max(split, key=lambda q: spend[q])
            c = cols[p]
            order = [int(j) for j in np.argsort(-x[c], kind="stable") if x[c[j]] > 1e-6]
            tries = order[:max(width, 2)] if deviate == depth else order[:width]
            if width == 1 and len(tries) > 1:
                tries = tries[1:]
            kids = []
            for j in tries:
                if stop(bound):
                    return None, lps
                fix = np.zeros(len(c))
                fix[j] = ub[c[j]]
                set_ub(c, fix)
                got = solve(basis)
                if got is None:
                    ub[c[j]] = 0.0  # no schedule left under the choices above it
                else:
                    kids.append((got[0], j, got))
            if not kids:  # none of them fits: the LP again without those options
                if stop(bound):
                    return None, lps
                set_ub(c, ub[c])
                cur = solve(basis)
                continue
            kids.sort(key=lambda k: k[0])
            _, j, cur = kids[1] if deviate == depth and width > 1 and len(kids) > 1 else kids[0]
            fix = np.zeros(len(c))
            fix[j] = ub[c[j]]
            set_ub(c, fix)
            depth += 1
        return None, lps
    finally:
        allc = np.concatenate(cols)
        set_ub(allc, own[allc])
