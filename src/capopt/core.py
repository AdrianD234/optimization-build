"""Core search (P19, E97): local search over the start years of the largest projects, with the LP placing the rest.

On the CPO programme the sixteen largest of 233 projects carry 87% of the spend. A schedule that ordinary LNS cannot
leave (E94) has a few of them in the wrong years, with everything small packed around them, so every single move looks
bad. Here the small projects are not fixed: they may even be split over start years, as in the LP relaxation, and the LP
places them anew for every move. The value of such a pattern of large projects is a lower bound for every schedule that
has it, and a dive with the large projects fixed (capopt.dive) turns it into a schedule."""
from __future__ import annotations

import time
from collections.abc import Callable

import highspy
import numpy as np

from .formulation import Model


def largest(model: Model, k: int) -> list[int]:
    """The k projects with the largest total spend, largest first."""
    spend = [float(s.sum()) for s in model.inst.spend]
    return sorted(range(model.inst.n), key=lambda p: -spend[p])[:k]


class Pattern:
    """The LP relaxation of a pulse model with some projects pinned to start years. Bounds are changed in place."""

    def __init__(self, model: Model, h: highspy.Highs, big: list[int]):
        if model.encoding != "pulse":
            raise ValueError("core search needs the pulse encoding")
        self.model, self.h, self.lps = model, h, 0
        ub = np.asarray(model.builder.ub, dtype=float)
        self.cols = {p: np.asarray(model.start_cols[p], dtype=np.int32) for p in big}
        self.ub = {p: ub[c] for p, c in self.cols.items()}
        self.at = {p: {int(o): j for j, o in enumerate(model.options[p]) if self.ub[p][j] > 0} for p in big}

    def place(self, p: int, s: int) -> None:
        v = np.zeros(len(self.cols[p]))
        v[self.at[p][s]] = self.ub[p][self.at[p][s]]
        self.h.changeColsBounds(len(v), self.cols[p], np.zeros(len(v)), v)

    def value(self, basis=None, below: float = np.inf) -> float:
        """The LP value in the instance's units; inf if it is infeasible or not below `below`."""
        if basis is not None:
            self.h.setBasis(basis)
        self.h.setOptionValue("objective_bound", self.model.solver_units(below) if np.isfinite(below) else np.inf)
        self.h.run()
        self.lps += 1
        if self.h.getModelStatus() != highspy.HighsModelStatus.kOptimal:
            return np.inf
        return self.model.user(self.h.getInfo().objective_function_value)

    def gains(self, cur: dict[int, int]) -> dict[int, np.ndarray]:
        """Per project and option, the change of the LP value if it started there instead, bounded from below by the
        reduced costs of the LP just solved. The bounds of several projects moved at once add up."""
        d = np.asarray(self.h.getSolution().col_dual)
        out = {}
        for p, c in self.cols.items():
            g = self.ub[p] * d[c] / self.model.builder.obj_scale
            out[p] = g - g[self.at[p][cur[p]]]
        return out


def core_search(lp: Pattern, start: dict[int, int], rng: np.random.Generator, seconds: float, kick: int = 3,
                reach: int = 6, kick_first: bool = False, stop: Callable[[], bool] = lambda: False,
                optimum: Callable[[float, dict[int, int]], dict[int, int]] = lambda v, pattern: pattern) -> tuple[float, dict, int]:
    """Search from the pattern `start` for `seconds`: move one large project, or exchange two, take every improvement at
    once. Moves the reduced costs rule out cost no LP. In a local optimum `optimum(value, pattern)` is called; it returns
    the pattern to go on from, and `kick` of its projects move at random by up to `reach` years.
    kick_first: treat the start as a local optimum. A start year the model does not offer is moved to the nearest one.
    When the time is up in the middle of a descent, `optimum` is called for the best pattern so far all the same.
    Moves whose bound promises less than 0.01% are skipped: they cost as many LPs as the others.
    Returns (best value, its pattern, local optima met)."""
    end = time.time() + seconds
    cur = {p: min(lp.at[p], key=lambda o: abs(o - start[p])) for p in lp.at}
    big = list(lp.at)
    for p, s in cur.items():
        lp.place(p, s)
    val = lp.value()
    if val == np.inf:
        return np.inf, start, 0
    basis, gain = lp.h.getBasis(), lp.gains(cur)
    order: list[tuple[int, int, bool]] = [(p, s, False) for p in big for s in lp.at[p]]
    order += [(p, q, True) for i, p in enumerate(big) for q in big[i + 1:]]
    order = [order[i] for i in rng.permutation(len(order))]
    told = val  # the best value `optimum` has seen (the start needs no telling)
    best, optima, k, idle = (val, dict(cur)), 0, 0, len(order) if kick_first else 0
    while time.time() < end and not stop():
        if idle >= len(order):
            optima += 1
            base = optimum(val, dict(cur)) if val < np.inf else best[1]
            told = min(told, val)
            for _ in range(20):
                new = dict(base)
                for p in rng.choice(big, size=min(kick, len(big)), replace=False):
                    near = [o for o in lp.at[int(p)] if 0 < abs(o - new[int(p)]) <= reach]
                    if near:
                        new[int(p)] = int(rng.choice(near))
                for p, s in new.items():
                    lp.place(p, s)
                val = lp.value(basis)
                if val < np.inf:
                    break
            else:  # no kick fits: search on from the base itself
                new = dict(base)
                for p, s in new.items():
                    lp.place(p, s)
                val = lp.value()
                if val == np.inf:
                    break
            cur, basis, gain, idle = new, lp.h.getBasis(), lp.gains(new), 0
        a, b, swap = order[k]
        k, idle = (k + 1) % len(order), idle + 1
        move = ((a, cur[b]), (b, cur[a])) if swap else ((a, b),)
        if any(s == cur[p] or s not in lp.at[p] for p, s in move):
            continue
        if sum(gain[p][lp.at[p][s]] for p, s in move) > -1e-4 * abs(val):
            continue
        for p, s in move:
            lp.place(p, s)
        v = lp.value(basis, val)
        if v < val - 1e-6 * abs(val):
            val, basis, idle = v, lp.h.getBasis(), 0
            cur.update(move)
            gain = lp.gains(cur)
            if val < best[0]:
                best = (val, dict(cur))
        else:
            for p, _ in move:
                lp.place(p, cur[p])
    if best[0] < told and not stop():
        optimum(*best)
    return best[0], best[1], optima
