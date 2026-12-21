"""Grand plan, tier 0: tests on stored traces and instance data only (no MIP, one process, any machine load).

    python benchmarks/experiments/tier0.py p2 <campaign> [<campaign> ...] [--top 45] [--window 5]
    python benchmarks/experiments/tier0.py d2 [--scenarios s2000_P50,cfadsds_P95]

p2 (GRAND_PLAN lane P): do the projects whose start moved in the recent improving schedules keep moving? Each stored
    cold run's trace holds the full schedule at every improvement. The trace is frozen at three points (the third
    improvement, the first schedule within 2% of the reference, the first within 1%); a project "moves later" if its
    start at the freeze differs from its start in the run's final schedule. Each rule ranks the projects at the
    freeze, and is scored by how well the ranking predicts the later movers: the area under the ROC curve (0.5 =
    random) and the share of later movers among its top `--top` projects (an LNS neighbourhood's worth) against the
    share among all projects. Rules: `recent` = changes of start over the last `--window` improvements, `ever` =
    changes since the first schedule, `lp` = distance of the start from the root LP's mean start (the E39
    LP-disagreement signal; one LP per scenario), `spend` = total spend.
d2 (lane D): a census of start pairs that cannot both be chosen. For two projects and one start each, the pair is in
    conflict in year t if their spend to t, plus the least every other project can have spent by t (its latest
    allowed start), exceeds the funding to t. With non-negative spend a later start never spends more by any year, so
    this single-row bound is exact, and it is the bound a solver's probing already uses on one row. The census counts
    conflicting pairs and, for the question whether anything lies beyond single rows, the triangles of pairwise
    conflicting starts of three projects that no single year explains (not all three fit, pairwise, in different
    years only): those would give a clique cut that no row implies.

Both read private/cpo (real data, gitignored) and print aggregates.
"""
from __future__ import annotations

import json
import os
import statistics
import sys
from collections import defaultdict
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[2]
CPO = Path(os.environ.get("CAPOPT_CPO", ROOT / "private" / "cpo"))
FAMILIES = {"flat envelope": ("s1500", "s1750", "s2000"), "CFADS": ("cfads_",), "CFADS less debt service": ("cfadsds",)}


def _arg(flag: str, default: str) -> str:
    return sys.argv[sys.argv.index(flag) + 1] if flag in sys.argv else default


def _family(sc: str) -> str:
    return next(f for f, keys in FAMILIES.items() if sc.startswith(keys))


def auc(score: np.ndarray, label: np.ndarray) -> float:
    """Area under the ROC curve of `score` for the boolean `label` (ties share their rank); nan if one class is empty."""
    pos, neg = int(label.sum()), int((~label).sum())
    if pos == 0 or neg == 0:
        return float("nan")
    order = np.argsort(score, kind="stable")
    ranks = np.empty(len(score))
    ranks[order] = np.arange(1, len(score) + 1)
    for v in np.unique(score):  # average ranks over ties
        tie = score == v
        if tie.sum() > 1:
            ranks[tie] = ranks[tie].mean()
    return float((ranks[label].sum() - pos * (pos + 1) / 2) / (pos * neg))


def lp_mean_starts(sc: str) -> np.ndarray:
    """Per project, the mean start year in the root LP of the smallest last year (pulse form: one small LP)."""
    from capopt import instance as I
    from capopt.formulation import last_year_model
    from capopt.parallel import _highs

    inst = I.load(CPO / "instances" / f"CPO233_{sc}.json")
    model = last_year_model(inst, inst.min_last_year(), "pulse", "cumulative")
    h = _highs(model, [], True, np.inf)
    h.run()
    x = np.asarray(h.getSolution().col_value)
    return np.array([float(np.dot(opts, np.clip(x[cols], 0.0, None)) / max(1e-12, np.clip(x[cols], 0.0, None).sum()))
                     for opts, cols in zip(model.options, model.start_cols)]), np.array([float(s.sum()) for s in inst.spend])


