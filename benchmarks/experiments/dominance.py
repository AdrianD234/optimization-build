"""E80, tier 0: could dominance between pairs of starts move the bound? One core, idle priority, nothing timed.

    python benchmarks/experiments/dominance.py <scenario,...> [--rounds 40] [--leaves 40]

(p at s, q at t) is dominated by (p at s', q at t') when, whatever the other projects do, the second pair keeps every
year's balance non-negative and scores at least as well: its joint cumulative spend is no higher in any year, and its
gain in PV covers the most that the extra cash held can cost. Such a pair can be cut off (x_ps + x_qt <= 1) without
losing every optimum if ties are broken one way (strict gains only here).

The cost of holding more cash depends on the tier the balance is in, so three slopes are tried: `zero` (holding cash is
free: NOT valid, an upper estimate of what the idea could give), `backlog` (only the linear holding cost: not valid
either, but close when the tiers are not entered) and `worst` (the steepest tier in every year: valid). Cuts violated
by the root LP are added in rounds; the figure is the share of the root gap to the reference they close. If `zero`
closes nothing, dominance between pairs cannot help. The root can never show a valid one (an LP optimum that used a
dominated pair could be improved by shifting weight to the better pair), so `--leaves n` also counts them in the LP
solutions of an n-leaf strong-branching tree, where branching may have forbidden the better pair.
"""
from __future__ import annotations

import sys

import numba as nb
import numpy as np

sys.path.insert(0, __file__.rsplit("dominance.py", 1)[0])
import lp_dive as D  # noqa: E402


@nb.njit(cache=True)
def dominated(cp, cq, pp, pq, js, jt, slope, tol):
    """Is option js of p with option jt of q dominated by another pair of options? cp[j, y]: cumulative spend."""
    T = cp.shape[1]
    base = pp[js] + pq[jt]
    for a in range(cp.shape[0]):
        for b in range(cq.shape[0]):
            gain = pp[a] + pq[b] - base
            if gain <= tol:
                continue
            ok = True
            for y in range(T):
                less = cp[js, y] + cq[jt, y] - cp[a, y] - cq[b, y]
                if less < 0:
                    ok = False
                    break
                gain -= slope[y] * less
                if gain <= tol:
                    ok = False
                    break
            if ok:
                return True
    return False


def tables(inst, m, L):
    """Per project: cumulative spend and PV term of every start option."""
    cum, pv = [], []
    for p, opts in enumerate(m.options):
        c = np.zeros((len(opts), L + 1))
        for j, s in enumerate(opts):
            e = min(L + 1, int(s) + len(inst.spend[p]))
            c[j, int(s):e] = inst.spend[p][:e - int(s)]
        cum.append(np.cumsum(c, axis=1))
        pv.append(inst.pv_weight * np.array([inst.pv_of(p, int(s)) for s in opts], dtype=float))
    return cum, pv


def leaf_census(sc: str, n: int) -> str:
    """Leaves of an n-leaf tree whose LP solution holds a dominated pair, holding cash free (the generous slope)."""
    from capopt import instance as I
    from capopt import parallel as P
    from capopt.formulation import last_year_model

    inst = I.load(D.CPO / "instances" / f"CPO233_{sc}.json")
    L = inst.min_last_year()
    m = last_year_model(inst, L, "pulse", "cumulative")
    leaves = P.ramp_up(m, n, sb_candidates=4)
    leaves = leaves[0] if isinstance(leaves, tuple) else leaves
    cum, pv = tables(inst, m, L)
    slope, tol, hit = np.zeros(L + 1), 1e-9 * abs(D.reference(sc)), 0
    for nd in leaves:
        cols, lb, ub = P.split_bounds(m, nd.splits)
        lp = D.Lp(m)
        if cols:
            lp.h.changeColsBounds(len(cols), np.array(cols, dtype=np.int32), np.array(lb), np.array(ub))
        got = lp.solve()
        if got is None:
            continue
        x, branched = got[1], {s[0] for s in nd.splits}
        sup = [(p, j, x[c]) for p, cs in enumerate(m.start_cols) for j, c in enumerate(cs) if x[c] > 1e-6]
        hit += any(p != q and v + w > 1 + 1e-6 and (p in branched or q in branched)
                   and dominated(cum[p], cum[q], pv[p], pv[q], j, k, slope, tol)
                   for i, (p, j, v) in enumerate(sup) for q, k, w in sup[i + 1:])
    return f"{sc}: {hit} of {len(leaves)} leaves hold a dominated pair (holding cash free)"


def main() -> None:
    D._idle()
    from capopt import instance as I
    from capopt.formulation import last_year_model

    rounds = int(D._arg("--rounds", "40"))
    if "--leaves" not in sys.argv:
        print("| Scenario | Holding cost of extra cash | Dominated pairs in the root LP's support | Cuts added | Rounds | "
              "Root gap closed |")
        print("|---|---|---|---|---|---|")
    n = int(D._arg("--leaves", "0"))
    for sc in sys.argv[1].split(",") if n else []:
        print(leaf_census(sc, n), flush=True)
    for sc in [] if n else sys.argv[1].split(","):
        inst = I.load(D.CPO / "instances" / f"CPO233_{sc}.json")
        L = inst.min_last_year()
        ref = D.reference(sc)
        for name in ("zero", "backlog", "worst"):
            m = last_year_model(inst, L, "pulse", "cumulative")
            slope = np.zeros(L + 1)
            if name != "zero":
                slope[:L] = inst.backlog_weight + (max(w for _, _, w in inst.bands) if name == "worst" else 0.0)
            cum, pv = tables(inst, m, L)
            lp = D.Lp(m)
            root = lp.solve()
            z0, z, x = root[0], root[0], root[1]
            memo: dict = {}
            added, first, r = set(), None, 0
            for r in range(rounds):
                sup = [(p, j, x[c]) for p, cs in enumerate(m.start_cols) for j, c in enumerate(cs) if x[c] > 1e-6]
                new, count = [], 0
                for i, (p, j, v) in enumerate(sup):
                    for q, k, w in sup[i + 1:]:
                        if p == q or v + w <= 1 + 1e-6:
                            continue
                        key = (p, j, q, k)
                        if key not in memo:
                            memo[key] = dominated(cum[p], cum[q], pv[p], pv[q], j, k, slope, 1e-9 * abs(ref))
                        if memo[key]:
                            count += 1
                            if key not in added:
                                new.append(key)
                first = count if first is None else first
                if not new:
                    break
                for p, j, q, k in new:
                    added.add((p, j, q, k))
                    lp.h.addRow(-1e30, 1.0, 2, np.array([m.start_cols[p][j], m.start_cols[q][k]], dtype=np.int32), np.ones(2))
                got = lp.solve()
                if got is None:
                    print(f"| {sc} | {name} | {first} | {len(added)} | {r + 1} | infeasible |")
                    break
                z, x = got[0], got[1]
            print(f"| {sc} | {name} | {first} | {len(added)} | {r + 1} | {(z - z0) / (ref - z0):.1%} |", flush=True)


if __name__ == "__main__":
    main()