def p2(campaigns: list[str], top: int = 45, window: int = 5) -> str:
    rules = ["recent", "ever", "lp", "spend"]
    cells: dict[tuple[str, str], dict[str, list[float]]] = defaultdict(lambda: defaultdict(list))
    lp_cache: dict[str, tuple[np.ndarray, np.ndarray]] = {}
    runs = 0
    for c in campaigns:
        for tf in sorted((CPO / "results" / c).glob("*__cold__seed*.trace.jsonl")):
            sc = tf.name.split("__")[0].replace("CPO233_", "")
            rec = json.loads(tf.with_name(tf.name.replace(".trace.jsonl", ".json")).read_text(encoding="utf-8"))
            ref = rec.get("reference_objective")
            inc = [e for e in map(json.loads, filter(str.strip, tf.read_text(encoding="utf-8").splitlines())) if "obj" in e]
            if not ref or len(inc) < 6:
                continue
            if sc not in lp_cache:
                lp_cache[sc] = lp_mean_starts(sc)
            lp_mean, spend = lp_cache[sc]
            S = np.array([e["starts"] for e in inc])
            gap = np.array([(e["obj"] - ref) / abs(ref) for e in inc])
            changed = S[1:] != S[:-1]  # changed[i, p]: project p's start changed at improvement i + 1
            final = S[-1]
            runs += 1
            freezes = {"third improvement": 2, "first within 2%": int(np.argmax(gap <= 0.02)) if (gap <= 0.02).any() else -1,
                       "first within 1%": int(np.argmax(gap <= 0.01)) if (gap <= 0.01).any() else -1}
            for fname, f in freezes.items():
                if f < 2 or len(inc) - 1 - f < 3:  # needs a history and at least three later improvements
                    continue
                later = S[f] != final
                score = {"recent": changed[max(0, f - window):f].sum(axis=0).astype(float),
                         "ever": changed[:f].sum(axis=0).astype(float), "lp": np.abs(S[f] - lp_mean), "spend": spend}
                cell = cells[(fname, _family(sc))]
                cell["base"].append(float(later.mean()))
                cell["n"].append(1.0)
                for r in rules:
                    cell[f"auc_{r}"].append(auc(score[r], later))
                    pick = np.argsort(-score[r], kind="stable")[:top]
                    cell[f"top_{r}"].append(float(later[pick].mean()))
    out = [f"Do early movers keep moving? {runs} cold runs. Per rule: area under the ROC curve (0.5 = random) and the "
           f"share of later movers in its top {top} projects; medians over runs.", "",
           "| Freeze at | Family | Runs | Projects that move later | " + " | ".join(f"{r}: AUC, top {top}" for r in rules) + " |",
           "|" + "---|" * (4 + len(rules))]
    for fname in ("third improvement", "first within 2%", "first within 1%"):
        for fam in FAMILIES:
            cell = cells.get((fname, fam))
            if not cell:
                continue
            med = lambda k: statistics.median(v for v in cell[k] if v == v)  # noqa: E731
            out.append(f"| {fname} | {fam} | {len(cell['n'])} | {med('base'):.0%} | "
                       + " | ".join(f"{med(f'auc_{r}'):.2f}, {med(f'top_{r}'):.0%}" for r in rules) + " |")
    return "\n".join(out)


def d2(scenarios: list[str]) -> str:
    from capopt import instance as I
    from capopt.formulation import last_year_model

    out = ["Pairs of starts that cannot both be chosen (single-year funding conflicts, exact with non-negative spend), "
           "and triangles of pairwise conflicts that no single year explains.", "",
           "| Scenario | Last year | Projects | Start options | Options no schedule can use | Conflicting pairs of options | "
           "Share of all pairs | Project pairs involved | Triangles beyond one row |", "|" + "---|" * 9]
    for sc in scenarios:
        inst = I.load(CPO / "instances" / f"CPO233_{sc}.json")
        L = inst.min_last_year()
        model = last_year_model(inst, L, "pulse", "cumulative")
        T = L + 1
        cumF = np.cumsum(inst.F.astype(float))[:T]
        # cum[p][j, t]: project p's spend up to year t when it starts at its j-th option of this last year's model
        cum = []
        for p, opts in enumerate(model.options):
            m = np.zeros((len(opts), T))
            sp = np.asarray(inst.spend[p], dtype=float)
            for j, s in enumerate(opts):
                row = np.zeros(T)
                e = min(T, int(s) + len(sp))
                row[int(s):e] = sp[:e - int(s)]
                m[j] = np.cumsum(row)
            cum.append(m)
        least = np.array([m.min(axis=0) for m in cum])  # the latest start: pointwise least (non-negative spend)
        slack = cumF - least.sum(axis=0)                # room left in each year when everyone starts as late as allowed
        extra = [m - least[p] for p, m in enumerate(cum)]  # what an option adds over its project's least
        tol = 1e-9 * max(1.0, float(np.abs(cumF).max()))
        dead = sum(int(((e > slack + tol).any(axis=1)).sum()) for e in extra)  # singleton conflicts: unusable options
        n_opts = sum(len(o) for o in model.options)
        pairs = proj_pairs = 0
        total_pairs = 0
        witness: dict[tuple[int, int, int, int], np.ndarray] = {}  # conflicting (p, j, q, k) -> years that witness it
        alive = [~(e > slack + tol).any(axis=1) for e in extra]
        for p in range(inst.n):
            ep = extra[p][alive[p]]
            jp = np.nonzero(alive[p])[0]
            for q in range(p + 1, inst.n):
                eq = extra[q][alive[q]]
                total_pairs += len(ep) * len(eq)
                if not len(ep) or not len(eq) or (ep.max(axis=0) + eq.max(axis=0) <= slack + tol).all():
                    continue  # even their costliest options fit together in every year
                over = ep[:, None, :] + eq[None, :, :] > slack + tol  # (j, k, t)
                hit = over.any(axis=2)
                if hit.any():
                    proj_pairs += 1
                    pairs += int(hit.sum())
                    kq = np.nonzero(alive[q])[0]
                    for a, b in zip(*np.nonzero(hit)):
                        witness[(p, int(jp[a]), q, int(kq[b]))] = np.nonzero(over[a, b])[0]
        # triangles: three options of three projects, pairwise in conflict, with no year in which all three conflicts
        # hold at once in pairs... a single row explains the triangle only if one year witnesses every pair
        by_pair: dict[tuple[int, int], dict[tuple[int, int], np.ndarray]] = defaultdict(dict)
        for (p, j, q, k), yrs in witness.items():
            by_pair[(p, q)][(j, k)] = yrs
        tri = 0
        projs = sorted({p for p, _ in by_pair} | {q for _, q in by_pair})
        for a_i, a in enumerate(projs):
            for b in projs[a_i + 1:]:
                if (a, b) not in by_pair:
                    continue
                for c in projs:
                    if c <= b or (a, c) not in by_pair or (b, c) not in by_pair:
                        continue
                    for (j, k), y_ab in by_pair[(a, b)].items():
                        for (j2, m), y_ac in by_pair[(a, c)].items():
                            if j2 != j:
                                continue
                            y_bc = by_pair[(b, c)].get((k, m))
                            if y_bc is not None and not (set(y_ab) & set(y_ac) & set(y_bc)):
                                tri += 1
        out.append(f"| {sc} | {L} | {inst.n} | {n_opts} | {dead} | {pairs} | "
                   f"{pairs / max(1, total_pairs):.2%} | {proj_pairs} | {tri} |")
    return "\n".join(out)


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else ""
    names = [a for a in sys.argv[2:] if not a.startswith("--") and a not in (_arg("--top", ""), _arg("--window", ""),
                                                                           _arg("--scenarios", ""))]
    if cmd == "p2":
        print(p2(names, int(_arg("--top", "45")), int(_arg("--window", "5"))))
    elif cmd == "d2":
        print(d2(_arg("--scenarios", "s2000_P50").split(",")))
    else:
        print(__doc__)
